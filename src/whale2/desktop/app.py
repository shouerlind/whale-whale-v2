from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import threading
import time
import webbrowser
from ctypes import wintypes
from pathlib import Path
from typing import Callable
from urllib.request import ProxyHandler, Request, build_opener

from whale2.config import Settings, load_settings
from whale2.desktop.settings_store import resolve_asset_path
from whale2.desktop.supervisor import DesktopSupervisor
from whale2.desktop.tray import Win32TrayIcon
from whale2.memory.store import L0Store
from whale2.memory.workspace import MemoryWorkspace
from whale2.runtime.context import GroupContext
from whale2.web.server import LocalWebConsole

PACKAGED = bool(getattr(sys, "frozen", False))
REPO_ROOT = (
    Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "WhaleWhale" / "Desktop"
    if PACKAGED else Path(__file__).resolve().parents[3]
)
_NO_PROXY_OPENER = build_opener(ProxyHandler({}))


def find_app_browser() -> Path | None:
    """优先查找本机 Edge / Chrome 以启动无地址栏独立软件窗口，零额外安装包依赖。"""
    pf86 = os.environ.get("ProgramFiles(x86)", "")
    pf = os.environ.get("ProgramFiles", "")
    local_app = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe" if pf86 else None,
        Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe" if pf else None,
        Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe" if pf else None,
        Path(pf86) / "Google" / "Chrome" / "Application" / "chrome.exe" if pf86 else None,
        Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe" if local_app else None,
    ]
    for path in candidates:
        if path is not None and path.is_file():
            return path
    return None


def build_app_window_command(
    browser_exe: Path,
    url: str,
    profile_dir: Path,
    *,
    width: int = 1280,
    height: int = 840,
) -> list[str]:
    return [
        str(browser_exe),
        f"--app={url}",
        f"--window-size={int(width)},{int(height)}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
    ]


def focus_existing_window(title_keywords: tuple[str, ...] = ("鲸鲸 2.0", "127.0.0.1:18345")) -> bool:
    """查找已打开的鲸鲸独立窗口并将其还原置顶；找到并激活返回 True，避免重复多开窗口。"""
    if sys.platform != "win32":
        return False
    user32 = ctypes.windll.user32
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL

    found_hwnd: list[int] = []

    def _cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value or ""
        if any(kw in title for kw in title_keywords):
            found_hwnd.append(int(hwnd))
            return False
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    if not found_hwnd:
        return False

    hwnd = found_hwnd[0]
    _SW_RESTORE = 9
    _SW_SHOW = 5
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, _SW_RESTORE)
    else:
        user32.ShowWindow(hwnd, _SW_SHOW)
    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)
    return True


_WINDOW_OPEN_LOCK = threading.Lock()
_LAST_WINDOW_OPEN_AT = 0.0
_WINDOW_OPEN_DEBOUNCE_SECONDS = 2.0


def open_desktop_window(
    url: str,
    profile_dir: Path,
    *,
    focus_fn: Callable[[], bool] | None = None,
    debounce_seconds: float = _WINDOW_OPEN_DEBOUNCE_SECONDS,
) -> str:
    """
    打开或聚焦唯一一体化应用窗口：
    1. 若已有鲸鲸窗口打开，直接还原置顶（不重复多开）；
    2. 内置短时防抖，双击托盘图标绝不会同时弹出多个窗口；
    3. 仅当无现有窗口时才拉起 Edge/Chrome 独立 App 窗口（找不到时回落默认浏览器）。
    """
    global _LAST_WINDOW_OPEN_AT
    focus = focus_fn or focus_existing_window
    with _WINDOW_OPEN_LOCK:
        if focus():
            _LAST_WINDOW_OPEN_AT = time.monotonic()
            return "focused"
        now = time.monotonic()
        if debounce_seconds > 0 and (now - _LAST_WINDOW_OPEN_AT) < debounce_seconds:
            return "debounced"
        _LAST_WINDOW_OPEN_AT = now

    browser = find_app_browser()
    if browser is not None:
        profile_dir.mkdir(parents=True, exist_ok=True)
        cmd = build_app_window_command(browser, url, profile_dir)
        subprocess.Popen(
            cmd,
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
            close_fds=True,
        )
        return "app_window"
    webbrowser.open(url)
    return "browser"


def probe_existing_console(url: str) -> dict[str, object] | None:
    """检查 127.0.0.1 管理台是否已在运行，避免重复启动宿主并支持再次双击直接唤出窗口。"""
    try:
        req = Request(f"{url.rstrip('/')}/api/app/state", method="GET")
        with _NO_PROXY_OPENER.open(req, timeout=0.6) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                return data if isinstance(data, dict) else {}
    except Exception:
        pass
    try:
        req = Request(f"{url.rstrip('/')}/api/status", method="GET")
        with _NO_PROXY_OPENER.open(req, timeout=0.6) as resp:
            if resp.status == 200:
                return {"desktop_mode": False}
    except Exception:
        pass
    return None


def _resolve_repo_path(repo_root: Path, raw: Path) -> Path:
    return raw if raw.is_absolute() else (repo_root / raw)


def build_relaunch_command_and_env(
    repo_root: Path,
    *,
    executable: str | None = None,
    packaged: bool | None = None,
    base_env: dict[str, str] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """构造进程级重载时的子进程命令与环境（确保跨盘 .venv/site-packages 与 src 完整继承）。"""
    exe = executable or sys.executable
    is_pkg = PACKAGED if packaged is None else bool(packaged)
    env = dict(os.environ if base_env is None else base_env)
    if is_pkg:
        return [exe, "--no-window"], env

    root = Path(repo_root)
    extra_paths = [str(root / ".venv" / "Lib" / "site-packages"), str(root / "src")]
    existing = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    merged: list[str] = []
    for item in (*extra_paths, *existing):
        if item and item not in merged:
            merged.append(item)
    env["PYTHONPATH"] = os.pathsep.join(merged)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return [exe, "-m", "whale2.desktop.app", "--no-window"], env


def relaunch_desktop_process(repo_root: Path) -> None:
    """在当前宿主完全释放端口与锁后，无黑框拉起全新桌面进程（不重复弹新窗口）。"""
    cmd, env = build_relaunch_command_and_env(repo_root)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
        subprocess, "DETACHED_PROCESS", 0
    )
    subprocess.Popen(
        cmd,
        cwd=str(repo_root),
        env=env,
        creationflags=creationflags,
        close_fds=True,
    )


class DesktopAppHost:
    """鲸鲸 2.0 一体化桌面应用宿主：单端口管理台 + 自动联启管家 + 原生托盘 + 独立窗口。"""

    def __init__(self, repo_root: Path = REPO_ROOT, settings: Settings | None = None) -> None:
        self.repo_root = Path(repo_root)
        self.settings = settings or load_settings()
        self.profile_dir = self.repo_root / "data" / "app_window_profile"
        self.icon_path = Path(__file__).resolve().parents[1] / "web" / "static" / "whale.ico"
        self._stop_event = threading.Event()
        self._relaunch_on_exit = False

        ws_dir = _resolve_repo_path(self.repo_root, self.settings.workspace_dir)
        l0_path = _resolve_repo_path(self.repo_root, self.settings.l0_db_path)
        self.settings.workspace_dir = ws_dir
        self.settings.l0_db_path = l0_path
        self.settings.pid_lock_path = _resolve_repo_path(self.repo_root, self.settings.pid_lock_path)
        self.settings.shadow_log_path = _resolve_repo_path(
            self.repo_root, self.settings.shadow_log_path
        )
        self.settings.snapshots_dir = _resolve_repo_path(
            self.repo_root, self.settings.snapshots_dir
        )
        self.settings.eval_output_dir = _resolve_repo_path(
            self.repo_root, self.settings.eval_output_dir
        )

        self.workspace = MemoryWorkspace(ws_dir)
        self.workspace.ensure_initialized()
        self.icon_path = resolve_asset_path(ws_dir, "icon") or (
            Path(__file__).resolve().parents[1] / "web" / "static" / "whale.ico"
        )
        self.l0 = L0Store(l0_path)
        self.ctx = GroupContext(self.settings, self.l0, workspace=self.workspace)
        self.supervisor = DesktopSupervisor(
            self.repo_root,
            self.settings,
            on_shutdown=self.stop,
            on_reload_process=self.request_reload,
        )
        self.console = LocalWebConsole(
            self.ctx,
            host=self.settings.web_console_host,
            port=self.settings.web_console_port,
            enabled=True,
            app_controller=self.supervisor,
        )
        self.tray = Win32TrayIcon(
            icon_path=self.icon_path,
            on_open_window=self.open_window,
            on_toggle_whale=self._toggle_whale,
            on_restart_whale=self.supervisor.restart_whale,
            on_open_llbot=self._open_llbot_safe,
            on_exit=self.supervisor.request_shutdown,
            is_whale_running=self.supervisor.is_whale_running,
        )

    def _toggle_whale(self) -> None:
        if self.supervisor.is_whale_running():
            self.supervisor.stop_whale()
        else:
            self.supervisor.start_bootstrap_async(launch_deps=True)

    def _open_llbot_safe(self) -> None:
        try:
            open_desktop_window(f"{self.console.url}/#qq-login", self.profile_dir)
        except Exception:
            pass

    def open_window(self) -> None:
        open_desktop_window(self.console.url, self.profile_dir)

    def stop(self) -> None:
        self._stop_event.set()
        self.tray.stop()

    def request_reload(self) -> None:
        self._relaunch_on_exit = True
        self.stop()

    def run_forever(self) -> None:
        self.console.start()
        self.tray.start()
        if "--no-window" not in sys.argv[1:]:
            self.open_window()
        self.supervisor.start_bootstrap_async(launch_deps=True)
        try:
            while not self._stop_event.is_set():
                self._stop_event.wait(timeout=0.5)
        except KeyboardInterrupt:
            pass
        finally:
            self.supervisor.stop_whale()
            self.supervisor.stop_managed_llbot()
            self.tray.stop()
            self.console.stop()
            self.l0.close()
            if self._relaunch_on_exit:
                try:
                    relaunch_desktop_process(self.repo_root)
                except Exception:
                    pass


def main() -> None:
    REPO_ROOT.mkdir(parents=True, exist_ok=True)
    os.chdir(REPO_ROOT)
    first_launch = PACKAGED and not (REPO_ROOT / ".env").exists()
    if first_launch:
        settings = Settings(
            _env_file=None,
            llm_base_url="https://api.deepseek.com/v1",
            fast_model="deepseek-chat",
            sleep_model="deepseek-chat",
            vision_model="deepseek-chat",
            llm_api_key="",
        )
    else:
        settings = load_settings()
    url = f"http://{settings.web_console_host}:{settings.web_console_port}"
    existing = probe_existing_console(url)
    if existing is not None:
        if "--no-window" not in sys.argv[1:]:
            open_desktop_window(url, REPO_ROOT / "data" / "app_window_profile")
        return
    host = DesktopAppHost(REPO_ROOT, settings)
    if sys.stdout is None:
        # pythonw 没有控制台，将进程内运行时的输出交给已有日志面板。
        sys.stdout = host.supervisor.log_stream()
    host.run_forever()


if __name__ == "__main__":
    main()
