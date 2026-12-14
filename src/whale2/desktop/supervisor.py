from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time
import webbrowser
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse
from urllib.request import ProxyHandler, Request, build_opener

from whale2.config import Settings
from whale2.desktop.settings_store import (
    get_assets_status,
    read_safe_settings,
    refresh_windows_shortcuts,
    reset_custom_asset,
    save_settings_payload,
    save_uploaded_asset,
)
from whale2.launcher_ui import (
    _classify_log_tag,
    _prune_old_logs,
    append_daily_log,
    port_is_open,
    read_shadow_mode,
    resolve_base_python,
    write_shadow_mode,
)

CST = timezone(timedelta(hours=8))
_NO_PROXY_OPENER = build_opener(ProxyHandler({}))


def _to_optional_path(raw: Path | str | None) -> Path | None:
    if raw is None:
        return None
    text = str(raw).strip()
    return Path(text) if text else None


def _is_loopback_host(host: str) -> bool:
    return host.strip().lower() in ("127.0.0.1", "localhost", "::1")
def _parse_host_port(url: str, default_host: str, default_port: int) -> tuple[str, int]:
    try:
        parsed = urlparse(url)
        return parsed.hostname or default_host, int(parsed.port or default_port)
    except Exception:
        return default_host, default_port


def _find_free_loopback_port(preferred: int = 18346) -> int:
    for candidate in (preferred, 0):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", candidate))
                return int(s.getsockname()[1])
        except OSError:
            continue
    return preferred


def _default_launch_magpie(exe_path: Path) -> None:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
        subprocess, "DETACHED_PROCESS", 0
    )
    subprocess.Popen(
        [str(exe_path), "tray"],
        cwd=str(exe_path.parent),
        creationflags=creationflags,
        close_fds=True,
    )


def _default_launch_llbot(exe_path: Path) -> None:
    subprocess.Popen(
        ["explorer.exe", str(exe_path)],
        close_fds=True,
    )


def _default_spawn_whale(
    repo_root: Path,
    internal_port: int,
) -> subprocess.Popen[str]:
    python = resolve_base_python(repo_root)
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{repo_root / '.venv' / 'Lib' / 'site-packages'};{repo_root / 'src'}"
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["WHALE2_WEB_CONSOLE_ENABLED"] = "true"
    env["WHALE2_WEB_CONSOLE_HOST"] = "127.0.0.1"
    env["WHALE2_WEB_CONSOLE_PORT"] = str(internal_port)
    return subprocess.Popen(
        [str(python), "-m", "whale2.runtime.runner"],
        cwd=str(repo_root),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


class DesktopSupervisor:
    """
    一体化桌面后台管家（选项 A：原地静默托管 magpie 与 LLBot，彻底退出时只关鲸鲸，不碰外部引擎）：
    - 点开即自动联启：magpie (3425) -> LLBot (3001) -> 鲸鲸 2.0 主进程；
    - 若 LLBot 超过等待时间仍未就绪，自动进入「等待 QQ 扫码登录」守候态，登录成功后自动拉起鲸鲸；
    - 统一收集鲸鲸实时输出日志到内存环与 logs/whale2-YYYYMMDD.log；
    - 子进程运行期间代理实时状态接口，停机期间平滑回落本地只读快照。
    """

    def __init__(
        self,
        repo_root: Path,
        settings: Settings,
        *,
        probe_fn: Callable[[str, int], bool] | None = None,
        launch_magpie_fn: Callable[[Path], None] | None = None,
        launch_llbot_fn: Callable[[Path], None] | None = None,
        spawn_whale_fn: Callable[[Path, int], Any] | None = None,
        open_url_fn: Callable[[str], None] | None = None,
        open_folder_fn: Callable[[Path], None] | None = None,
        on_shutdown: Callable[[], None] | None = None,
        magpie_wait_seconds: float = 15.0,
        llbot_wait_seconds: float = 30.0,
        poll_interval_seconds: float = 1.0,
        max_log_entries: int = 600,
    ) -> None:
        self.repo_root = Path(repo_root)
        self.settings = settings
        self._probe = probe_fn or (lambda host, port: port_is_open(host, port, timeout=0.35))
        self._launch_magpie = launch_magpie_fn or _default_launch_magpie
        self._launch_llbot = launch_llbot_fn or _default_launch_llbot
        self._spawn_whale = spawn_whale_fn or _default_spawn_whale
        self._open_url = open_url_fn or (lambda url: webbrowser.open(url))
        self._open_folder = open_folder_fn or self._default_open_folder
        self._on_shutdown = on_shutdown
        self._magpie_wait_seconds = float(magpie_wait_seconds)
        self._llbot_wait_seconds = float(llbot_wait_seconds)
        self._poll_interval = max(0.02, float(poll_interval_seconds))

        self.magpie_host, self.magpie_port = _parse_host_port(
            settings.llm_base_url, "127.0.0.1", 3425
        )
        self.llbot_host, self.llbot_port = _parse_host_port(
            settings.onebot_ws_url, "127.0.0.1", 3001
        )
        self.llbot_webui_host, self.llbot_webui_port = _parse_host_port(
            settings.llbot_webui_url, "127.0.0.1", 3081
        )

        self._lock = threading.RLock()
        self._proc: Any | None = None
        self._internal_port: int | None = None
        self._phase = "idle"
        self._message = "准备就绪"
        self._steps: dict[str, dict[str, str]] = {
            "magpie": {"id": "magpie", "label": "magpie 代理", "state": "pending", "detail": "待检测"},
            "llbot": {"id": "llbot", "label": "LLBot 协议端", "state": "pending", "detail": "待检测"},
            "whale": {"id": "whale", "label": "鲸鲸 2.0 大脑", "state": "pending", "detail": "待启动"},
        }
        self._bootstrap_active = False
        self._cancel_bootstrap = threading.Event()
        self._shutdown_event = threading.Event()
        self._logs: deque[dict[str, Any]] = deque(maxlen=max(50, int(max_log_entries)))
        self._log_seq = 0
        _prune_old_logs(self.repo_root)

    @staticmethod
    def _default_open_folder(target: Path) -> None:
        target.mkdir(parents=True, exist_ok=True)
        if hasattr(os, "startfile"):
            os.startfile(str(target))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["explorer.exe", str(target)])

    def _record_log(self, line: str, *, persist: bool = True) -> None:
        clean = str(line).rstrip("\r\n")
        if not clean:
            return
        if persist:
            append_daily_log(self.repo_root, clean)
        ts = datetime.now(tz=CST).strftime("%H:%M:%S")
        tag = _classify_log_tag(clean)
        with self._lock:
            self._log_seq += 1
            self._logs.append(
                {
                    "seq": self._log_seq,
                    "ts": ts,
                    "tag": tag,
                    "text": clean,
                }
            )

    def _set_step(self, step_id: str, state: str, detail: str) -> None:
        with self._lock:
            if step_id in self._steps:
                self._steps[step_id]["state"] = state
                self._steps[step_id]["detail"] = detail

    def is_whale_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    @property
    def whale_pid(self) -> int | None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return int(getattr(self._proc, "pid", 0) or 0) or None
            return None

    @property
    def internal_console_port(self) -> int | None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return self._internal_port
            return None

    def get_shadow_mode(self) -> bool:
        return read_shadow_mode(self.repo_root / ".env")

    def set_shadow_mode(self, enabled: bool, *, restart_if_running: bool = False) -> dict[str, Any]:
        env_path = self.repo_root / ".env"
        write_shadow_mode(env_path, bool(enabled))
        self.settings.shadow_mode = bool(enabled)
        label = "影子旁听（只看不发）" if enabled else "正式发言（会往群里发消息）"
        self._record_log(f"[launcher] 已切换运行模式：{label}")
        restarted = False
        if restart_if_running and self.is_whale_running():
            self.restart_whale()
            restarted = True
        return {
            "ok": True,
            "shadow_mode": bool(enabled),
            "restarted": restarted,
        }

    def get_logs(self, *, since: int = 0, limit: int = 250) -> dict[str, Any]:
        max_items = max(1, min(600, int(limit)))
        with self._lock:
            if since > 0:
                items = [row for row in self._logs if row["seq"] > since]
            else:
                items = list(self._logs)[-max_items:]
            return {
                "next_seq": self._log_seq,
                "count": len(items),
                "items": items[-max_items:],
            }

    def clear_logs(self) -> dict[str, Any]:
        with self._lock:
            self._logs.clear()
        return {"ok": True}

    def _reload_settings_paths(self) -> None:
        self.magpie_host, self.magpie_port = _parse_host_port(
            self.settings.llm_base_url, "127.0.0.1", 3425
        )
        self.llbot_host, self.llbot_port = _parse_host_port(
            self.settings.onebot_ws_url, "127.0.0.1", 3001
        )
        self.llbot_webui_host, self.llbot_webui_port = _parse_host_port(
            self.settings.llbot_webui_url, "127.0.0.1", 3081
        )

    def _magpie_exe(self) -> Path | None:
        return _to_optional_path(self.settings.magpie_exe_path)

    def _llbot_exe(self) -> Path | None:
        return _to_optional_path(self.settings.llbot_exe_path)

    def get_state(self) -> dict[str, Any]:
        self._reload_settings_paths()
        magpie_exe = self._magpie_exe()
        llbot_exe = self._llbot_exe()
        is_local_llm = _is_loopback_host(self.magpie_host)
        magpie_ok = (
            bool(self._probe(self.magpie_host, self.magpie_port))
            if is_local_llm
            else bool(self.settings.llm_base_url.strip())
        )
        llbot_ok = bool(self._probe(self.llbot_host, self.llbot_port))
        llbot_webui_ok = bool(self._probe(self.llbot_webui_host, self.llbot_webui_port))
        running = self.is_whale_running()
        pid = self.whale_pid
        shadow_mode = self.get_shadow_mode()
        needs_setup = not (self.settings.group_id.strip() and self.settings.llm_base_url.strip())

        with self._lock:
            phase = self._phase
            message = self._message
            steps = [dict(self._steps[k]) for k in ("magpie", "llbot", "whale")]
            if not self._bootstrap_active:
                if running:
                    phase = "running"
                    message = "鲸鲸已就绪，正在后台守护群聊"
                elif phase not in ("waiting_llbot_login", "error"):
                    phase = "stopped"
                    message = "鲸鲸当前已停止，点击「一键启动」即可唤醒"

            # 实时同步三步指示灯与真实端口状态
            if not is_local_llm:
                steps[0]["state"] = "ready"
                steps[0]["detail"] = f"直连 API ({self.magpie_host})"
            elif magpie_ok:
                steps[0]["state"] = "ready"
                steps[0]["detail"] = f"在线 ({self.magpie_host}:{self.magpie_port})"
            elif steps[0]["state"] == "ready":
                steps[0]["state"] = "pending"
                steps[0]["detail"] = "未连接"

            if llbot_ok:
                steps[1]["state"] = "ready"
                steps[1]["detail"] = f"已连接 ({self.llbot_host}:{self.llbot_port})"
            elif steps[1]["state"] == "ready":
                steps[1]["state"] = "pending"
                steps[1]["detail"] = "未连接"

            if running:
                steps[2]["state"] = "ready"
                steps[2]["detail"] = f"运行中 (PID {pid})"
            elif steps[2]["state"] == "ready":
                steps[2]["state"] = "stopped"
                steps[2]["detail"] = "已停止"

        return {
            "desktop_mode": True,
            "phase": phase,
            "message": message,
            "shadow_mode": shadow_mode,
            "whale_running": running,
            "whale_pid": pid,
            "bootstrapping": bool(self._bootstrap_active),
            "needs_setup": needs_setup,
            "needs_llbot_login": (not llbot_ok and phase == "waiting_llbot_login"),
            "llbot_webui_url": self.settings.llbot_webui_url,
            "llbot_webui_ok": llbot_webui_ok,
            "services": {
                "magpie": {
                    "ok": magpie_ok,
                    "local": is_local_llm,
                    "target": f"{self.magpie_host}:{self.magpie_port}",
                    "exe": str(magpie_exe) if magpie_exe else "",
                    "exe_exists": bool(magpie_exe and magpie_exe.exists()),
                },
                "llbot": {
                    "ok": llbot_ok,
                    "target": f"{self.llbot_host}:{self.llbot_port}",
                    "exe": str(llbot_exe) if llbot_exe else "",
                    "exe_exists": bool(llbot_exe and llbot_exe.exists()),
                },
            },
            "steps": steps,
        }

    def _wait_for_port(self, host: str, port: int, timeout_seconds: float) -> bool:
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        while time.monotonic() < deadline:
            if self._cancel_bootstrap.is_set() or self._shutdown_event.is_set():
                return False
            if self._probe(host, port):
                return True
            time.sleep(self._poll_interval)
        return bool(self._probe(host, port))

    def ensure_magpie(self) -> bool:
        self._reload_settings_paths()
        if not _is_loopback_host(self.magpie_host):
            self._set_step("magpie", "ready", f"直连 API ({self.magpie_host})")
            return True
        if self._probe(self.magpie_host, self.magpie_port):
            self._set_step("magpie", "ready", f"已在线 ({self.magpie_port})")
            return True
        exe = self._magpie_exe()
        if exe is None:
            self._set_step("magpie", "pending", "未配置自动拉起路径")
            self._record_log("[launcher] 未配置本地代理可执行路径（WHALE2_MAGPIE_EXE_PATH），跳过自动拉起")
            return False
        if not exe.exists():
            self._set_step("magpie", "error", f"未找到 {exe.name}")
            self._record_log(f"[launcher] 未找到 magpie 可执行文件：{exe}")
            return False
        self._set_step("magpie", "starting", "正在静默拉起…")
        self._record_log(f"[launcher] 正在后台拉起 magpie：{exe} tray")
        try:
            self._launch_magpie(exe)
        except Exception as exc:
            self._set_step("magpie", "error", f"启动失败：{exc}")
            self._record_log(f"[launcher] 拉起 magpie 失败：{exc!r}")
            return False
        if self._wait_for_port(self.magpie_host, self.magpie_port, self._magpie_wait_seconds):
            self._set_step("magpie", "ready", f"已就绪 ({self.magpie_port})")
            self._record_log("[launcher] magpie 本地代理已就绪")
            return True
        self._set_step("magpie", "error", "启动超时，请检查托盘")
        self._record_log("[launcher] magpie 启动等待超时（127.0.0.1:3425 未就绪）")
        return False

    def ensure_llbot(self) -> bool:
        self._reload_settings_paths()
        if self._probe(self.llbot_host, self.llbot_port):
            self._set_step("llbot", "ready", f"已连接 ({self.llbot_port})")
            return True
        exe = self._llbot_exe()
        if exe is None:
            self._set_step("llbot", "waiting_login", "请先启动 OneBot 协议端")
            self._record_log("[launcher] 未配置 LLBot 路径（WHALE2_LLBOT_EXE_PATH），等待 OneBot 11 端口上线…")
            return False
        if not exe.exists():
            self._set_step("llbot", "error", f"未找到 {exe.name}")
            self._record_log(f"[launcher] 未找到 LLBot 可执行文件：{exe}")
            return False
        self._set_step("llbot", "starting", "正在拉起协议端…")
        self._record_log(f"[launcher] 正在原地拉起 LLBot：{exe}")
        try:
            self._launch_llbot(exe)
        except Exception as exc:
            self._set_step("llbot", "error", f"启动失败：{exc}")
            self._record_log(f"[launcher] 拉起 LLBot 失败：{exc!r}")
            return False
        if self._wait_for_port(self.llbot_host, self.llbot_port, self._llbot_wait_seconds):
            self._set_step("llbot", "ready", f"已连接 ({self.llbot_port})")
            self._record_log("[launcher] LLBot 协议端已连接")
            return True
        return False

    def start_whale_process(self) -> dict[str, Any]:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return {"ok": True, "already_running": True, "pid": self.whale_pid}
            internal_port = _find_free_loopback_port(18346)
            self._set_step("whale", "starting", "正在唤醒鲸鲸…")
            try:
                proc = self._spawn_whale(self.repo_root, internal_port)
            except Exception as exc:
                self._phase = "error"
                self._message = f"无法启动鲸鲸：{exc}"
                self._set_step("whale", "error", f"启动失败：{exc}")
                self._record_log(f"[launcher] 无法启动鲸鲸 2.0：{exc!r}")
                return {"ok": False, "error": str(exc)}
            self._proc = proc
            self._internal_port = internal_port
            self._phase = "running"
            self._message = "鲸鲸已就绪，正在后台守护群聊"
            pid = int(getattr(proc, "pid", 0) or 0)
            self._set_step("whale", "ready", f"运行中 (PID {pid})")
        self._record_log(f"[launcher] 已启动鲸鲸 2.0（PID {pid}）")
        threading.Thread(
            target=self._pump_whale_output,
            args=(proc,),
            name="whale2-log-pump",
            daemon=True,
        ).start()
        return {"ok": True, "pid": pid}

    def _pump_whale_output(self, proc: Any) -> None:
        stdout = getattr(proc, "stdout", None)
        if stdout is not None:
            try:
                for line in stdout:
                    self._record_log(line)
            except Exception:
                pass
        exit_code = proc.wait()
        self._record_log(f"[launcher] 鲸鲸进程已退出（exit={exit_code}）")
        with self._lock:
            if self._proc is proc:
                self._proc = None
                self._internal_port = None
                if not self._bootstrap_active:
                    self._phase = "stopped"
                    self._message = f"鲸鲸已停止（exit={exit_code}）"
                    self._set_step("whale", "stopped", "已停止")

    def stop_whale(self) -> dict[str, Any]:
        """停止鲸鲸主进程并取消正在等待的联启，但严格保留 magpie 与 LLBot（选项 A）。"""
        self._cancel_bootstrap.set()
        with self._lock:
            proc = self._proc
        if proc is None:
            with self._lock:
                self._phase = "stopped"
                self._message = "鲸鲸已停止"
                self._set_step("whale", "stopped", "已停止")
            return {"ok": True, "was_running": False}
        self._record_log("[launcher] 正在优雅停止鲸鲸 2.0（保留 magpie 与 LLBot）…")
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
        except OSError:
            pass
        with self._lock:
            if self._proc is proc:
                self._proc = None
                self._internal_port = None
            self._phase = "stopped"
            self._message = "鲸鲸已停止（magpie 与 LLBot 继续后台保持）"
            self._set_step("whale", "stopped", "已停止")
        self._record_log("[launcher] 鲸鲸 2.0 已停止")
        return {"ok": True, "was_running": True}

    def restart_whale(self) -> dict[str, Any]:
        self.stop_whale()
        return self.start_bootstrap_async()

    def start_bootstrap_async(self, *, launch_deps: bool = True) -> dict[str, Any]:
        with self._lock:
            if self.is_whale_running():
                return {"ok": True, "status": "already_running", "pid": self.whale_pid}
            if self._bootstrap_active:
                return {"ok": True, "status": "bootstrapping"}
            self._bootstrap_active = True
            self._cancel_bootstrap.clear()
            self._phase = "bootstrapping"
            self._message = "正在自动检查并唤醒依赖引擎…"
            self._set_step("whale", "pending", "等待前置引擎就绪")
        threading.Thread(
            target=self._run_bootstrap_pipeline,
            args=(launch_deps,),
            name="whale2-bootstrap",
            daemon=True,
        ).start()
        return {"ok": True, "status": "bootstrapping"}

    def _run_bootstrap_pipeline(self, launch_deps: bool) -> None:
        try:
            if launch_deps:
                with self._lock:
                    self._message = "① 正在检查 magpie 本地代理…"
                magpie_ok = self.ensure_magpie()
                if self._cancel_bootstrap.is_set() or self._shutdown_event.is_set():
                    return
                if not magpie_ok:
                    self._record_log("[launcher] magpie 暂未在线，继续检查 LLBot（稍后可自动连通）")

                with self._lock:
                    self._message = "② 正在检查并拉起 LLBot 协议端…"
                llbot_ok = self.ensure_llbot()
                if self._cancel_bootstrap.is_set() or self._shutdown_event.is_set():
                    return
                if not llbot_ok:
                    with self._lock:
                        self._phase = "waiting_llbot_login"
                        self._message = "LLBot 正在启动或等待 QQ 扫码登录，登录成功后将自动唤醒鲸鲸"
                        self._set_step("llbot", "waiting_login", "等待 QQ 扫码或握手…")
                    self._record_log(
                        "[launcher] LLBot 3001 端口暂未就绪，已进入自动守候；"
                        "如需扫码请点击界面右上「打开 LLBot 登录页」"
                    )
                    while not self._cancel_bootstrap.is_set() and not self._shutdown_event.is_set():
                        if self._probe(self.llbot_host, self.llbot_port):
                            self._set_step("llbot", "ready", f"已连接 ({self.llbot_port})")
                            self._record_log("[launcher] 检测到 LLBot 已上线，继续自动启动鲸鲸…")
                            break
                        time.sleep(min(2.0, self._poll_interval * 2))
                    if self._cancel_bootstrap.is_set() or self._shutdown_event.is_set():
                        return

            with self._lock:
                self._message = "③ 正在唤醒鲸鲸 2.0 大脑…"
            self.start_whale_process()
        finally:
            with self._lock:
                self._bootstrap_active = False

    def _workspace_dir(self) -> Path:
        target = self.settings.workspace_dir
        return target if target.is_absolute() else (self.repo_root / target)

    def get_settings_payload(self) -> dict[str, Any]:
        return read_safe_settings(self.repo_root / ".env", self._workspace_dir())

    def update_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        restart_if_running = bool(payload.get("restart_if_running", False))
        res = save_settings_payload(self.repo_root / ".env", self.settings, payload)
        self._reload_settings_paths()
        if res["changed"]:
            self._record_log(f"[launcher] 已保存配置项：{', '.join(res['changed'])}")
        restarted = False
        if restart_if_running and self.is_whale_running():
            self.restart_whale()
            restarted = True
        res["restarted"] = restarted
        res["settings"] = self.get_settings_payload()
        return res

    def upload_asset(self, kind: str, data_base64: str) -> dict[str, Any]:
        res = save_uploaded_asset(self._workspace_dir(), kind=kind, data_base64=data_base64)
        self._record_log(f"[launcher] 已更新自定义外观资源：{kind}")
        res["assets"] = get_assets_status(self._workspace_dir())
        return res

    def reset_asset(self, kind: str) -> dict[str, Any]:
        res = reset_custom_asset(self._workspace_dir(), kind=kind)
        self._record_log(f"[launcher] 已恢复默认外观资源：{kind}")
        res["assets"] = get_assets_status(self._workspace_dir())
        return res

    def refresh_shortcuts(self) -> dict[str, Any]:
        res = refresh_windows_shortcuts(self.repo_root)
        self._record_log("[launcher] 已刷新桌面与开始菜单快捷方式")
        return res

    def open_memory_folder(self) -> dict[str, Any]:
        target = self.settings.workspace_dir
        if not target.is_absolute():
            target = self.repo_root / target
        self._open_folder(target)
        return {"ok": True, "path": str(target)}

    def open_llbot(self) -> dict[str, Any]:
        self._reload_settings_paths()
        if self._probe(self.llbot_webui_host, self.llbot_webui_port):
            self._open_url(self.settings.llbot_webui_url)
            self._record_log(f"[launcher] 已打开 LLBot 管理页：{self.settings.llbot_webui_url}")
            return {"ok": True, "opened": "webui", "url": self.settings.llbot_webui_url}
        exe = self._llbot_exe()
        if exe is not None and exe.exists():
            self._launch_llbot(exe)
            self._record_log(f"[launcher] 已拉起 LLBot：{exe}")
            return {"ok": True, "opened": "exe", "path": str(exe)}
        raise FileNotFoundError("未配置 LLBot 路径或找不到可执行文件，请在「基础设置」填写 WHALE2_LLBOT_EXE_PATH")

    def proxy_runtime_json(self, path_and_query: str) -> dict[str, Any] | None:
        """若鲸鲸子进程运行中，向其内部回环端口读取实时内存态；否则返回 None 回落本地只读。"""
        port = self.internal_console_port
        if port is None:
            return None
        url = f"http://127.0.0.1:{port}{path_and_query}"
        req = Request(url, method="GET")
        try:
            with _NO_PROXY_OPENER.open(req, timeout=0.8) as resp:
                if resp.status != 200:
                    return None
                data = json.loads(resp.read().decode("utf-8"))
                return data if isinstance(data, dict) else None
        except Exception:
            return None

    def request_shutdown(self) -> dict[str, Any]:
        """彻底退出鲸鲸一体化应用（选项 A：只关闭鲸鲸子进程与宿主，保留 magpie 与 LLBot）。"""
        self._shutdown_event.set()
        self.stop_whale()
        cb = self._on_shutdown
        if cb is not None:
            threading.Thread(target=cb, name="whale2-shutdown-cb", daemon=True).start()
        return {"ok": True, "message": "正在彻底退出鲸鲸（保留 magpie 与 LLBot）"}
