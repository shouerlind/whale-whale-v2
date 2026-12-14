from __future__ import annotations

import ctypes
import sys
import threading
from ctypes import wintypes
from pathlib import Path
from typing import Callable

# Win32 常量
_WM_NULL = 0x0000
_WM_DESTROY = 0x0002
_WM_CLOSE = 0x0010
_WM_COMMAND = 0x0111
_WM_USER = 0x0400
_WM_TRAYICON = _WM_USER + 20
_WM_LBUTTONUP = 0x0202
_WM_LBUTTONDBLCLK = 0x0203
_WM_RBUTTONUP = 0x0205

_NIM_ADD = 0x00000000
_NIM_DELETE = 0x00000002
_NIF_MESSAGE = 0x00000001
_NIF_ICON = 0x00000002
_NIF_TIP = 0x00000004

_IMAGE_ICON = 1
_LR_LOADFROMFILE = 0x0010
_LR_DEFAULTSIZE = 0x0040
_IDI_APPLICATION = 32512

_MF_STRING = 0x00000000
_MF_SEPARATOR = 0x00000800
_TPM_LEFTALIGN = 0x0000
_TPM_BOTTOMALIGN = 0x0020
_TPM_RIGHTBUTTON = 0x0002
_TPM_RETURNCMD = 0x0100

_CMD_OPEN = 1001
_CMD_TOGGLE = 1002
_CMD_RESTART = 1003
_CMD_LLBOT = 1004
_CMD_EXIT = 1005


class Win32TrayIcon:
    """
    零第三方依赖的 Windows 原生系统托盘图标：
    - 左键单击/双击托盘图标立刻唤出一体化应用窗口；
    - 右键弹出中文快捷菜单（打开控制台 / 启动或停止 / 重启 / 打开 LLBot / 彻底退出）；
    - 退出时严格清理托盘图标，不残留僵尸图标。
    """

    def __init__(
        self,
        *,
        icon_path: Path,
        tooltip: str = "鲸鲸 2.0 · 一体化桌面控制台",
        on_open_window: Callable[[], None],
        on_toggle_whale: Callable[[], None],
        on_restart_whale: Callable[[], None],
        on_open_llbot: Callable[[], None],
        on_exit: Callable[[], None],
        is_whale_running: Callable[[], bool],
    ) -> None:
        self.icon_path = Path(icon_path)
        self.tooltip = tooltip
        self._on_open_window = on_open_window
        self._on_toggle_whale = on_toggle_whale
        self._on_restart_whale = on_restart_whale
        self._on_open_llbot = on_open_llbot
        self._on_exit = on_exit
        self._is_whale_running = is_whale_running
        self._thread: threading.Thread | None = None
        self._hwnd: int | None = None
        self._ready = threading.Event()
        self._stopped = threading.Event()

    def start(self) -> bool:
        if sys.platform != "win32":
            return False
        if self._thread is not None and self._thread.is_alive():
            return True
        self._thread = threading.Thread(
            target=self._run_loop,
            name="whale2-win32-tray",
            daemon=True,
        )
        self._thread.start()
        self._ready.wait(timeout=3.0)
        return self._hwnd is not None

    def stop(self) -> None:
        self._stopped.set()
        if sys.platform != "win32":
            return
        hwnd = self._hwnd
        if hwnd:
            try:
                user32 = ctypes.windll.user32
                user32.PostMessageW.argtypes = [
                    wintypes.HWND,
                    wintypes.UINT,
                    wintypes.WPARAM,
                    wintypes.LPARAM,
                ]
                user32.PostMessageW.restype = wintypes.BOOL
                user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
            except Exception:
                pass
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def _run_loop(self) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        shell32 = ctypes.windll.shell32

        LRESULT = ctypes.c_ssize_t
        WNDPROC = ctypes.WINFUNCTYPE(
            LRESULT,
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        )

        class WNDCLASSW(ctypes.Structure):
            _fields_ = [
                ("style", wintypes.UINT),
                ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
            ]

        class NOTIFYICONDATAW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("hWnd", wintypes.HWND),
                ("uID", wintypes.UINT),
                ("uFlags", wintypes.UINT),
                ("uCallbackMessage", wintypes.UINT),
                ("hIcon", wintypes.HICON),
                ("szTip", ctypes.c_wchar * 128),
            ]

        user32.DefWindowProcW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.DefWindowProcW.restype = LRESULT
        user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
        user32.RegisterClassW.restype = wintypes.ATOM
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.HMENU,
            wintypes.HINSTANCE,
            wintypes.LPVOID,
        ]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.DestroyWindow.argtypes = [wintypes.HWND]
        user32.DestroyWindow.restype = wintypes.BOOL
        user32.PostQuitMessage.argtypes = [ctypes.c_int]
        user32.GetMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        ]
        user32.GetMessageW.restype = wintypes.BOOL
        user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.DispatchMessageW.restype = LRESULT
        user32.LoadImageW.argtypes = [
            wintypes.HINSTANCE,
            wintypes.LPCWSTR,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.LoadImageW.restype = wintypes.HANDLE
        user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
        user32.LoadIconW.restype = wintypes.HICON
        user32.DestroyIcon.argtypes = [wintypes.HICON]
        user32.CreatePopupMenu.restype = wintypes.HMENU
        user32.AppendMenuW.argtypes = [
            wintypes.HMENU,
            wintypes.UINT,
            wintypes.UINT,
            wintypes.LPCWSTR,
        ]
        user32.AppendMenuW.restype = wintypes.BOOL
        user32.TrackPopupMenu.argtypes = [
            wintypes.HMENU,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.LPVOID,
        ]
        user32.TrackPopupMenu.restype = wintypes.BOOL
        user32.DestroyMenu.argtypes = [wintypes.HMENU]
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        user32.PostMessageW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
        shell32.Shell_NotifyIconW.restype = wintypes.BOOL
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE

        def _dispatch_async(fn: Callable[[], None]) -> None:
            threading.Thread(target=fn, daemon=True).start()

        def _show_menu(hwnd: int) -> None:
            menu = user32.CreatePopupMenu()
            if not menu:
                return
            try:
                running = False
                try:
                    running = bool(self._is_whale_running())
                except Exception:
                    pass
                user32.AppendMenuW(menu, _MF_STRING, _CMD_OPEN, "打开鲸鲸 2.0 控制台")
                user32.AppendMenuW(menu, _MF_SEPARATOR, 0, None)
                toggle_label = "停止鲸鲸" if running else "一键启动鲸鲸"
                user32.AppendMenuW(menu, _MF_STRING, _CMD_TOGGLE, toggle_label)
                user32.AppendMenuW(menu, _MF_STRING, _CMD_RESTART, "重启鲸鲸")
                user32.AppendMenuW(menu, _MF_STRING, _CMD_LLBOT, "打开 LLBot 登录/管理页")
                user32.AppendMenuW(menu, _MF_SEPARATOR, 0, None)
                user32.AppendMenuW(menu, _MF_STRING, _CMD_EXIT, "彻底退出鲸鲸（保留 magpie 与 LLBot）")

                pt = wintypes.POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                user32.SetForegroundWindow(hwnd)
                cmd = int(
                    user32.TrackPopupMenu(
                        menu,
                        _TPM_LEFTALIGN | _TPM_BOTTOMALIGN | _TPM_RIGHTBUTTON | _TPM_RETURNCMD,
                        pt.x,
                        pt.y,
                        0,
                        hwnd,
                        None,
                    )
                )
                user32.PostMessageW(hwnd, _WM_NULL, 0, 0)
                if cmd == _CMD_OPEN:
                    _dispatch_async(self._on_open_window)
                elif cmd == _CMD_TOGGLE:
                    _dispatch_async(self._on_toggle_whale)
                elif cmd == _CMD_RESTART:
                    _dispatch_async(self._on_restart_whale)
                elif cmd == _CMD_LLBOT:
                    _dispatch_async(self._on_open_llbot)
                elif cmd == _CMD_EXIT:
                    _dispatch_async(self._on_exit)
            finally:
                user32.DestroyMenu(menu)

        def _wnd_proc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == _WM_TRAYICON:
                event = lparam & 0xFFFF
                if event == _WM_LBUTTONUP:
                    _dispatch_async(self._on_open_window)
                    return 0
                if event == _WM_RBUTTONUP:
                    _show_menu(hwnd)
                    return 0
            elif msg == _WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
            elif msg == _WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
            return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))

        wndproc_ref = WNDPROC(_wnd_proc)
        hinstance = kernel32.GetModuleHandleW(None)
        class_name = f"WhaleWhale2Tray_{id(self)}"
        wc = WNDCLASSW()
        wc.lpfnWndProc = wndproc_ref
        wc.hInstance = hinstance
        wc.lpszClassName = class_name
        user32.RegisterClassW(ctypes.byref(wc))

        hwnd = user32.CreateWindowExW(
            0, class_name, "WhaleWhale2Tray", 0, 0, 0, 0, 0, None, None, hinstance, None
        )
        if not hwnd:
            self._ready.set()
            return

        hicon = None
        loaded_custom_icon = False
        if self.icon_path.is_file():
            hicon = user32.LoadImageW(
                None,
                str(self.icon_path),
                _IMAGE_ICON,
                0,
                0,
                _LR_LOADFROMFILE | _LR_DEFAULTSIZE,
            )
            loaded_custom_icon = bool(hicon)
        if not hicon:
            hicon = user32.LoadIconW(None, ctypes.cast(_IDI_APPLICATION, wintypes.LPCWSTR))

        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = _NIF_MESSAGE | _NIF_ICON | _NIF_TIP
        nid.uCallbackMessage = _WM_TRAYICON
        nid.hIcon = hicon
        nid.szTip = self.tooltip[:127]

        shell32.Shell_NotifyIconW(_NIM_ADD, ctypes.byref(nid))
        self._hwnd = int(hwnd)
        self._ready.set()

        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            shell32.Shell_NotifyIconW(_NIM_DELETE, ctypes.byref(nid))
            if loaded_custom_icon and hicon:
                user32.DestroyIcon(hicon)
            self._hwnd = None
