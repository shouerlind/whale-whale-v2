"""在桌面进程的工作线程里运行群聊事件循环并管理 SQLite 连接。"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from typing import TYPE_CHECKING

from whale2.config import Settings
from whale2.runtime.bootstrap import run_configured
from whale2.runtime.lock import InstanceLockError

if TYPE_CHECKING:
    from whale2.runtime.context import GroupContext
    from whale2.runtime.runner import WhaleRuntime


class EmbeddedRuntime(threading.Thread):
    def __init__(self, settings: Settings) -> None:
        super().__init__(name="whale2-runtime", daemon=True)
        self.settings = settings.model_copy(update={"web_console_enabled": False})
        self.context: GroupContext | None = None
        self.contexts: dict[str, GroupContext] = {}
        self._channel: object | None = None
        self.error = ""
        self._task: asyncio.Task | None = None
        self._stopping = threading.Event()

    def run(self) -> None:
        try:
            asyncio.run(self._run())
        except asyncio.CancelledError:
            pass
        except InstanceLockError:
            self.error = "已有鲸鲸实例在运行，请先停止旧实例"
        except OSError as exc:
            self.error = f"鲸鲸启动失败（系统错误 {exc.errno}）"
        except (RuntimeError, ValueError, sqlite3.Error) as exc:
            self.error = f"运行时已停止（{type(exc).__name__}）"
        finally:
            self._task = None
            self._channel = None
            self.context = None
            self.contexts = {}

    async def _run(self) -> None:
        self._task = asyncio.current_task()
        if not self._stopping.is_set():
            await run_configured(self.settings, self._ready)

    def _ready(self, runtime: object) -> None:
        self._channel = getattr(runtime, "channel", None)
        ctx = getattr(runtime, "ctx", None)
        self.context = ctx
        ctxs = getattr(runtime, "contexts", None)
        if isinstance(ctxs, dict) and ctxs:
            self.contexts = dict(ctxs)
        elif ctx is not None:
            self.contexts = {ctx.group_id: ctx}

    def call_channel_sync(self, method_name: str, *args: object, timeout: float = 5.0) -> object:
        """线程安全地在嵌入式事件循环上调用通道异步方法（如拉取群列表/群成员）。"""
        task = self._task
        channel = self._channel
        if task is None or task.done() or channel is None:
            return None
        fn = getattr(channel, method_name, None)
        if not callable(fn):
            return None
        try:
            loop = task.get_loop()
            fut = asyncio.run_coroutine_threadsafe(fn(*args), loop)
            return fut.result(timeout=timeout)
        except Exception:
            return None

    def stop(self) -> None:
        self._stopping.set()
        task = self._task
        if task and not task.done():
            try:
                task.get_loop().call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass  # 运行时已自行关闭
        self.join(timeout=8)
