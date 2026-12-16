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


@dataclass(frozen=True)
class DeliveryReceipt:
    """一次群消息外发的结构化回执（供 shadow_log 与 stats 精准统计）。"""

    delivered: bool
    voice_file: str | None = None
    sticker_file: str | None = None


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
    if cold_chat:
        if result.reply:
            print(f"[{mode_tag}][COLD][REPLY] -> {result.reply}", flush=True)
        else:
            print(
                f"[{mode_tag}][COLD][{result.decision.action.value.upper()}] "
                f"{result.decision.reason}",
                flush=True,
            )
    elif result.reply and not stale:
        print(
            f"[{mode_tag}][REPLY] ({result.planner_ms + result.replyer_ms}ms) "
            f"<- {latest_input}\n         -> {result.reply}",
            flush=True,
        )
    else:
        print(
            f"[{mode_tag}][{result.decision.action.value.upper()}] "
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
    ) -> None:
        self.ctx = ctx
        self.channel = channel
        self.sticker_picker = sticker_picker

    async def deliver(
        self,
        result: AgentTurnResult,
        *,
        trigger_text: str,
        is_proactive: bool = True,
        force_voice: bool = False,
    ) -> DeliveryReceipt:
        reply = result.reply
        if not reply:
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
            synth_task = asyncio.create_task(voice.synthesize(reply))
            await asyncio.sleep(delay)
            voice_path = await synth_task
        else:
            await asyncio.sleep(delay)

        sent_voice: str | None = None
        sent_sticker: str | None = None
        if voice_path is not None:
            try:
                await self.channel.send_group_voice(self.ctx.group_id, voice_path)
                sent_voice = voice_path.name
                print(f"[media] 已发送语音条：{sent_voice}", flush=True)
            except Exception as exc:
                if _is_qq_offline_error(exc):
                    self.ctx.health.record_qq_online_status(online=False, detail=str(exc))
                print(f"[media] 语音条发送失败，已自动降级为文字: {exc!r}", flush=True)
                voice_path = None

        if voice_path is None:
            segments = split_natural_segments(reply)
            for idx, seg in enumerate(segments):
                if idx > 0:
                    await asyncio.sleep(1.1)
                try:
                    await self.channel.send_group_message(
                        self.ctx.group_id,
                        seg,
                        reply_to=result.reply_to_msg_id if idx == 0 else None,
                    )
                except Exception as exc:
                    if _is_qq_offline_error(exc):
                        self.ctx.health.record_qq_online_status(online=False, detail=str(exc))
                    raise
            # 表情包只在命中标签且不在冷却期时补一张，失败打日志但不阻断主链路
            if self.sticker_picker is not None:
                sticker = self.sticker_picker.pick(reply)
                if sticker is not None:
                    try:
                        await self.channel.send_group_image(self.ctx.group_id, sticker)
                        sent_sticker = sticker.name
                        print(f"[media] 已发送表情包：{sent_sticker}", flush=True)
                    except Exception as exc:
                        if _is_qq_offline_error(exc):
                            self.ctx.health.record_qq_online_status(online=False, detail=str(exc))
                        print(f"[media] 表情包发送失败 ({sticker.name}): {exc!r}", flush=True)

        self.ctx.health.record_onebot_connected()
        self.ctx.health.record_qq_online_status(online=True)
        self.ctx.rate_fuse.record_sent(is_proactive=is_proactive)
        self.ctx.roll_sent_day()
        self.ctx.sent_count_today += 1
        self.ctx.persist_state()

        now_ms = int(time.time() * 1000)
        sent_msg = ChatMessage(
            msg_id=f"self_{now_ms}",
            ts_ms=now_ms,
            user_id=self.ctx.self_id,
            nickname=self.ctx.self_name,
            text=reply,
            is_self=True,
        )
        self.ctx.l0_store.append_many([sent_msg])
        self.ctx.recent.append(sent_msg)
        self.ctx.day_buffer.append(sent_msg)
        return DeliveryReceipt(True, voice_file=sent_voice, sticker_file=sent_sticker)
