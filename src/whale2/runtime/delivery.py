from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime

from whale2.brain.agent import AgentTurnResult
from whale2.channel.onebot11 import ChannelAdapter
from whale2.legacy_db import ChatMessage
from whale2.runtime.context import CST, GroupContext
from whale2.runtime.guards import calc_typing_delay_seconds, split_natural_segments
from whale2.tools.stickers import StickerPicker


def _is_qq_offline_error(exc: Exception) -> bool:
    low = str(exc).lower()
    return "not logged in" in low or "retcode=1200" in low


def _is_transient_disconnect_error(exc: Exception) -> bool:
    """LLBot 每 ~20 分钟协议层例行重连约 5–6 秒，期间外发可能报 Not connected 或 QQ session changed。"""
    low = str(exc).lower()
    if "retcode=1200" not in low or "not logged in" in low:
        return False
    return "not connected" in low or "qq session changed" in low


@dataclass(frozen=True)
class DeliveryReceipt:
    """一次群消息外发的结构化回执（供 shadow_log 与 stats 精准统计）。"""

    delivered: bool
    voice_file: str | None = None
    sticker_file: str | None = None


_FUSE_BLOCK_REASONS: dict[str, str] = {
    "min_gap": "发言间隔冷却中（min_gap）",
    "hourly_limit": "已达本小时主动上限（hourly_limit）",
    "period_limit": "已达本时段主动预算上限（period_limit）",
    "daily_limit": "已达今日主动上限（daily_limit）",
}


def record_fuse_block(ctx: GroupContext, fuse_block: str, latest_input: str) -> None:
    """记录被节流保险丝拦截的决策，带完整输入与可读理由，消除管理台空白卡片。"""
    ctx.record_shadow_log(
        {
            "ts": datetime.now(tz=CST).isoformat(),
            "shadow_mode": ctx.settings.shadow_mode,
            "muted": ctx.muted,
            "delivered": False,
            "addressed": False,
            "action": "ignore",
            "blocked_by": fuse_block,
            "reason": _FUSE_BLOCK_REASONS.get(fuse_block, f"触发节流保护（{fuse_block}）"),
            "latest_input": latest_input,
        }
    )


def record_turn_decision(
    ctx: GroupContext,
    result: AgentTurnResult,
    receipt: DeliveryReceipt,
    *,
    latest_input: str,
    addressed: bool,
    stale: bool = False,
    cold_chat: bool = False,
) -> dict[str, object]:
    """统一记录一轮决策到 shadow_log 并输出可读控制台日志（正常接话与冷场共用）。"""
    entry: dict[str, object] = {
        "ts": datetime.now(tz=CST).isoformat(),
        "shadow_mode": ctx.settings.shadow_mode,
        "muted": ctx.muted,
        "delivered": receipt.delivered,
        "addressed": addressed,
        "action": result.decision.action.value,
        "reason": result.decision.reason,
        "reply": None if stale else result.reply,
        "planner_ms": result.planner_ms,
        "replyer_ms": result.replyer_ms,
        "latest_input": latest_input,
    }
    if result.decision.action.value == "reply":
        entry["vibe"] = result.decision.vibe.value
    if cold_chat:
        entry["cold_chat"] = True
    else:
        entry["blocked_by"] = result.blocked_by_fuse
        entry["stale_dropped"] = stale
    if receipt.voice_file is not None:
        entry["voice"] = receipt.voice_file
    if receipt.sticker_file is not None:
        entry["sticker"] = receipt.sticker_file
    if result.reply_to_msg_id is not None:
        entry["reply_to"] = result.reply_to_msg_id
    if result.used_life_hint:
        entry["used_life_hint"] = True
    if result.lookup is not None:
        entry["lookup"] = {
            "query": result.lookup.query,
            "source": result.lookup.source,
            "found": result.lookup.found,
        }
        if not cold_chat:
            print(
                f"[lookup] 查词={result.lookup.query!r} 来源={result.lookup.source} "
                f"命中={'是' if result.lookup.found else '否'}",
                flush=True,
            )
    ctx.record_shadow_log(entry)

    mode_tag = "SHADOW" if ctx.settings.shadow_mode else ("MUTED" if ctx.muted else "LIVE")
    grp_tag = f"[群 {ctx.display_label}]" if ctx.group_id else ""
    if cold_chat:
        if result.reply:
            print(f"{grp_tag}[{mode_tag}][COLD][REPLY] -> {result.reply}", flush=True)
        else:
            print(
                f"{grp_tag}[{mode_tag}][COLD][{result.decision.action.value.upper()}] "
                f"{result.decision.reason}",
                flush=True,
            )
    elif result.reply and not stale:
        send_failed = not ctx.settings.shadow_mode and not ctx.muted and not receipt.delivered
        action_tag = "SEND_FAIL" if send_failed else "REPLY"
        vibe_tag = (
            f"[{result.decision.vibe.value.upper()}]"
            if result.decision.vibe.value != "casual"
            else ""
        )
        print(
            f"{grp_tag}[{mode_tag}][{action_tag}]{vibe_tag} ({result.planner_ms + result.replyer_ms}ms) "
            f"<- {latest_input}\n         -> {result.reply}",
            flush=True,
        )
    else:
        print(
            f"{grp_tag}[{mode_tag}][{result.decision.action.value.upper()}] "
            f"{result.decision.reason} | <- {latest_input[:60]}",
            flush=True,
        )
    return entry


class DeliveryPipeline:
    """
    统一群消息外发流水线：
    负责静音检查、拟人读打延迟（与语音合成并行）、语音失败自动降级文字、
    自然分段发送（带精准引用 reply_to）、表情包补发，以及外发后的配额落盘与 L0 归档。
    """

    def __init__(
        self,
        ctx: GroupContext,
        channel: ChannelAdapter,
        *,
        sticker_picker: StickerPicker | None = None,
        transient_retry_delays: tuple[float, ...] = (3.5, 4.5),
    ) -> None:
        self.ctx = ctx
        self.channel = channel
        self.sticker_picker = sticker_picker
        self.transient_retry_delays = tuple(max(0.0, float(d)) for d in transient_retry_delays)

    def _remember_sent(self, msg_id: str | None, text: str, reply_to: str | None) -> None:
        now_ms = int(time.time() * 1000)
        sent = ChatMessage(
            msg_id=msg_id or f"self_{time.time_ns()}", ts_ms=now_ms,
            user_id=self.ctx.self_id, nickname=self.ctx.self_name, text=text,
            is_self=True, reply_to=reply_to,
        )
        if self.ctx.l0_store.append_many([sent]):
            self.ctx.recent.append(sent)
            self.ctx.day_buffer.append(sent)

    def _count_delivery(self, is_proactive: bool) -> None:
        self.ctx.health.record_onebot_connected()
        self.ctx.health.record_qq_online_status(online=True)
        self.ctx.rate_fuse.record_sent(is_proactive=is_proactive)
        self.ctx.roll_sent_day()
        self.ctx.sent_count_today += 1
        self.ctx.persist_state()

    def _can_send(self) -> bool:
        return not self.ctx.settings.shadow_mode and not self.ctx.muted

    async def deliver(
        self,
        result: AgentTurnResult,
        *,
        trigger_text: str,
        is_proactive: bool = True,
        force_voice: bool = False,
    ) -> DeliveryReceipt:
        reply = result.reply
        if not reply or self.ctx.settings.shadow_mode:
            return DeliveryReceipt(False)
        if self.ctx.muted:
            print("[mute] 临时静音中，跳过外发（群聊消息仍入 L0）", flush=True)
            return DeliveryReceipt(False)

        delay = calc_typing_delay_seconds(
            trigger_text,
            reply,
            elapsed_ms=result.planner_ms + result.replyer_ms,
        )
        voice_path = None
        voice = self.ctx.voice
        if voice is not None and voice.should_synthesize(reply, force=force_voice):
            # 语音合成与拟人等待并行，不额外叠加无谓等待
            voice_path, _ = await asyncio.gather(voice.synthesize(reply), asyncio.sleep(delay))
        else:
            await asyncio.sleep(delay)

        if not self._can_send():
            return DeliveryReceipt(False)
        sent_sticker: str | None = None
        if voice_path is not None:
            try:
                msg_id = await self.channel.send_group_voice(self.ctx.group_id, voice_path)
            except Exception as exc:
                if _is_qq_offline_error(exc):
                    self.ctx.health.record_qq_online_status(online=False, detail=str(exc))
                print(f"[media] 语音条发送失败，已自动降级为文字: {exc!r}", flush=True)
            else:
                self._count_delivery(is_proactive)
                self._remember_sent(msg_id, reply, None)
                return DeliveryReceipt(True, voice_file=voice_path.name)

        segments = split_natural_segments(reply)
        for idx, seg in enumerate(segments):
            if idx > 0:
                await asyncio.sleep(1.1)
            if not self._can_send():
                return DeliveryReceipt(idx > 0)
            quote = result.reply_to_msg_id if idx == 0 else None
            msg_id: str | None = None
            attempts = (0.0, *self.transient_retry_delays) if idx == 0 else (0.0,)
            for retry_idx, wait_sec in enumerate(attempts):
                if retry_idx > 0:
                    print(
                        f"[delivery] 协议端瞬态断连/重连中，等待 {wait_sec:.1f}s 后重试第 {retry_idx} 次…",
                        flush=True,
                    )
                    await asyncio.sleep(wait_sec)
                    if not self._can_send():
                        return DeliveryReceipt(False)
                try:
                    msg_id = await self.channel.send_group_message(self.ctx.group_id, seg, reply_to=quote)
                    break
                except Exception as exc:
                    is_last = retry_idx + 1 >= len(attempts)
                    if idx == 0 and _is_transient_disconnect_error(exc) and not is_last:
                        continue
                    if _is_qq_offline_error(exc):
                        self.ctx.health.record_qq_online_status(online=False, detail=str(exc))
                    if idx == 0:
                        raise
                    print(f"[media] 后续分段发送失败: {exc!r}", flush=True)
                    return DeliveryReceipt(True)
            if idx == 0:
                self._count_delivery(is_proactive)
            self._remember_sent(msg_id, seg, quote)

        if self._can_send() and self.sticker_picker is not None:
            sticker = self.sticker_picker.pick(
                reply,
                vibe=result.decision.vibe,
                trigger_text=trigger_text,
            )
            if sticker is not None:
                try:
                    msg_id = await self.channel.send_group_image(self.ctx.group_id, sticker)
                    sent_sticker = sticker.name
                    self._remember_sent(msg_id, "[表情包]", None)
                    print(f"[media] 反手斗图：{sticker.name}", flush=True)
                except Exception as exc:
                    if _is_qq_offline_error(exc):
                        self.ctx.health.record_qq_online_status(online=False, detail=str(exc))
                    print(f"[media] 表情包发送失败 ({sticker.name}): {exc!r}", flush=True)
        return DeliveryReceipt(bool(segments), sticker_file=sent_sticker)
