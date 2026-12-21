from __future__ import annotations

import asyncio
import time
from datetime import datetime, time as clock_time, timedelta
from pathlib import Path
from typing import Any

from whale2.brain.sleep import SleepConsolidator, SleepReport
from whale2.legacy_db import ChatMessage
from whale2.runtime.context import CST, SLEEP_CURSOR_KEY, GroupContext, to_cst
from whale2.runtime.delivery import DeliveryPipeline, DeliveryReceipt, record_turn_decision
from whale2.runtime.owner_commands import OwnerCommandRouter
from whale2.runtime.storage import cleanup_old_tts_files
from whale2.tools.checkin import BreezeCheckinClient, BreezeCheckinResult

# 冷场冒泡节律：每 5 分钟看一眼（避免错过 20–30 分钟静默窗口），清醒社交时段 08:30–23:00，两次主动起头至少隔 90 分钟
PROACTIVE_CHECK_SECONDS = 300.0
PROACTIVE_MIN_GAP_MINUTES = 90.0
PROACTIVE_ACTIVE_START = clock_time(8, 30)
PROACTIVE_ACTIVE_END = clock_time(23, 0)

# BreezeBlue 每日签到：启动 10 秒后先试一次，之后每小时检查；当日已签则内存跳过
CHECKIN_INITIAL_DELAY_SECONDS = 10.0
CHECKIN_INTERVAL_SECONDS = 3600.0

# OneBot / QQ 在线探活：启动 15 秒后首次探活，之后每 3 分钟查一次 get_status，消除「假绿灯」
HEALTH_PROBE_INITIAL_DELAY_SECONDS = 15.0
HEALTH_PROBE_INTERVAL_SECONDS = 180.0

# 睡眠期记忆固结：L0 持久游标键与单次整理上限（覆盖日均 1100-2000 条全量群聊，启动补消化最多回看 48 小时）
SLEEP_BATCH_LIMIT = 2000
SLEEP_CURSOR_MSG_KEY = "last_sleep_msg_id"
SLEEP_CATCHUP_DELAY_SECONDS = 30.0
SLEEP_CATCHUP_GAP_SECONDS = 20 * 3600.0
SLEEP_CATCHUP_MAX_AGE_SECONDS = 48 * 3600.0

# 群背景 GROUP.md 低频自动刷新（默认每 14 天，且需具备足够近期群聊证据，兼顾前缀缓存稳定与资料新鲜度）
GROUP_REFRESH_CURSOR_KEY = "last_group_refresh_ms"
GROUP_REFRESH_MIN_MESSAGES = 80
GROUP_REFRESH_MIN_DAILY_DAYS = 2


def should_start_cold_chat(
    now: datetime,
    *,
    last_message_at: datetime | None,
    last_proactive_at: datetime | None,
    proactive_count_today: int,
    silence_minutes: int = 20,
    max_per_day: int = 2,
) -> bool:
    """
    冷场低频主动起头硬门控（纯函数，单测与实时共用）：
    1. 仅限北京时间 08:30–23:00，深夜绝不打扰；
    2. 每日主动次数不超过上限（默认 2 次）；
    3. 距最近一条群消息安静满 silence_minutes 分钟（默认 20 分钟）；
    4. 距上次主动起头至少间隔 90 分钟，避免自说自话刷屏。
    """
    cur = to_cst(now)
    if not (PROACTIVE_ACTIVE_START <= cur.time() < PROACTIVE_ACTIVE_END):
        return False
    if proactive_count_today >= max_per_day:
        return False
    if last_message_at is not None:
        quiet_minutes = (cur - to_cst(last_message_at)).total_seconds() / 60.0
        if quiet_minutes < silence_minutes:
            return False
    if last_proactive_at is not None:
        gap_minutes = (cur - to_cst(last_proactive_at)).total_seconds() / 60.0
        if gap_minutes < PROACTIVE_MIN_GAP_MINUTES:
            return False
    return True


class BackgroundScheduler:
    """
    后台周期任务调度器：
    统一管理睡眠期记忆固结（含启动补消化、整理前快照与失败重试）、
    每日存储清理、BreezeBlue 自动签到与冷场低频冒泡。
    """

    def __init__(
        self,
        ctx: GroupContext,
        brain: Any,
        delivery: DeliveryPipeline,
        owner_router: OwnerCommandRouter,
        *,
        sleeper: SleepConsolidator | None = None,
        checkin: BreezeCheckinClient | None = None,
    ) -> None:
        self.ctx = ctx
        self.brain = brain
        self.delivery = delivery
        self.owner_router = owner_router
        self.sleeper = sleeper
        self.checkin = checkin
        self.peer_health_monitors: list[Any] = []
        self._offline_cold_logged: bool = False

    def run_storage_cleanup(self) -> None:
        """每日维护：清理过期决策日志归档与过期 TTS 音频缓存。"""
        try:
            removed_logs = self.ctx.log_writer.cleanup_old_archives()
            voice = self.ctx.voice
            tts_dir = (
                voice.output_dir
                if voice is not None and hasattr(voice, "output_dir")
                else Path("data/tts")
            )
            removed_tts = cleanup_old_tts_files(
                tts_dir,
                keep_days=self.ctx.settings.tts_keep_days,
            )
            if removed_logs or removed_tts:
                print(
                    f"[storage] 每日清理完成：过期日志 {removed_logs} 份，过期音频 {removed_tts} 个",
                    flush=True,
                )
        except Exception as exc:
            print(f"[storage] 每日清理异常（已忽略）: {exc!r}", flush=True)

    @staticmethod
    def _sleep_day_label(batch: list[ChatMessage]) -> str:
        return datetime.fromtimestamp(batch[-1].ts_ms / 1000.0, tz=CST).strftime("%Y-%m-%d")

    def _unprocessed(self, cursor: int, limit: int) -> list[ChatMessage]:
        return self.ctx.l0_store.messages_since(
            cursor, limit=limit, after_msg_id=self.ctx.l0_store.get_kv(SLEEP_CURSOR_MSG_KEY),
        )

    async def consolidate_from_l0(
        self,
        *,
        trigger: str,
        min_cursor_ms: int | None = None,
    ) -> tuple[int, SleepReport | None, str]:
        """从 L0 游标后取最多 SLEEP_BATCH_LIMIT 条原话整理一次；整理前自动快照，仅成功才推进游标。"""
        if self.sleeper is None:
            return 0, None, "睡眠整理器未启用。"
        cursor = self.ctx.sleep_cursor_ms()
        effective_cursor = max(cursor, min_cursor_ms) if min_cursor_ms is not None else cursor
        batch = self._unprocessed(effective_cursor, SLEEP_BATCH_LIMIT)
        has_feedback = bool(self.ctx.workspace and self.ctx.workspace.read_pending_feedback())
        if not batch and not has_feedback:
            return 0, None, "没有新的未整理群聊，无需整理。"
        day_label = (
            self._sleep_day_label(batch)
            if batch
            else datetime.now(tz=CST).strftime("%Y-%m-%d")
        )
        print(f"[sleep] {trigger}：开始整理 {len(batch)} 条群聊…", flush=True)
        if self.ctx.snapshots is not None:
            try:
                snap = self.ctx.snapshots.create_snapshot(reason=trigger)
                print(f"[snapshot] 整理前已备份记忆台快照：{snap.snapshot_id}", flush=True)
            except Exception as exc:
                print(f"[snapshot] 整理前快照备份失败（不阻断整理）: {exc!r}", flush=True)
        try:
            report = await self.sleeper.consolidate(
                batch, day_label=day_label, batch_size=35
            )
        except Exception as exc:
            print(f"[sleep] {trigger}失败（游标未推进，下轮重试）: {exc!r}", flush=True)
            return len(batch), None, f"睡眠整理失败：{exc!r}"
        failed_batches = int(getattr(report, "failed_batches", 0) or 0)
        processed = batch[:getattr(report, "processed_count", 0)] if failed_batches else batch
        if processed:
            self.ctx.l0_store.set_kv_many({
                SLEEP_CURSOR_KEY: str(processed[-1].ts_ms),
                SLEEP_CURSOR_MSG_KEY: processed[-1].msg_id,
            })
            consumed_ids = {m.msg_id for m in processed}
            self.ctx.day_buffer = [
                m for m in self.ctx.day_buffer if m.msg_id not in consumed_ids
            ]
        if failed_batches:
            return len(batch), None, f"睡眠整理失败，已完成 {len(processed)} 条，稍后从失败批次重试。"
        return len(batch), report, "ok"

    async def maybe_refresh_group_vibe(
        self,
        now: datetime | None = None,
        *,
        force: bool = False,
    ) -> bool:
        """
        低频周期刷新 GROUP.md（默认每 14 天一次）：
        1. 首次尚未记录游标时，以现有 GROUP.md 修改时间为基准（刚手工编辑完不会当晚立刻覆写）；
        2. 需满足近期有足够新群聊证据（至少 2 天大事记或 80 条真人消息），避免素材不足乱改；
        3. 写入前确保有记忆快照，失败绝不覆盖旧版。
        """
        if self.sleeper is None or self.ctx.workspace is None:
            return False
        refresh_days = int(getattr(self.ctx.settings, "group_refresh_days", 14) or 0)
        if not force and refresh_days <= 0:
            return False

        cur = to_cst(now) if now is not None else datetime.now(tz=CST)
        cur_ms = int(cur.timestamp() * 1000)
        interval_ms = refresh_days * 86400 * 1000

        raw_last = self.ctx.l0_store.get_kv(GROUP_REFRESH_CURSOR_KEY)
        last_ms: int | None = None
        if raw_last and raw_last.isdigit():
            last_ms = int(raw_last)
        else:
            group_file = self.ctx.workspace.root / "GROUP.md"
            if group_file.is_file():
                try:
                    last_ms = int(group_file.stat().st_mtime * 1000)
                except OSError:
                    last_ms = None

        if not force and last_ms is not None and (cur_ms - last_ms) < interval_ms:
            return False

        lookback_days = max(7, min(30, refresh_days if refresh_days > 0 else 14))
        since_ms = cur_ms - lookback_days * 86400 * 1000
        recent_daily = self.ctx.workspace.render_recent_daily(
            days=lookback_days,
            max_items_per_day=8,
        )
        daily_day_count = len(self.ctx.workspace._recent_daily_files(max_days=lookback_days))
        recent_msgs = self.ctx.l0_store.messages_since(since_ms, limit=1000)
        human_msgs = [
            m for m in recent_msgs if not m.is_self and not self.sleeper._is_peer_bot(m)
        ]
        if not force and daily_day_count < GROUP_REFRESH_MIN_DAILY_DAYS and len(human_msgs) < GROUP_REFRESH_MIN_MESSAGES:
            return False

        active_speakers = len({m.user_id for m in human_msgs if m.user_id})
        hour_buckets: dict[int, int] = {}
        for m in human_msgs:
            h = datetime.fromtimestamp(m.ts_ms / 1000.0, tz=CST).hour
            hour_buckets[h] = hour_buckets.get(h, 0) + 1
        top_hours = sorted(hour_buckets, key=lambda h: hour_buckets[h], reverse=True)[:4]
        top_hours_text = "、".join(f"{h:02d}点" for h in sorted(top_hours)) if top_hours else "暂无"
        activity_summary = (
            f"近 {lookback_days} 天统计到样本消息 {len(human_msgs)} 条，活跃群友约 {active_speakers} 人，"
            f"最活跃时段集中在 {top_hours_text}。"
        )

        from whale2.runtime.group_profile import load_group_profile, normalize_bots_list

        profile = load_group_profile(self.ctx.workspace.root)
        bot_descriptions: list[str] = []
        raw_bots = profile.get("bots")
        structured_bots = normalize_bots_list(raw_bots) if isinstance(raw_bots, list) else []
        if structured_bots:
            for bot in structured_bots:
                label = bot.get("name") or f"QQ {bot.get('user_id', '')}"
                if bot.get("kind") == "chat":
                    bot_descriptions.append(f"{label}（聊天类机器人，注意避让、勿当真人搭话）")
                else:
                    bot_descriptions.append(f"{label}（播报/工具类机器人，忽略即可）")
        else:
            for name in sorted(self.ctx.settings.peer_bot_names):
                bot_descriptions.append(f"{name}（聊天类机器人，注意避让、勿当真人搭话）")
            for name in sorted(self.ctx.settings.silent_peer_bot_names):
                bot_descriptions.append(f"{name}（播报/工具类机器人，忽略即可）")

        alias = str(profile.get("alias") or "").strip()
        gid = self.ctx.settings.group_id.strip()
        group_label = f"{alias}（{gid}）" if (alias and gid) else (alias or gid)

        if self.ctx.snapshots is not None:
            try:
                self.ctx.snapshots.create_snapshot(reason="group_profile_refresh")
            except Exception as exc:
                print(f"[snapshot] 刷新 GROUP.md 前快照失败（不阻断）: {exc!r}", flush=True)

        updated = await self.sleeper.refresh_group_profile(
            recent_daily=recent_daily,
            activity_summary=activity_summary,
            group_label=group_label,
            bot_descriptions=bot_descriptions,
        )
        if not updated:
            return False
        self.ctx.l0_store.set_kv(GROUP_REFRESH_CURSOR_KEY, str(cur_ms))
        print(
            f"[sleep] 已周期刷新 GROUP.md（周期 {refresh_days} 天，样本 {len(human_msgs)} 条 / 大事记 {daily_day_count} 天）",
            flush=True,
        )
        return True

    async def _notify_pending_habits_if_any(
        self,
        *,
        trigger: str,
        count: int,
        report: SleepReport,
    ) -> None:
        """睡眠整理产出新待审习惯时，按需向主人私聊发送晨报摘要提示审批。"""
        new_pending = list(getattr(report, "pending_habits", None) or [])
        if not new_pending:
            return
        total_pending = (
            len(self.ctx.workspace.load_pending_habits())
            if self.ctx.workspace is not None
            else len(new_pending)
        )
        summary = (
            f"🌙 鲸鲸睡眠整理晨报（{trigger}）：整理 {count} 条群聊，"
            f"新黑话 {len(report.added_jargon)} 条，更新群友卡 {len(report.updated_people)} 位，"
            f"新增待审习惯 {len(new_pending)} 条（当前共 {total_pending} 条待审）。\n"
            "私聊回「7 / 待审」查看并「采纳 / 驳回」。"
        )
        await self.owner_router.notify_owners(summary)

    async def catch_up_sleep_if_needed(self, now: datetime | None = None) -> bool:
        """启动 30 秒后：距上次整理超过 20 小时且有未整理消息，则补消化一批。"""
        if self.sleeper is None:
            return False
        cur = to_cst(now) if now is not None else datetime.now(tz=CST)
        cursor = self.ctx.sleep_cursor_ms()
        cur_ms = int(cur.timestamp() * 1000)
        if cur_ms - cursor < SLEEP_CATCHUP_GAP_SECONDS * 1000:
            return False
        min_cursor_ms = cur_ms - int(SLEEP_CATCHUP_MAX_AGE_SECONDS * 1000)
        effective_cursor = max(cursor, min_cursor_ms)
        if not self._unprocessed(effective_cursor, 1):
            return False
        async with self.ctx.sleep_lock:
            count, report, status = await self.consolidate_from_l0(
                trigger="启动补消化",
                min_cursor_ms=min_cursor_ms,
            )
        if report is None:
            if count:
                print(f"[sleep] 启动补消化失败：{status}", flush=True)
            return False
        new_pending = list(getattr(report, "pending_habits", None) or [])
        pending_log = f"，新增待审习惯 {len(new_pending)} 条" if new_pending else ""
        print(
            f"[sleep] 启动补消化完成：{count} 条群聊，新黑话 {len(report.added_jargon)} 条，"
            f"更新群友卡 {len(report.updated_people)} 位{pending_log}",
            flush=True,
        )
        await self._notify_pending_habits_if_any(trigger="启动补消化", count=count, report=report)
        return True

    async def run_manual_sleep(self) -> str:
        if self.sleeper is None:
            return "睡眠整理器未启用。"
        if self.ctx.sleep_lock.locked():
            return "睡眠整理正在进行中，请稍候再试。"
        async with self.ctx.sleep_lock:
            count, report, status = await self.consolidate_from_l0(trigger="手动整理")
        if report is None:
            return status
        pending_habits = list(getattr(report, "pending_habits", None) or [])
        updated_habits = list(getattr(report, "updated_habits", None) or [])
        habits_part = ""
        if pending_habits:
            habits_part = f"，新增待审习惯 {len(pending_habits)} 条（回「7 / 待审」查看审批）"
        elif updated_habits:
            habits_part = f"，更新相处习惯 {len(updated_habits)} 条"
        return (
            f"离线整理完成：{count} 条群聊，"
            f"新学黑话 {len(report.added_jargon)} 条，"
            f"更新群友卡 {len(report.updated_people)} 位{habits_part}。"
        )

    async def sleep_loop(self) -> None:
        """启动补消化 + 每日凌晨自动执行睡眠期离线固结（游标持久化在 L0）。"""
        if self.sleeper is None:
            return
        try:
            await asyncio.sleep(SLEEP_CATCHUP_DELAY_SECONDS)
            await self.catch_up_sleep_if_needed()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            print(f"[sleep] 启动补消化异常（已跳过）: {exc!r}", flush=True)
        while True:
            now = datetime.now(tz=CST)
            target = now.replace(
                hour=self.ctx.settings.sleep_hour,
                minute=self.ctx.settings.sleep_minute,
                second=0,
                microsecond=0,
            )
            if target <= now:
                target += timedelta(days=1)
            wait_sec = (target - now).total_seconds()
            try:
                await asyncio.sleep(wait_sec)
            except asyncio.CancelledError:
                return
            async with self.ctx.sleep_lock:
                count, report, status = await self.consolidate_from_l0(trigger="定时整理")
            retry_left = 2
            while report is None and count > 0 and retry_left > 0:
                print(
                    f"[sleep] 定时整理失败：{status}，15 分钟后重试（剩余 {retry_left} 次）",
                    flush=True,
                )
                try:
                    await asyncio.sleep(900.0)
                except asyncio.CancelledError:
                    return
                retry_left -= 1
                async with self.ctx.sleep_lock:
                    count, report, status = await self.consolidate_from_l0(trigger="定时重试")
            self.run_storage_cleanup()
            if report is None:
                if count:
                    print(f"[sleep] 定时整理最终失败：{status}", flush=True)
                    alert = self.ctx.health.record_sleep_result(ok=False, detail=status)
                    await self.owner_router.notify_owners(alert)
                continue
            new_pending = list(getattr(report, "pending_habits", None) or [])
            health_detail = f"ok（新增待审习惯 {len(new_pending)} 条）" if new_pending else "ok"
            self.ctx.health.record_sleep_result(ok=True, detail=health_detail)
            pending_log = f"，新增待审习惯 {len(new_pending)} 条" if new_pending else ""
            print(
                f"[sleep] 完成：{count} 条群聊，新黑话 {len(report.added_jargon)} 条，"
                f"更新群友卡 {len(report.updated_people)} 位{pending_log}",
                flush=True,
            )
            try:
                async with self.ctx.sleep_lock:
                    await self.maybe_refresh_group_vibe()
            except Exception as exc:
                print(f"[sleep] 周期刷新 GROUP.md 异常（已跳过）: {exc!r}", flush=True)
            await self._notify_pending_habits_if_any(trigger="定时整理", count=count, report=report)

    async def run_checkin_once(self, now: datetime | None = None) -> BreezeCheckinResult | None:
        """执行一次签到；当日已确认签到成功后直接内存跳过，不再打接口。"""
        if self.checkin is None:
            return None
        cur = to_cst(now) if now is not None else datetime.now(tz=CST)
        if self.ctx.checkin_done_day == cur.date():
            return None
        result = await self.checkin.run_once()
        if result.checked and result.claimed and result.error_kind is None:
            self.ctx.checkin_done_day = cur.date()
            self.ctx.persist_state(cur)
        alert = self.ctx.health.record_checkin_result(
            error_kind=result.error_kind,
            detail=result.message,
        )
        await self.owner_router.notify_owners(alert)
        print(f"[checkin] {result.message}", flush=True)
        return result

    async def checkin_loop(self) -> None:
        """极轻后台签到协程：启动 10 秒后先试一次，之后每 60 分钟检查一次。"""
        if self.checkin is None:
            return
        try:
            await asyncio.sleep(CHECKIN_INITIAL_DELAY_SECONDS)
        except asyncio.CancelledError:
            return
        while True:
            try:
                await self.run_checkin_once()
            except asyncio.CancelledError:
                return
            except Exception as exc:
                print(f"[checkin] 签到任务异常（已跳过本轮）: {exc!r}", flush=True)
            try:
                await asyncio.sleep(CHECKIN_INTERVAL_SECONDS)
            except asyncio.CancelledError:
                return

    async def maybe_cold_chat(self, now: datetime | None = None) -> bool:
        """检查一次冷场门控；真正发起了一次主动起头才返回 True。"""
        if not self.ctx.settings.proactive_enabled or self.ctx.muted:
            return False
        if self.ctx.health.qq_online is False:
            if not self._offline_cold_logged:
                self._offline_cold_logged = True
                print("[proactive] QQ 登录态已离线，暂缓冷场破冰（恢复上线后自动继续）", flush=True)
            return False
        self._offline_cold_logged = False
        async with self.ctx.flush_lock:
            if self.ctx.muted:
                return False
            now = to_cst(now) if now is not None else datetime.now(tz=CST)
            if self.ctx.life is not None:
                self.ctx.life.sync_schedule(now)
                if self.ctx.life.state.asleep:
                    return False
                self.ctx.life.refresh_daily_events(now)
            self.ctx.roll_proactive_day(now)

            if self.ctx.rate_fuse.check_reason() is not None:
                return False

            window = list(self.ctx.recent)
            if not window:
                return False
            last_message_at = datetime.fromtimestamp(window[-1].ts_ms / 1000.0, tz=CST)

            if not should_start_cold_chat(
                now,
                last_message_at=last_message_at,
                last_proactive_at=self.ctx.last_proactive_at,
                proactive_count_today=self.ctx.proactive_count_today,
                silence_minutes=self.ctx.settings.proactive_silence_minutes,
                max_per_day=self.ctx.settings.proactive_max_per_day,
            ):
                return False

            self.ctx.last_proactive_at = now
            result = await self.brain.process_turn(
                window,
                addressed_to_self=False,
                is_cold_chat=True,
                before_ts_ms=int(time.time() * 1000),
            )
            receipt = DeliveryReceipt(False)
            if result.reply and not self.ctx.settings.shadow_mode:
                try:
                    receipt = await self.delivery.deliver(result, trigger_text=window[-1].text)
                except Exception as exc:
                    print(f"[proactive] 冷场外发失败: {exc!r}", flush=True)
            if result.reply and (self.ctx.settings.shadow_mode or receipt.delivered):
                self.ctx.proactive_count_today += 1
                print(
                    f"[proactive] 群已安静，低频起头（今日第 {self.ctx.proactive_count_today} 次）",
                    flush=True,
                )
            self.ctx.persist_state(now)
            record_turn_decision(
                self.ctx,
                result,
                receipt,
                latest_input=window[-1].rendered,
                addressed=False,
                cold_chat=True,
            )
            return bool(result.reply)

    async def proactive_cold_loop(self) -> None:
        """每 10 分钟看一眼是否够格冷场冒泡；深夜、刚聊过、超次数一律静默。"""
        if not self.ctx.settings.proactive_enabled:
            return
        while True:
            try:
                await asyncio.sleep(PROACTIVE_CHECK_SECONDS)
            except asyncio.CancelledError:
                return
            try:
                await self.maybe_cold_chat()
            except asyncio.CancelledError:
                return
            except Exception as exc:
                print(f"[proactive] 冷场起头异常（已跳过本轮）: {exc!r}", flush=True)

    async def probe_onebot_health_once(self) -> bool | None:
        """探测一次 OneBot WebSocket 连接与 QQ 登录态，更新 HealthMonitor。"""
        channel = self.delivery.channel
        connected = getattr(channel, "is_connected", None)
        if connected is False:
            self.ctx.health.record_onebot_disconnected("OneBot 11 WebSocket 未连接")
            return False
        probe = getattr(channel, "get_online_status", None)
        if not callable(probe):
            return None
        online, detail = await probe()
        if online is True:
            if self.ctx.health.qq_online is False:
                print("[health] QQ 登录态已恢复在线（online=true）", flush=True)
            self.ctx.health.record_onebot_connected()
            self.ctx.health.record_qq_online_status(online=True)
            for peer_h in self.peer_health_monitors:
                peer_h.record_onebot_connected()
                peer_h.record_qq_online_status(online=True)
            return True
        if online is False:
            was_offline = self.ctx.health.qq_online is False
            self.ctx.health.record_onebot_connected()
            alert = self.ctx.health.record_qq_online_status(online=False, detail=detail)
            for peer_h in self.peer_health_monitors:
                peer_h.record_onebot_connected()
                peer_h.record_qq_online_status(online=False, detail=detail)
            if not was_offline:
                print(
                    f"[health] ⚠️ LLBot 端口在线但 QQ 已掉线（{detail or 'online=false'}），请检查 LLBot 登录态！",
                    flush=True,
                )
            if alert:
                print(f"[alert] {alert}", flush=True)
            return False
        self.ctx.health.record_onebot_disconnected(detail or "OneBot get_status 无响应")
        for peer_h in self.peer_health_monitors:
            peer_h.record_onebot_disconnected(detail or "OneBot get_status 无响应")
        return None

    async def health_probe_loop(self) -> None:
        """定期探测 OneBot get_status.online，及时暴露端口通但 QQ 掉线的假绿灯。"""
        if not callable(getattr(self.delivery.channel, "get_online_status", None)):
            return
        try:
            await asyncio.sleep(HEALTH_PROBE_INITIAL_DELAY_SECONDS)
        except asyncio.CancelledError:
            return
        while True:
            try:
                await self.probe_onebot_health_once()
            except asyncio.CancelledError:
                return
            except Exception as exc:
                print(f"[health] OneBot 在线探活异常（已跳过本轮）: {exc!r}", flush=True)
            try:
                await asyncio.sleep(HEALTH_PROBE_INTERVAL_SECONDS)
            except asyncio.CancelledError:
                return

    def spawn_tasks(self, *, enable_health_probe: bool = True) -> list[asyncio.Task[Any]]:
        """统一拉起所有后台周期协程，保持 runner.py 精简。"""
        tasks: list[asyncio.Task[Any]] = [
            asyncio.create_task(self.sleep_loop()),
            asyncio.create_task(self.proactive_cold_loop()),
            asyncio.create_task(self.checkin_loop()),
        ]
        if enable_health_probe:
            tasks.append(asyncio.create_task(self.health_probe_loop()))
        return tasks
