from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import Any, Protocol

from whale2.brain.agent import AgentTurnResult
from whale2.brain.conversation import focus_message
from whale2.brain.planner import PlanAction
from whale2.brain.sleep import SleepConsolidator
from whale2.channel.onebot11 import ChannelAdapter, IncomingMessage
from whale2.config import Settings
from whale2.legacy_db import ChatMessage
from whale2.memory.life import LifeController
from whale2.memory.store import L0Store
from whale2.memory.workspace import MemoryWorkspace
from whale2.runtime.bootstrap import build_runtime, main
from whale2.runtime.context import (
    CST, DAILY_COUNTERS_KEY, RATE_FUSE_STATE_KEY, SLEEP_CURSOR_KEY,
    VOICE_QUOTA_STATE_KEY, GroupContext, is_feedback_signal,
)
from whale2.runtime.delivery import DeliveryPipeline, DeliveryReceipt, record_turn_decision
from whale2.runtime.health import HealthMonitor
from whale2.runtime.lock import SingleInstanceLock
from whale2.runtime.media import MediaEnricher
from whale2.runtime.owner_commands import OwnerCommandRouter
from whale2.runtime.scheduler import BackgroundScheduler, should_start_cold_chat
from whale2.runtime.storage import WorkspaceSnapshotManager
from whale2.runtime.telemetry import RuntimeStatusSnapshot, build_status_snapshot
from whale2.tools.checkin import BreezeCheckinClient
from whale2.tools.link import LinkSummaryCache
from whale2.tools.stickers import StickerPicker
from whale2.tools.vision import VisionCache
from whale2.tools.voice import BreezeVoiceSynthesizer, is_voice_request
from whale2.web.server import LocalWebConsole


class BrainProtocol(Protocol):
    async def process_turn(
        self,
        window: list[ChatMessage],
        *,
        addressed_to_self: bool,
        is_cold_chat: bool = False,
        before_ts_ms: int | None = None,
    ) -> AgentTurnResult: ...


def _delegate(target: str, attr: str) -> property:
    return property(
        lambda self: getattr(getattr(self, target), attr),
        lambda self, val: setattr(getattr(self, target), attr, val),
    )


class WhaleRuntime:
    """协调入站防抖、群聊决策与进程生命周期。"""

    _day_buffer = _delegate("ctx", "day_buffer")
    _muted = _delegate("ctx", "muted")
    _sent_count_today = _delegate("ctx", "sent_count_today")
    _proactive_day = _delegate("ctx", "proactive_day")
    _proactive_count_today = _delegate("ctx", "proactive_count_today")
    _last_proactive_at = _delegate("ctx", "last_proactive_at")
    _checkin_done_day = _delegate("ctx", "checkin_done_day")
    sleeper = _delegate("scheduler", "sleeper")
    checkin = _delegate("scheduler", "checkin")
    vision = _delegate("media", "vision")
    link_cache = _delegate("media", "link_cache")
    sticker_picker = _delegate("delivery", "sticker_picker")

    def __init__(
        self,
        settings: Settings,
        channel: ChannelAdapter,
        brain: BrainProtocol,
        l0_store: L0Store,
        sleeper: SleepConsolidator | None = None,
        vision: VisionCache | None = None,
        voice: BreezeVoiceSynthesizer | None = None,
        checkin: BreezeCheckinClient | None = None,
        link_cache: LinkSummaryCache | None = None,
        sticker_picker: StickerPicker | None = None,
        life: LifeController | None = None,
        workspace: MemoryWorkspace | None = None,
        instance_lock: SingleInstanceLock | None = None,
        health: HealthMonitor | None = None,
        snapshots: WorkspaceSnapshotManager | None = None,
        ctx: GroupContext | None = None,
        web_console: LocalWebConsole | None = None,
    ) -> None:
        self.ctx = ctx or GroupContext(
            settings, l0_store, workspace=workspace, life=life,
            voice=voice, health=health, snapshots=snapshots,
        )
        self.settings, self.channel, self.brain = self.ctx.settings, channel, brain
        self.l0_store, self.workspace, self.life = self.ctx.l0_store, self.ctx.workspace, self.ctx.life
        self.voice, self.rate_fuse, self.peer_guard = self.ctx.voice, self.ctx.rate_fuse, self.ctx.peer_guard
        self.log_writer, self.health, self.snapshots = self.ctx.log_writer, self.ctx.health, self.ctx.snapshots
        self.decision_ring = self.ctx.decision_ring
        self._recent, self._instance_lock = self.ctx.recent, instance_lock
        self.web_console = web_console or (
            LocalWebConsole(self.ctx) if self.settings.web_console_enabled else None
        )

        self.media = MediaEnricher(channel, vision=vision, link_cache=link_cache, sticker_picker=sticker_picker)
        self.delivery = DeliveryPipeline(self.ctx, channel, sticker_picker=sticker_picker)
        self.owner_router = OwnerCommandRouter(
            self.ctx, channel, run_manual_sleep=lambda: self.scheduler.run_manual_sleep()
        )
        self.scheduler = BackgroundScheduler(
            self.ctx, brain, self.delivery, self.owner_router, sleeper=sleeper, checkin=checkin
        )
        self._pending_addressed = False
        self._pending_msg: ChatMessage | None = None
        self._debounce_task: asyncio.Task[None] | None = None
        self._flush_task: asyncio.Task[None] | None = None
        self._dirty_during_flush = self._wait_recheck_used = self._closed = False
        self._bg_tasks: list[asyncio.Task[Any]] = []

        # 兼容既有调用方与测试的薄转发句柄
        self._roll_sent_day, self._persist_runtime_state = self.ctx.roll_sent_day, self.ctx.persist_state
        self._restore_runtime_state, self._enrich_media_summary = self.ctx.restore_state, self.media.enrich
        self._consolidate_from_l0, self._catch_up_sleep_if_needed = self.scheduler.consolidate_from_l0, self.scheduler.catch_up_sleep_if_needed
        self._run_manual_sleep, self._run_checkin_once = self.scheduler.run_manual_sleep, self.scheduler.run_checkin_once
        self._maybe_cold_chat = self.scheduler.maybe_cold_chat

    def get_status_snapshot(self, now: datetime | None = None) -> RuntimeStatusSnapshot:
        """导出当前只读运行态快照（供主人状态指令与本机网页管理台共用）。"""
        return build_status_snapshot(self.ctx, now=now)

    def _debounce_delay(self) -> float:
        return self.settings.mention_debounce_seconds if self._pending_addressed else self.settings.debounce_seconds

    async def aclose(self) -> None:
        """幂等优雅关闭：取消挂起协程、刷盘运行态、执行 SQLite WAL checkpoint 并释放实例锁。"""
        current = asyncio.current_task()
        pending = [
            t for t in (*self._bg_tasks, self._debounce_task, self._flush_task)
            if t is not None and t is not current and not t.done()
        ]
        for t in pending:
            t.cancel()
        self._dirty_during_flush = False
        self._bg_tasks.clear()
        self._debounce_task = self._flush_task = None
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        self.ctx.persist_state()
        try:
            self.l0_store.checkpoint()
        except Exception as exc:
            print(f"[whale2] WAL checkpoint 失败（已忽略）: {exc!r}", flush=True)

        if self.web_console is not None:
            self.web_console.stop()
        if not self._closed:
            self._closed = True
            try:
                await self.channel.close()
            except Exception as exc:
                print(f"[whale2] 通道关闭异常（已忽略）: {exc!r}", flush=True)
        if self._instance_lock is not None:
            self._instance_lock.release()

    async def handle_incoming(self, inc: IncomingMessage) -> None:
        if self.life is not None:
            self.life.sync_schedule()
        if inc.is_private:
            if not inc.is_self:
                await self.owner_router.handle(inc)
            return

        is_peer = (not inc.is_self) and self.peer_guard.is_peer_bot(inc.nickname, inc.user_id)
        media_summary = await self.media.enrich(inc, is_peer=is_peer)
        chat_msg, addressed = self.ctx.build_chat_message(inc, media_summary=media_summary)
        if not self.l0_store.append_many([chat_msg]):
            return
        if inc.is_self:
            self.ctx.recent.append(chat_msg)
            self.ctx.day_buffer.append(chat_msg)
            return
        if is_peer:
            nick_u = inc.nickname.strip().upper()
            if inc.user_id not in self.settings.silent_peer_bot_ids and not any(
                (nick_u == n) if n.isascii() else (n in nick_u) for n in self.settings.silent_peer_bot_names
            ):
                self.peer_guard.note_peer_message()
            return
        if not addressed and self.peer_guard.is_calling_peer_bot(inc.text, inc.mentions):
            self.peer_guard.note_peer_message()
            return

        self.ctx.recent.append(chat_msg)
        self.ctx.day_buffer.append(chat_msg)
        self.ctx.capture_feedback(inc, addressed=addressed)

        self._pending_addressed = self._pending_addressed or addressed
        if addressed or not self._pending_addressed:
            self._pending_msg = chat_msg
        self._wait_recheck_used = False
        if self._flush_task is not None and not self._flush_task.done():
            self._dirty_during_flush = True
            return
        self._schedule_debounce(self._debounce_delay())

    def _schedule_debounce(self, delay_seconds: float, *, wait_baseline_id: str | None = None) -> None:
        if self._debounce_task is not None and not self._debounce_task.done():
            self._debounce_task.cancel()

        async def _timer() -> None:
            try:
                await asyncio.sleep(delay_seconds)
            except asyncio.CancelledError:
                return
            if (
                wait_baseline_id is not None
                and not self._pending_addressed
                and self.ctx.recent
                and self.ctx.recent[-1].msg_id == wait_baseline_id
            ):
                return
            self._trigger_flush()

        self._debounce_task = asyncio.create_task(_timer())

    def _trigger_flush(self) -> None:
        if self._flush_task is not None and not self._flush_task.done():
            self._dirty_during_flush = True
            return

        async def _runner() -> None:
            try:
                await self.flush_pending()
            except asyncio.CancelledError:
                return
            except Exception as exc:
                print(f"[whale2] 决策或外发异常: {exc!r}", flush=True)
            finally:
                if self._dirty_during_flush:
                    self._dirty_during_flush = False
                    self._schedule_debounce(self._debounce_delay())

        self._flush_task = asyncio.create_task(_runner())

    async def flush_pending(self) -> AgentTurnResult | None:
        async with self.ctx.flush_lock:
            if not self.ctx.recent:
                return None
            addressed = self._pending_addressed
            window = self.ctx.pending_window(self._pending_msg)
            self._pending_msg = None
            self._pending_addressed = False
            if self.peer_guard.should_yield(addressed_to_self=addressed):
                return None
            fuse_block = self.rate_fuse.check_reason()
            if fuse_block and not addressed:
                self.ctx.record_shadow_log({
                    "ts": datetime.now(tz=CST).isoformat(),
                    "shadow_mode": self.settings.shadow_mode,
                    "action": "ignore",
                    "blocked_by": fuse_block,
                })
                return None

            if window[-1].is_self:
                return None
            trigger = focus_message(window, addressed)
            try:
                result = await self.brain.process_turn(
                    window, addressed_to_self=addressed, before_ts_ms=int(time.time() * 1000)
                )
            except Exception as exc:
                await self.owner_router.notify_owners(self.health.record_llm_failure(repr(exc)))
                raise
            if "决策解析失败" in (result.decision.reason or ""):
                await self.owner_router.notify_owners(self.health.record_llm_failure(result.decision.reason))
            elif result.blocked_by_fuse not in {"asleep", "quiet", "empty_window"}:
                self.health.record_llm_success()

            if result.decision.action == PlanAction.WAIT and not self._wait_recheck_used and not self._dirty_during_flush:
                self._wait_recheck_used = True
                self._pending_addressed = addressed
                self._schedule_debounce(self.settings.wait_recheck_seconds, wait_baseline_id=window[-1].msg_id)

            stale = bool(
                result.reply and trigger.ts_ms > 0
                and (time.time() - trigger.ts_ms / 1000) > self.settings.stale_cutoff_seconds
            )
            receipt = DeliveryReceipt(False)
            if result.reply and not stale and not self.settings.shadow_mode:
                try:
                    receipt = await self.delivery.deliver(
                        result,
                        trigger_text=trigger.text,
                        is_proactive=not addressed,
                        force_voice=addressed and is_voice_request(trigger.text),
                    )
                except Exception as exc:
                    print(f"[whale2] 外发失败: {exc!r}", flush=True)

            record_turn_decision(
                self.ctx, result, receipt,
                latest_input=trigger.rendered, addressed=addressed, stale=stale,
            )
            return result

    async def run_forever(self) -> None:
        queue: asyncio.Queue[IncomingMessage] = asyncio.Queue()

        async def _consume() -> None:
            while True:
                inc = await queue.get()
                try:
                    await self.handle_incoming(inc)
                except Exception as exc:
                    print(f"[whale2] 消息处理异常: {exc!r}", flush=True)
                finally:
                    queue.task_done()

        self._bg_tasks = [asyncio.create_task(_consume()), *self.scheduler.spawn_tasks()]
        if self.web_console is not None:
            self.web_console.start_safe()
        mode_str = "影子模式（只看不发）" if self.settings.shadow_mode else "正式发言模式"
        brain_str = "单跳极速" if self.settings.single_hop else "两跳分离"
        print(
            f"[whale2] 启动完成 | 模式={mode_str} | 大脑={brain_str} | "
            f"目标群={self.ctx.group_id} | WS={self.settings.onebot_ws_url}",
            flush=True,
        )
        try:
            async for inc in self.channel.events():
                await queue.put(inc)
        finally:
            await self.aclose()


__all__ = [
    "CST", "DAILY_COUNTERS_KEY", "RATE_FUSE_STATE_KEY", "SLEEP_CURSOR_KEY",
    "VOICE_QUOTA_STATE_KEY", "BrainProtocol", "DeliveryReceipt", "WhaleRuntime",
    "build_runtime", "is_feedback_signal", "main", "should_start_cold_chat",
]

if __name__ == "__main__":
    main()
