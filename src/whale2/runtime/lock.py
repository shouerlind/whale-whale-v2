from __future__ import annotations

import ctypes
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

CST = timezone(timedelta(hours=8))

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5
_WINDOWS_EPOCH_DIFF_100NS = 116444736000000000
_WHALE_IMAGE_NAMES = frozenset({"python.exe", "pythonw.exe", "py.exe", "whalewhale.exe"})


class InstanceLockError(RuntimeError):
    """检测到已有存活鲸鲸实例占用锁文件时抛出，用于防止手滑双开。"""


@dataclass(frozen=True)
class ProcessIdentity:
    """运行中进程的轻量化身份指纹，用于识破 Windows PID 复用导致的假冲突。"""

    alive: bool
    create_time_100ns: int | None = None
    image_name: str = ""

    @property
    def create_unix_seconds(self) -> float | None:
        if self.create_time_100ns is None or self.create_time_100ns <= _WINDOWS_EPOCH_DIFF_100NS:
            return None
        return (self.create_time_100ns - _WINDOWS_EPOCH_DIFF_100NS) / 10_000_000.0


def inspect_process(pid: int) -> ProcessIdentity:
    """检查指定 PID 是否存活，并在 Windows 上同时读取进程创建时间与映像名。"""
    if pid <= 0:
        return ProcessIdentity(alive=False)
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            err = ctypes.get_last_error()
            return ProcessIdentity(alive=(err == _ERROR_ACCESS_DENIED))
        try:
            exit_code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return ProcessIdentity(alive=False)
            if exit_code.value != _STILL_ACTIVE:
                return ProcessIdentity(alive=False)

            create_time_100ns: int | None = None

            class _FILETIME(ctypes.Structure):
                _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

            ft_create, ft_exit, ft_kernel, ft_user = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
            if kernel32.GetProcessTimes(
                handle,
                ctypes.byref(ft_create),
                ctypes.byref(ft_exit),
                ctypes.byref(ft_kernel),
                ctypes.byref(ft_user),
            ):
                create_time_100ns = (int(ft_create.dwHighDateTime) << 32) | int(ft_create.dwLowDateTime)

            image_name = ""
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.c_uint32(len(buf))
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                raw_path = buf.value or ""
                if raw_path:
                    image_name = os.path.basename(raw_path).lower()

            return ProcessIdentity(
                alive=True,
                create_time_100ns=create_time_100ns,
                image_name=image_name,
            )
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return ProcessIdentity(alive=False)
    except PermissionError:
        return ProcessIdentity(alive=True)
    except OSError:
        return ProcessIdentity(alive=False)
    return ProcessIdentity(alive=True)


def is_pid_alive(pid: int) -> bool:
    """判断指定 PID 进程当前是否存活（纯标准库实现，兼容 Windows 与 POSIX）。"""
    return inspect_process(pid).alive


def _read_lock_meta(lock_path: Path) -> dict[str, Any] | None:
    try:
        raw = lock_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and data.get("pid") is not None:
            return {
                "pid": int(data["pid"]),
                "started_at": str(data.get("started_at") or ""),
                "create_time_100ns": (
                    int(data["create_time_100ns"])
                    if data.get("create_time_100ns") is not None
                    else None
                ),
                "image_name": str(data.get("image_name") or "").lower(),
            }
    except (ValueError, TypeError):
        pass
    try:
        return {
            "pid": int(raw.splitlines()[0].strip()),
            "started_at": "",
            "create_time_100ns": None,
            "image_name": "",
        }
    except (ValueError, TypeError):
        return None


def _is_recycled_pid(meta: dict[str, Any], live: ProcessIdentity) -> bool:
    """结合内核创建时间与可执行映像名，判断锁文件里的 PID 是否已被系统复用给无关进程。"""
    recorded_ct = meta.get("create_time_100ns")
    if recorded_ct is not None and live.create_time_100ns is not None:
        if int(recorded_ct) != int(live.create_time_100ns):
            return True

    started_at_raw = str(meta.get("started_at") or "").strip()
    if started_at_raw and live.create_unix_seconds is not None:
        try:
            lock_ts = datetime.fromisoformat(started_at_raw).timestamp()
            # 进程是在写锁之后才诞生的，绝不可能是当初写锁的那个旧鲸鲸进程
            if live.create_unix_seconds > lock_ts + 10.0:
                return True
        except ValueError:
            pass

    if live.image_name:
        recorded_img = str(meta.get("image_name") or "").lower()
        if recorded_img and live.image_name != recorded_img:
            return True
        if not recorded_img and live.image_name not in _WHALE_IMAGE_NAMES:
            return True
    return False


class SingleInstanceLock:
    """
    基于 PID 文件的轻量单实例锁：
    - 使用 O_CREAT | O_EXCL 原子抢锁；
    - 检测到活体鲸鲸进程占用时抛出 InstanceLockError 拒绝双开；
    - 自动识别进程已退出或 Windows PID 被复用给无关进程（如浏览器）的失效锁并安全接管；
    - 正常退出 release() 时仅删除属于自己 PID 的锁文件，幂等安全。
    """

    def __init__(
        self,
        lock_path: Path | str,
        *,
        pid: int | None = None,
        is_alive_fn: Callable[[int], bool] | None = None,
        inspect_fn: Callable[[int], ProcessIdentity] | None = None,
    ) -> None:
        self.lock_path = Path(lock_path)
        self._pid = int(pid) if pid is not None else os.getpid()
        self._custom_is_alive = is_alive_fn
        self._inspect = inspect_fn or inspect_process
        self._acquired = False

    @property
    def acquired(self) -> bool:
        return self._acquired

    def _owner_is_live(self, meta: dict[str, Any]) -> bool:
        existing_pid = int(meta["pid"])
        if existing_pid == self._pid:
            return False
        if self._custom_is_alive is not None:
            return bool(self._custom_is_alive(existing_pid))
        live = self._inspect(existing_pid)
        if not live.alive:
            return False
        return not _is_recycled_pid(meta, live)

    def acquire(self) -> None:
        if self._acquired:
            return
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self_info = (
            self._inspect(self._pid)
            if self._custom_is_alive is None
            else ProcessIdentity(alive=True)
        )
        payload_obj: dict[str, Any] = {
            "pid": self._pid,
            "started_at": datetime.now(tz=CST).isoformat(),
        }
        if self_info.create_time_100ns is not None:
            payload_obj["create_time_100ns"] = self_info.create_time_100ns
        if self_info.image_name:
            payload_obj["image_name"] = self_info.image_name
        payload = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")

        for _ in range(3):
            try:
                fd = os.open(
                    str(self.lock_path),
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                )
            except FileExistsError:
                meta = _read_lock_meta(self.lock_path)
                if meta is not None and self._owner_is_live(meta):
                    raise InstanceLockError(
                        f"检测到另一个鲸鲸实例正在运行（PID={meta['pid']}，锁文件：{self.lock_path}），"
                        "已拒绝重复启动以防群里双发。"
                    )
                # 死锁残留（进程已退出、PID 已被复用或文件损坏）：移除后重试原子抢锁
                try:
                    self.lock_path.unlink(missing_ok=True)
                except OSError as exc:
                    raise InstanceLockError(
                        f"无法清理失效锁文件 {self.lock_path}: {exc}"
                    ) from exc
                continue
            try:
                os.write(fd, payload)
            finally:
                os.close(fd)
            self._acquired = True
            return

        raise InstanceLockError(f"并发抢占实例锁失败：{self.lock_path}")

    def release(self) -> None:
        if not self._acquired:
            return
        try:
            meta = _read_lock_meta(self.lock_path)
            if meta is None or int(meta["pid"]) == self._pid:
                self.lock_path.unlink(missing_ok=True)
        except OSError:
            pass
        finally:
            self._acquired = False

    def __enter__(self) -> SingleInstanceLock:
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
