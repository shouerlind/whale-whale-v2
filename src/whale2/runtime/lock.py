from __future__ import annotations

import ctypes
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

CST = timezone(timedelta(hours=8))

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5


class InstanceLockError(RuntimeError):
    """检测到已有存活鲸鲸实例占用锁文件时抛出，用于防止手滑双开。"""


def is_pid_alive(pid: int) -> bool:
    """判断指定 PID 进程当前是否存活（纯标准库实现，兼容 Windows 与 POSIX）。"""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            err = ctypes.get_last_error()
            return err == _ERROR_ACCESS_DENIED
        try:
            exit_code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _read_lock_pid(lock_path: Path) -> int | None:
    try:
        raw = lock_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and data.get("pid") is not None:
            return int(data["pid"])
    except (ValueError, TypeError):
        pass
    try:
        return int(raw.splitlines()[0].strip())
    except (ValueError, TypeError):
        return None


class SingleInstanceLock:
    """
    基于 PID 文件的轻量单实例锁：
    - 使用 O_CREAT | O_EXCL 原子抢锁；
    - 检测到活体进程占用时抛出 InstanceLockError 拒绝双开；
    - 检测到上次异常崩溃残留的死 PID 锁文件时自动清理并安全接管；
    - 正常退出 release() 时仅删除属于自己 PID 的锁文件，幂等安全。
    """

    def __init__(
        self,
        lock_path: Path | str,
        *,
        pid: int | None = None,
        is_alive_fn: Callable[[int], bool] | None = None,
    ) -> None:
        self.lock_path = Path(lock_path)
        self._pid = int(pid) if pid is not None else os.getpid()
        self._is_alive = is_alive_fn or is_pid_alive
        self._acquired = False

    @property
    def acquired(self) -> bool:
        return self._acquired

    def acquire(self) -> None:
        if self._acquired:
            return
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "pid": self._pid,
                "started_at": datetime.now(tz=CST).isoformat(),
            },
            ensure_ascii=False,
        ).encode("utf-8")

        for _ in range(3):
            try:
                fd = os.open(
                    str(self.lock_path),
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                )
            except FileExistsError:
                existing_pid = _read_lock_pid(self.lock_path)
                if (
                    existing_pid is not None
                    and existing_pid != self._pid
                    and self._is_alive(existing_pid)
                ):
                    raise InstanceLockError(
                        f"检测到另一个鲸鲸实例正在运行（PID={existing_pid}，锁文件：{self.lock_path}），"
                        "已拒绝重复启动以防群里双发。"
                    )
                # 死锁残留（进程已退出或损坏空文件）：移除后重试原子抢锁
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
            owner_pid = _read_lock_pid(self.lock_path)
            if owner_pid is None or owner_pid == self._pid:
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
