from __future__ import annotations

import io
import json
import os
import re
import socket
import subprocess
import sys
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
from whale2.desktop.embedded import EmbeddedRuntime
from whale2.desktop.llbot_bridge import LLBotLoginBridge, resolve_headless_llbot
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
    write_shadow_mode,
)

CST = timezone(timedelta(hours=8))
_NO_PROXY_OPENER = build_opener(ProxyHandler({}))
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_QR_ART_CHARS = frozenset("█▄▀▌▐░▒▓■□ ")


def _clean_llbot_log_line(raw: str) -> str:
    clean = _ANSI_RE.sub("", str(raw)).strip()
    if not clean:
        return ""
    # 过滤控制台字符画二维码行，鲸鲸界面直接展示高清二维码图片
    if len(clean) >= 12 and all(ch in _QR_ART_CHARS for ch in clean):
        return ""
    return clean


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


def _latest_source_mtime(repo_root: Path) -> float:
    """扫描源码目录下 .py 文件的最新修改时间（打包版返回 0.0）。"""
    if getattr(sys, "frozen", False):
        return 0.0
    src_dir = Path(repo_root) / "src" / "whale2"
    if not src_dir.is_dir():
        return 0.0
    latest = 0.0
    try:
        for path in src_dir.rglob("*.py"):
            try:
                mt = path.stat().st_mtime
            except OSError:
                continue
            if mt > latest:
                latest = mt
    except OSError:
        return 0.0
    return latest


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


class DesktopSupervisor:
    """
    一体化桌面后台管家：
    - 静默无头托管 LLBot（`node bin/llbot/llbot.js --webui-port=... --parent-pid=...`，无窗口/无黑框）；
    - 在鲸鲸进程内运行大脑与本机管理台，并桥接 QQ 扫码、一键快捷登录与账号状态；
    - 仅当 LLBot 由鲸鲸自行拉起时在退出鲸鲸时一并回收；外部已运行实例保持不动。
    """

    def __init__(
        self,
        repo_root: Path,
        settings: Settings,
        *,
        probe_fn: Callable[[str, int], bool] | None = None,
        launch_magpie_fn: Callable[[Path], None] | None = None,
        launch_llbot_fn: Callable[[Path], Any] | None = None,
        spawn_whale_fn: Callable[[Path, int], Any] | None = None,
        open_url_fn: Callable[[str], None] | None = None,
        open_folder_fn: Callable[[Path], None] | None = None,
        on_shutdown: Callable[[], None] | None = None,
        on_reload_process: Callable[[], None] | None = None,
        login_bridge_factory: Callable[[str, str], LLBotLoginBridge] | None = None,
        magpie_wait_seconds: float = 15.0,
        llbot_wait_seconds: float = 30.0,
        poll_interval_seconds: float = 1.0,
        max_log_entries: int = 600,
    ) -> None:
        self.repo_root = Path(repo_root)
        self.settings = settings
        self._probe = probe_fn or (lambda host, port: port_is_open(host, port, timeout=0.35))
        self._launch_magpie = launch_magpie_fn or _default_launch_magpie
        self._custom_launch_llbot = launch_llbot_fn
        self._spawn_whale = spawn_whale_fn
        self._open_url = open_url_fn or (lambda url: webbrowser.open(url))
        self._open_folder = open_folder_fn or self._default_open_folder
        self._on_shutdown = on_shutdown
        self._on_reload_process = on_reload_process
        self._code_loaded_mtime = _latest_source_mtime(self.repo_root)
        self._code_check_at = 0.0
        self._code_updated_cached = False
        self._login_bridge_factory = login_bridge_factory or (
            lambda url, exe: LLBotLoginBridge(url, exe)
        )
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
        self._embedded: EmbeddedRuntime | None = None
        self._managed_llbot_proc: Any | None = None
        self._bootstrap_thread: threading.Thread | None = None
        self._internal_port: int | None = None
        self._phase = "idle"
        self._message = "准备就绪"
        self._steps: dict[str, dict[str, str]] = {
            "magpie": {"id": "magpie", "label": "模型接口", "state": "pending", "detail": "待检测"},
            "llbot": {"id": "llbot", "label": "无头 QQ 内核", "state": "pending", "detail": "待检测"},
            "whale": {"id": "whale", "label": "鲸鲸 2.0 大脑", "state": "pending", "detail": "待启动"},
        }
        self._bootstrap_active = False
        self._cancel_bootstrap = threading.Event()
        self._shutdown_event = threading.Event()
        self._llbot_sign_stuck_hits = 0
        self._last_llbot_auto_restart_at = 0.0
        self._llbot_recovering = False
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

    def log_stream(self) -> io.TextIOBase:
        record = self._record_log

        class ConsoleStream(io.TextIOBase):
            def write(self, text: str) -> int:
                record(text)
                return len(text)

        return ConsoleStream()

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
            if self._embedded:
                return self._embedded.is_alive()
            return self._proc is not None and self._proc.poll() is None

    @property
    def embedded_context(self) -> Any | None:
        worker = self._embedded
        return worker.context if worker else None

    @property
    def embedded_contexts(self) -> dict[str, Any]:
        worker = self._embedded
        return dict(worker.contexts) if worker and worker.contexts else {}

    def is_managed_llbot_running(self) -> bool:
        with self._lock:
            return self._managed_llbot_proc is not None and self._managed_llbot_proc.poll() is None

    @property
    def whale_pid(self) -> int | None:
        with self._lock:
            if self._embedded and self._embedded.is_alive():
                return os.getpid()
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
        if ctx := self.embedded_context:
            return ctx.settings.shadow_mode
        if self._spawn_whale is None:
            return self.settings.shadow_mode
        return read_shadow_mode(self.repo_root / ".env")

    def set_shadow_mode(self, enabled: bool, *, restart_if_running: bool = False) -> dict[str, Any]:
        env_path = self.repo_root / ".env"
        write_shadow_mode(env_path, bool(enabled))
        self.settings.shadow_mode = bool(enabled)
        if ctx := self.embedded_context:
            ctx.settings.shadow_mode = bool(enabled)
        for gctx in self.embedded_contexts.values():
            gctx.settings.shadow_mode = bool(enabled)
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

    def has_code_update(self, *, force: bool = False) -> bool:
        """检测磁盘上的 .py 源码是否比当前进程启动时更新（提示需重载进程而非仅重启线程）。"""
        if self._code_loaded_mtime <= 0.0:
            return False
        now = time.monotonic()
        if not force and (now - self._code_check_at) < 2.0:
            return self._code_updated_cached
        latest = _latest_source_mtime(self.repo_root)
        self._code_updated_cached = latest > (self._code_loaded_mtime + 1e-6)
        self._code_check_at = now
        return self._code_updated_cached

    def get_state(self) -> dict[str, Any]:
        self._reload_settings_paths()
        magpie_exe = self._magpie_exe()
        llbot_exe = self._llbot_exe()
        headless_spec = (
            resolve_headless_llbot(llbot_exe, webui_port=self.llbot_webui_port)
            if llbot_exe is not None
            else None
        )
        is_local_llm = _is_loopback_host(self.magpie_host)
        magpie_ok = (
            bool(self._probe(self.magpie_host, self.magpie_port))
            if is_local_llm
            else bool(self.settings.llm_base_url.strip())
        )
        running = self.is_whale_running()
        llbot_ok = bool(self._probe(self.llbot_host, self.llbot_port))
        llbot_webui_ok = bool(self._probe(self.llbot_webui_host, self.llbot_webui_port))
        llbot_managed = self.is_managed_llbot_running()
        pid = self.whale_pid
        shadow_mode = self.get_shadow_mode()
        needs_setup = not (self.settings.group_id.strip() and self.settings.llm_base_url.strip())
        live_ctx = self.embedded_context
        qq_online: bool | None = (
            getattr(live_ctx.health, "qq_online", None) if live_ctx is not None else None
        )
        qq_offline_detected = bool(running and qq_online is False)

        with self._lock:
            phase = self._phase
            message = self._message
            steps = [dict(self._steps[k]) for k in ("magpie", "llbot", "whale")]
            if not self._bootstrap_active:
                if qq_offline_detected:
                    phase = "waiting_llbot_login"
                    message = "无头 QQ 登录态已离线，请一键快捷登录、扫码或重启 QQ 内核"
                elif running:
                    phase = "running"
                    message = "鲸鲸已就绪，正在后台守护群聊"
                elif phase not in ("waiting_llbot_login", "error"):
                    phase = "stopped"
                    message = "鲸鲸当前已停止，点击「一键启动」即可唤醒"

            # 实时同步三步指示灯与真实端口状态
            if not is_local_llm:
                steps[0]["label"] = "模型 API"
                steps[0]["state"] = "ready"
                steps[0]["detail"] = f"直连 API ({self.magpie_host})"
            elif magpie_ok:
                steps[0]["label"] = "本地代理"
                steps[0]["state"] = "ready"
                steps[0]["detail"] = f"在线 ({self.magpie_host}:{self.magpie_port})"
            elif steps[0]["state"] == "ready":
                steps[0]["label"] = "本地代理"
                steps[0]["state"] = "pending"
                steps[0]["detail"] = "未连接"

            steps[1]["label"] = "无头 QQ 内核" if (llbot_managed or headless_spec) else "LLBot 协议端"
            if qq_offline_detected:
                steps[1]["state"] = "error"
                steps[1]["detail"] = "QQ 已离线，需重新登录或重启内核"
            elif llbot_ok:
                steps[1]["state"] = "ready"
                tag = "后台无头运行中" if llbot_managed else "已连接"
                steps[1]["detail"] = f"{tag} ({self.llbot_host}:{self.llbot_port})"
            elif steps[1]["state"] == "ready":
                steps[1]["state"] = "pending"
                steps[1]["detail"] = "未连接"

            if running:
                steps[2]["state"] = "ready"
                steps[2]["detail"] = f"运行中 (PID {pid})"
            elif steps[2]["state"] == "ready":
                steps[2]["state"] = "stopped"
                steps[2]["detail"] = "已停止"
            if self._embedded and self._embedded.error:
                phase, message = "error", self._embedded.error
                steps[-1].update(state="error", detail="启动失败")

        return {
            "desktop_mode": True,
            "standalone": bool(getattr(sys, "frozen", False)),
            "groups": self.settings.all_group_ids,
            "phase": phase,
            "message": message,
            "shadow_mode": shadow_mode,
            "whale_running": running,
            "whale_pid": pid,
            "bootstrapping": bool(self._bootstrap_active),
            "needs_setup": needs_setup,
            "code_updated": self.has_code_update(),
            "process_reload_supported": self._on_reload_process is not None,
            "qq_online": qq_online,
            "needs_llbot_login": bool(qq_offline_detected or (not llbot_ok and phase == "waiting_llbot_login")),
            "llbot_webui_url": self.settings.llbot_webui_url,
            "llbot_webui_ok": llbot_webui_ok,
            "llbot_headless_managed": llbot_managed,
            "llbot_headless_available": headless_spec is not None,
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
                    "headless_managed": llbot_managed,
                    "headless_available": headless_spec is not None,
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

    def _pump_llbot_output(self, proc: Any) -> None:
        stdout = getattr(proc, "stdout", None)
        last_sign_err = ""
        sign_repeat_cnt = 0
        skip_get_status_lines = 0
        if stdout is not None:
            try:
                for raw_line in stdout:
                    clean = _clean_llbot_log_line(raw_line)
                    if not clean:
                        continue
                    # 抑制周期探活 get_status 与 meta_event 心跳噪音，避免撑爆日志文件
                    if "WebSocket 事件上报 meta_event" in clean:
                        continue
                    if "收到正向 Websocket 消息" in clean or "action: 'get_status'" in clean:
                        skip_get_status_lines = 4
                        continue
                    if skip_get_status_lines > 0 and (
                        clean in ("params: {},", "}") or clean.startswith("echo: 'whale2_call_")
                    ):
                        skip_get_status_lines -= 1
                        continue
                    skip_get_status_lines = 0

                    # 识别并限频记录 LLBot 签名卡死错误；若本地授权有效则自动重启无头内核自愈
                    is_sign_err = (
                        "authorization renewal failed" in clean
                        or "sign failed for wtlogin.trans_emp" in clean
                        or "online authorization or account binding required" in clean
                    )
                    if is_sign_err:
                        if clean == last_sign_err:
                            sign_repeat_cnt += 1
                        else:
                            last_sign_err = clean
                            sign_repeat_cnt = 1
                        self._llbot_sign_stuck_hits += 1
                        self._maybe_schedule_llbot_sign_recovery()
                        if sign_repeat_cnt > 1 and sign_repeat_cnt % 20 != 0:
                            continue
                    elif "[收-群]" in clean or "login success" in clean.lower():
                        self._llbot_sign_stuck_hits = 0
                        last_sign_err = ""
                        sign_repeat_cnt = 0

                    line = clean if clean.lower().startswith("[llbot]") else f"[llbot] {clean}"
                    self._record_log(line)
            except Exception:
                pass
        exit_code = proc.wait()
        self._record_log(f"[launcher] 后台无头 QQ 内核已退出（exit={exit_code}）")
        with self._lock:
            if self._managed_llbot_proc is proc:
                self._managed_llbot_proc = None

    def _maybe_schedule_llbot_sign_recovery(self) -> None:
        """当托管的无头 LLBot 因瞬时断网陷入签名重试死循环时，自动重启一次内核自愈（30 分钟冷却）。"""
        now = time.monotonic()
        with self._lock:
            if (
                self._shutdown_event.is_set()
                or self._llbot_recovering
                or self._llbot_sign_stuck_hits < 6
                or not self.is_managed_llbot_running()
                or (self._last_llbot_auto_restart_at > 0 and (now - self._last_llbot_auto_restart_at) < 1800.0)
            ):
                return
            self._llbot_recovering = True

        def _worker() -> None:
            try:
                status, data = self._login_bridge()._request_json("GET", "/api/auth-token/status")
                info = (data.get("data") or {}) if isinstance(data, dict) else {}
                token_valid = (
                    status == 200
                    and bool(info.get("hasToken"))
                    and str(info.get("validation") or "").lower() == "valid"
                    and info.get("online") is False
                )
                if token_valid:
                    self._last_llbot_auto_restart_at = time.monotonic()
                    self._llbot_sign_stuck_hits = 0
                    self.restart_managed_llbot(reason="检测到无头 QQ 内核签名卡死（本地授权有效），自动重启恢复")
            except Exception as exc:
                self._record_log(f"[launcher] 无头 QQ 签名状态自检异常（已跳过自动重启）: {exc!r}")
            finally:
                with self._lock:
                    self._llbot_recovering = False

        threading.Thread(target=_worker, name="whale2-llbot-recover", daemon=True).start()

    def restart_managed_llbot(self, *, reason: str = "手动重启无头 QQ 内核") -> dict[str, Any]:
        """重启由鲸鲸托管的无头 QQ 内核（不误杀用户外部手动运行的实例）。"""
        self._reload_settings_paths()
        exe = self._llbot_exe()
        if exe is None or not exe.exists():
            return {"ok": False, "message": "未配置有效的无头 QQ 内核路径（WHALE2_LLBOT_EXE_PATH）"}
        self._record_log(f"[launcher] {reason}…")
        self.stop_managed_llbot()
        self._llbot_sign_stuck_hits = 0
        time.sleep(0.8)
        ok = self._spawn_llbot_headless_or_fallback(exe)
        return {
            "ok": bool(ok),
            "message": "无头 QQ 内核已重启，等待自动恢复会话或扫码上线" if ok else "启动无头 QQ 内核失败",
        }

    def _spawn_llbot_headless_or_fallback(self, exe: Path) -> bool:
        """优先以无头 Node 子进程方式后台静默启动 LLBot；非 V9 目录结构则回落默认方式。"""
        if self._custom_launch_llbot is not None:
            res = self._custom_launch_llbot(exe)
            if res is not None and hasattr(res, "poll"):
                with self._lock:
                    self._managed_llbot_proc = res
                threading.Thread(
                    target=self._pump_llbot_output,
                    args=(res,),
                    name="whale2-llbot-log-pump",
                    daemon=True,
                ).start()
                return True
            return False

        spec = resolve_headless_llbot(
            exe,
            webui_port=self.llbot_webui_port,
            parent_pid=os.getpid(),
        )
        if spec is None:
            self._record_log(f"[launcher] 未检测到 bin/llbot/llbot.js 或 node，使用兼容方式启动：{exe}")
            _default_launch_llbot(exe)
            return False

        proc = subprocess.Popen(
            spec.command,
            cwd=str(spec.cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        with self._lock:
            self._managed_llbot_proc = proc
        self._record_log(
            f"[launcher] 已后台无头静默启动 QQ 内核（无弹窗，PID {proc.pid}，WebUI :{self.llbot_webui_port}）"
        )
        threading.Thread(
            target=self._pump_llbot_output,
            args=(proc,),
            name="whale2-llbot-log-pump",
            daemon=True,
        ).start()
        return True

    def stop_managed_llbot(self) -> dict[str, Any]:
        """仅回收由鲸鲸本次亲自启动的无头 LLBot 子进程，绝不误杀用户外部手动开启的实例。"""
        with self._lock:
            proc = self._managed_llbot_proc
            self._managed_llbot_proc = None
        if proc is None:
            return {"ok": True, "was_running": False}
        if proc.poll() is not None:
            return {"ok": True, "was_running": False}
        pid = int(getattr(proc, "pid", 0) or 0)
        self._record_log(f"[launcher] 正在关闭鲸鲸托管的无头 QQ 内核（PID {pid}）…")
        try:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                if sys.platform == "win32" and pid > 0:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        check=False,
                    )
                else:
                    proc.kill()
                proc.wait(timeout=2)
        except OSError:
            pass
        return {"ok": True, "was_running": True}

    def _login_bridge(self) -> LLBotLoginBridge:
        self._reload_settings_paths()
        return self._login_bridge_factory(
            self.settings.llbot_webui_url,
            self.settings.llbot_exe_path,
        )

    def get_qq_login_state(self, *, include_qr: bool = True) -> dict[str, Any]:
        """获取内置 QQ 登录态、快捷登录账号列表与二维码（仅本机回环）。"""
        self._reload_settings_paths()
        bridge = self._login_bridge()
        panel = bridge.get_login_panel(include_qr=include_qr)
        panel["webui_url"] = self.settings.llbot_webui_url
        panel["headless_managed"] = self.is_managed_llbot_running()
        panel["onebot_ready"] = bool(self._probe(self.llbot_host, self.llbot_port))
        return panel

    def qq_quick_login(self, uin: str) -> dict[str, Any]:
        res = self._login_bridge().quick_login(uin)
        if res.get("ok"):
            self._record_log("[launcher] 已在鲸鲸内发起 QQ 一键快捷登录")
        return res

    def qq_refresh_qr(self) -> dict[str, Any]:
        return self._login_bridge().refresh_qr()

    def qq_logout(self) -> dict[str, Any]:
        res = self._login_bridge().logout()
        if res.get("ok"):
            self._record_log("[launcher] 已退出当前 QQ 登录，可重新扫码切换账号")
        return res

    def get_qq_groups(self) -> dict[str, Any]:
        """从运行中的 OneBot 连接拉取机器人已加入的全部 QQ 群（供一键勾选添加）。"""
        worker = self._embedded
        if worker is None or not worker.is_alive():
            return {"ok": True, "available": False, "items": [], "message": "鲸鲸未启动或 QQ 未上线，可手动输入群号添加"}
        raw = worker.call_channel_sync("get_group_list", timeout=5.0)
        if not isinstance(raw, list):
            return {"ok": True, "available": False, "items": [], "message": "暂未获取到 QQ 群列表（请确认 QQ 在线），可手动输入群号添加"}
        managed = set(self.settings.all_group_ids)
        items = [
            {**g, "managed": g.get("group_id") in managed}
            for g in raw
            if isinstance(g, dict) and g.get("group_id")
        ]
        return {"ok": True, "available": True, "items": items}

    def get_group_members(self, group_id: str) -> dict[str, Any]:
        """从运行中的 OneBot 连接拉取指定群成员（供一键勾选同群其他机器人）。"""
        gid = (group_id or "").strip()
        worker = self._embedded
        if not gid or worker is None or not worker.is_alive():
            return {"ok": True, "available": False, "items": []}
        raw = worker.call_channel_sync("get_group_member_list", gid, timeout=6.0)
        if not isinstance(raw, list):
            return {"ok": True, "available": False, "items": []}
        return {"ok": True, "available": True, "items": raw}

    def add_managed_group(
        self,
        group_id: str,
        *,
        alias: str = "",
        restart_if_running: bool = False,
    ) -> dict[str, Any]:
        """一键新增托管群（写入 .env 并可选写入初始群备注名）。"""
        from whale2.runtime.group_profile import save_group_profile

        gid = (group_id or "").strip()
        if not gid or not gid.isdigit():
            raise ValueError("请输入有效的纯数字 QQ 群号")
        cur = list(self.settings.all_group_ids)
        added = gid not in cur
        if added:
            cur.append(gid)
            res = self.update_settings({"group_ids": ",".join(cur), "restart_if_running": restart_if_running})
        else:
            res = {"ok": True, "changed": [], "restarted": False}
        clean_alias = (alias or "").strip()
        if clean_alias:
            sub_ws = self.settings.for_group(gid).workspace_dir
            if not sub_ws.is_absolute():
                sub_ws = self.repo_root / sub_ws
            save_group_profile(sub_ws, {"alias": clean_alias}, merge=True)
        return {
            "ok": True,
            "added": added,
            "group_id": gid,
            "groups": self.settings.all_group_ids,
            "restarted": bool(res.get("restarted", False)),
        }

    def remove_managed_group(
        self,
        group_id: str,
        *,
        restart_if_running: bool = False,
    ) -> dict[str, Any]:
        """一键移除托管群（仅从托管列表移除，保留磁盘上的历史记忆文件防误删）。"""
        gid = (group_id or "").strip()
        cur = list(self.settings.all_group_ids)
        if gid not in cur:
            return {"ok": True, "removed": False, "groups": cur, "restarted": False}
        if len(cur) <= 1:
            raise ValueError("至少需要保留 1 个托管群，不能全部清空")
        remaining = [g for g in cur if g != gid]
        res = self.update_settings({"group_ids": ",".join(remaining), "restart_if_running": restart_if_running})
        return {
            "ok": True,
            "removed": True,
            "group_id": gid,
            "groups": self.settings.all_group_ids,
            "restarted": bool(res.get("restarted", False)),
        }

    def ensure_llbot(self) -> bool:
        self._reload_settings_paths()
        if self._probe(self.llbot_host, self.llbot_port):
            self._set_step("llbot", "ready", f"已连接 ({self.llbot_port})")
            return True
        already_webui = bool(self._probe(self.llbot_webui_host, self.llbot_webui_port))
        if not already_webui and not self.is_managed_llbot_running():
            exe = self._llbot_exe()
            if exe is None:
                self._set_step("llbot", "waiting_login", "请先配置无头 QQ 内核路径")
                self._record_log("[launcher] 未配置 LLBot 路径（WHALE2_LLBOT_EXE_PATH），等待 OneBot 11 端口上线…")
                return False
            if not exe.exists():
                self._set_step("llbot", "error", f"未找到 {exe.name}")
                self._record_log(f"[launcher] 未找到 LLBot 可执行文件：{exe}")
                return False
            self._set_step("llbot", "starting", "正在静默拉起无头内核…")
            try:
                self._spawn_llbot_headless_or_fallback(exe)
            except Exception as exc:
                self._set_step("llbot", "error", f"启动失败：{exc}")
                self._record_log(f"[launcher] 拉起无头 QQ 内核失败：{exc!r}")
                return False

        # 等待 OneBot 端口上线；若 WebUI 已启动且明确告知 QQ 未登录，提前放行进入鲸鲸内置扫码态
        deadline = time.monotonic() + max(0.0, self._llbot_wait_seconds)
        auto_login_grace_until = time.monotonic() + min(3.5, max(0.0, self._llbot_wait_seconds))
        while time.monotonic() < deadline:
            if self._cancel_bootstrap.is_set() or self._shutdown_event.is_set():
                return False
            if self._probe(self.llbot_host, self.llbot_port):
                self._set_step("llbot", "ready", f"已连接 ({self.llbot_port})")
                self._record_log("[launcher] QQ 协议通道已连接")
                return True
            if (
                time.monotonic() >= auto_login_grace_until
                and self._probe(self.llbot_webui_host, self.llbot_webui_port)
            ):
                panel = self._login_bridge().get_login_panel(include_qr=False)
                if panel.get("available") and not panel.get("online"):
                    return False
            time.sleep(self._poll_interval)
        if self._probe(self.llbot_host, self.llbot_port):
            self._set_step("llbot", "ready", f"已连接 ({self.llbot_port})")
            self._record_log("[launcher] QQ 协议通道已连接")
            return True
        return False

    def start_whale_process(self) -> dict[str, Any]:
        with self._lock:
            if self.is_whale_running():
                return {"ok": True, "already_running": True, "pid": self.whale_pid}
            self._embedded = None
            if self._spawn_whale is None:
                self._embedded = EmbeddedRuntime(self.settings)
                self._embedded.start()
                self._phase = "running"
                self._message = "鲸鲸已就绪，正在后台守护群聊"
                self._set_step("whale", "ready", f"运行中 (PID {os.getpid()})")
                self._record_log("[launcher] 已在桌面进程内启动鲸鲸 2.0 大脑")
                return {"ok": True, "pid": os.getpid()}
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
        thread = self._bootstrap_thread
        if thread and thread.is_alive():
            thread.join(timeout=3)
        with self._lock:
            proc = self._proc
            worker = self._embedded
        if worker:
            was_running = worker.is_alive()
            worker.stop()
            if worker.is_alive():
                return {"ok": False, "error": "鲸鲸运行时仍在关闭，请稍后重试"}
            with self._lock:
                self._embedded = None
                self._phase, self._message = "stopped", "鲸鲸已停止"
                self._set_step("whale", "stopped", "已停止")
            return {"ok": True, "was_running": was_running}
        if proc is None:
            with self._lock:
                self._phase = "stopped"
                self._message = "鲸鲸已停止"
                self._set_step("whale", "stopped", "已停止")
            return {"ok": True, "was_running": False}
        self._record_log("[launcher] 正在停止鲸鲸 2.0…")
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
        code_updated = self.has_code_update(force=True)
        if code_updated:
            self._record_log(
                "[launcher] 提示：检测到源码已更新，平滑重启大脑不会重载新 Python 代码，请点「重载应用」加载最新代码"
            )
        stopped = self.stop_whale()
        if not stopped["ok"]:
            return stopped
        res = self.start_bootstrap_async()
        res["code_updated"] = code_updated
        return res

    def request_reload_process(self, *, delay_seconds: float = 0.15) -> dict[str, Any]:
        """进程级重载：先返回响应，再有序停机释放端口/锁并拉起全新鲸鲸进程以加载最新代码。"""
        cb = self._on_reload_process
        if cb is None:
            return {
                "ok": False,
                "error": "当前模式不支持进程级重载，请彻底退出应用后重新打开",
            }
        self._shutdown_event.set()
        self._record_log("[launcher] 正在重载鲸鲸桌面进程以加载最新代码…")

        def _do_reload() -> None:
            if delay_seconds > 0:
                time.sleep(delay_seconds)
            cb()

        threading.Thread(target=_do_reload, name="whale2-reload-cb", daemon=True).start()
        return {
            "ok": True,
            "reloading": True,
            "message": "正在重载鲸鲸进程加载最新代码，几秒后自动重连",
        }

    def start_bootstrap_async(self, *, launch_deps: bool = True) -> dict[str, Any]:
        with self._lock:
            if self.is_whale_running():
                return {"ok": True, "status": "already_running", "pid": self.whale_pid}
            if self._bootstrap_active:
                return {"ok": True, "status": "bootstrapping"}
            self._bootstrap_active = True
            self._cancel_bootstrap.clear()
            self._phase = "bootstrapping"
            self._message = "正在自动检查并唤醒后台内核…"
            self._set_step("whale", "pending", "等待前置内核就绪")
            self._bootstrap_thread = threading.Thread(
                target=self._run_bootstrap_pipeline,
                args=(launch_deps,),
                name="whale2-bootstrap",
                daemon=True,
            )
            self._bootstrap_thread.start()
        return {"ok": True, "status": "bootstrapping"}

    def _run_bootstrap_pipeline(self, launch_deps: bool) -> None:
        try:
            if launch_deps:
                with self._lock:
                    self._message = "① 正在检查模型接口…"
                magpie_ok = self.ensure_magpie()
                if self._cancel_bootstrap.is_set() or self._shutdown_event.is_set():
                    return
                if not magpie_ok:
                    self._record_log("[launcher] 本地代理暂未在线，继续检查无头 QQ 内核（稍后可自动连通）")

                with self._lock:
                    self._message = "② 正在静默唤醒无头 QQ 内核…"
                llbot_ok = self.ensure_llbot()
                if self._cancel_bootstrap.is_set() or self._shutdown_event.is_set():
                    return
                if not llbot_ok:
                    with self._lock:
                        self._phase = "waiting_llbot_login"
                        self._message = "请在下方完成 QQ 扫码或一键快捷登录，上线后将自动唤醒鲸鲸"
                        self._set_step("llbot", "waiting_login", "等待 QQ 扫码或快捷登录…")
                    self._record_log(
                        "[launcher] 等待 QQ 登录上线（可直接在鲸鲸窗口内扫码或点一键快捷登录）"
                    )
                    while not self._cancel_bootstrap.is_set() and not self._shutdown_event.is_set():
                        if self._probe(self.llbot_host, self.llbot_port):
                            self._set_step("llbot", "ready", f"已连接 ({self.llbot_port})")
                            self._record_log("[launcher] 检测到 QQ 通道已上线，继续自动启动鲸鲸…")
                            break
                        time.sleep(min(2.0, self._poll_interval * 2))
                    if self._cancel_bootstrap.is_set() or self._shutdown_event.is_set():
                        return

            with self._lock:
                self._message = "③ 正在唤醒鲸鲸 2.0 大脑…"
            if not self._cancel_bootstrap.is_set() and not self._shutdown_event.is_set():
                self.start_whale_process()
        finally:
            with self._lock:
                self._bootstrap_active = False

    def _workspace_dir(self) -> Path:
        target = self.settings.workspace_dir
        return target if target.is_absolute() else (self.repo_root / target)

    def get_settings_payload(self) -> dict[str, Any]:
        return read_safe_settings(self.repo_root / ".env", self._workspace_dir(), fallback=self.settings)

    def update_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        restart_if_running = bool(payload.get("restart_if_running", False))
        res = save_settings_payload(self.repo_root / ".env", self.settings, payload)
        self._reload_settings_paths()
        if res["changed"]:
            self._record_log(f"[launcher] 已保存配置项：{', '.join(res['changed'])}")
        restarted = False
        if restart_if_running:
            restarted = self.restart_whale()["ok"]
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

    def open_memory_folder(self, group_id: str | None = None) -> dict[str, Any]:
        gid = (group_id or "").strip()
        target = (
            self.settings.for_group(gid).workspace_dir
            if gid and gid in self.settings.all_group_ids
            else self.settings.workspace_dir
        )
        if not target.is_absolute():
            target = self.repo_root / target
        target.mkdir(parents=True, exist_ok=True)
        self._open_folder(target)
        return {"ok": True, "path": str(target)}

    def open_llbot(self) -> dict[str, Any]:
        self._reload_settings_paths()
        if self._probe(self.llbot_webui_host, self.llbot_webui_port):
            self._open_url(self.settings.llbot_webui_url)
            self._record_log(f"[launcher] 已打开 LLBot 高级管理页：{self.settings.llbot_webui_url}")
            return {"ok": True, "opened": "webui", "url": self.settings.llbot_webui_url}
        exe = self._llbot_exe()
        if exe is not None and exe.exists():
            headless = self._spawn_llbot_headless_or_fallback(exe)
            if headless:
                return {"ok": True, "opened": "headless", "path": str(exe)}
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
        """彻底退出鲸鲸一体化应用；若无头 QQ 内核由鲸鲸亲自拉起则一并回收。"""
        self._shutdown_event.set()
        self.stop_whale()
        self.stop_managed_llbot()
        cb = self._on_shutdown
        if cb is not None:
            threading.Thread(target=cb, name="whale2-shutdown-cb", daemon=True).start()
        return {"ok": True, "message": "正在退出鲸鲸"}
