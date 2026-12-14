from __future__ import annotations

from dataclasses import dataclass

from whale2.brain.planner import PlanAction, PlanDecision, Planner
from whale2.brain.replyer import Replyer, is_repetitive_reply
from whale2.legacy_db import ChatMessage
from whale2.memory.life import LifeController
from whale2.tools.lookup import LookupResult, LookupService
from whale2.tools.voice import is_voice_request


_MAX_QUOTE_AGE_MS = 2 * 3600 * 1000


def _is_quotable_msg_id(msg_id: str) -> bool:
    """
    校验 OneBot 11 可引用的真实消息 ID：
    - LLBot/NTQQ 的 message_id 为有符号 32 位整数，近半为合法负数（如 -1598456982），必须放行；
    - 仅拦截空串及内部合成前缀（self_ / legacy_）。
    """
    cleaned = (msg_id or "").strip()
    if not cleaned:
        return False
    lowered = cleaned.lower()
    if lowered.startswith(("self_", "legacy_")):
        return False
    return True


def _resolve_quote_target(
    recent_messages: list[ChatMessage],
    reply_to_index: int | None,
    *,
    is_cold_chat: bool,
) -> ChatMessage | None:
    """将 Planner 的短序号映射为合法的可引用群友消息；顺着最后一条或冷场时返回 None。"""
    if is_cold_chat or reply_to_index is None:
        return None
    indexed_window = recent_messages[-25:]
    if not (1 <= reply_to_index <= len(indexed_window) - 1):
        return None
    target = indexed_window[reply_to_index - 1]
    if target.is_self or not _is_quotable_msg_id(target.msg_id):
        return None
    latest_ts_ms = indexed_window[-1].ts_ms
    if latest_ts_ms > 0 and target.ts_ms > 0 and (latest_ts_ms - target.ts_ms) > _MAX_QUOTE_AGE_MS:
        return None
    return target


@dataclass
class AgentTurnResult:
    decision: PlanDecision
    reply: str | None = None
    lookup: LookupResult | None = None
    blocked_by_fuse: str | None = None
    planner_ms: int = 0
    replyer_ms: int = 0
    used_life_hint: bool = False
    reply_to_msg_id: str | None = None  # 需要精准引用时，映射回的真实群消息 id


class WhaleAgent:
    """
    2.0 核心大脑单轮编排：
    硬保险丝 → 极速决策器（Planner）→ 按需免费查梗/翻旧账（Lookup）→ 表达器（Replyer）
    """

    def __init__(
        self,
        planner: Planner,
        replyer: Replyer,
        lookup: LookupService,
        life: LifeController,
        *,
        voice_enabled: bool = False,
    ) -> None:
        self.planner = planner
        self.replyer = replyer
        self.lookup = lookup
        self.life = life
        self.voice_enabled = voice_enabled

    async def process_turn(
        self,
        recent_messages: list[ChatMessage],
        *,
        addressed_to_self: bool,
        is_cold_chat: bool = False,
        before_ts_ms: int | None = None,
    ) -> AgentTurnResult:
        if not recent_messages:
            return AgentTurnResult(
                decision=PlanDecision(action=PlanAction.IGNORE, reason="空消息窗口"),
                blocked_by_fuse="empty_window",
            )

        # 1. 硬保险丝：睡眠静音（非直接 @ 不打扰）
        if self.life.should_block_for_sleep(is_direct_mention=addressed_to_self):
            return AgentTurnResult(
                decision=PlanDecision(action=PlanAction.IGNORE, reason="作息睡眠静音"),
                blocked_by_fuse="asleep",
            )

        # 2. 冷场破冰时预先检查有无未消费的新鲜生活小事，仅用于冷场 Planner 感知（普通聊天绝不读取！）
        cold_fresh_event = (
            self.life.peek_fresh_ephemeral_event(is_cold_chat=True) if is_cold_chat else None
        )
        cold_chat_life_hint = cold_fresh_event.summary if cold_fresh_event is not None else None

        # 3. 第一跳极速决策
        decision, planner_ms = await self.planner.decide(
            recent_messages,
            addressed_to_self=addressed_to_self,
            is_cold_chat=is_cold_chat,
            cold_chat_life_hint=cold_chat_life_hint,
            allow_lookup=True,
        )
        lookup_result: LookupResult | None = None

        # 4. 若决策器认为需要先查梗或翻老黄历，后台执行后做一次复判
        if decision.action == PlanAction.LOOKUP and decision.lookup_query:
            lookup_result = await self.lookup.lookup(
                decision.lookup_query,
                before_ts_ms=before_ts_ms,
                prefer_history=decision.prefer_history,
            )
            decision, second_ms = await self.planner.decide(
                recent_messages,
                addressed_to_self=addressed_to_self,
                is_cold_chat=is_cold_chat,
                extra_lookup_context=lookup_result.summary,
                cold_chat_life_hint=cold_chat_life_hint,
                allow_lookup=False,
            )
            planner_ms += second_ms

        if decision.action != PlanAction.REPLY:
            return AgentTurnResult(
                decision=decision,
                lookup=lookup_result,
                planner_ms=planner_ms,
            )

        # 5. 日程与生活事件严格按需解锁（默认 None，物理隔离）
        latest_text = recent_messages[-1].text
        life_hint = self.life.pull_context_if_asked(
            latest_text,
            addressed_to_self=addressed_to_self,
        )
        consumed_event_id: str | None = None
        if life_hint is None and is_cold_chat and cold_fresh_event is not None:
            life_hint = f"（可选的一次性近况，若自然可提一次）{cold_fresh_event.summary}"
            consumed_event_id = cold_fresh_event.id

        # 先解析精准引用目标，并透传给 Replyer 确保回复内容与 QQ 引用楼层严格对齐
        quote_target = _resolve_quote_target(
            recent_messages,
            decision.reply_to_index,
            is_cold_chat=is_cold_chat,
        )
        reply_to_msg_id = quote_target.msg_id if quote_target is not None else None

        # 6. 生成自然回复（对方点名要听语音且语音功能开启时，告诉表达器不要嘴硬说发不了）
        voice_requested = (
            self.voice_enabled and addressed_to_self and is_voice_request(latest_text)
        )
        reply, replyer_ms = await self.replyer.generate(
            recent_messages,
            angle=decision.angle,
            lookup_context=lookup_result.summary if lookup_result else None,
            life_hint=life_hint,
            reply_to_target=quote_target.rendered if quote_target is not None else None,
            voice_requested=voice_requested,
            is_cold_chat=is_cold_chat,
        )

        # 6.5 发群前确定性物理刹车：拦截与最近 15 分钟内自身发言高重合的车轱辘复读
        if reply:
            latest_ts_ms = recent_messages[-1].ts_ms
            recent_self_texts = [
                m.text
                for m in recent_messages
                if m.is_self and (latest_ts_ms - m.ts_ms) <= 15 * 60 * 1000
            ][-3:]
            repeat_threshold = 0.85 if addressed_to_self else 0.55
            if is_repetitive_reply(reply, recent_self_texts, threshold=repeat_threshold):
                return AgentTurnResult(
                    decision=PlanDecision(
                        action=PlanAction.IGNORE,
                        reason="触发复读物理刹车，避免车轱辘重复",
                    ),
                    reply=None,
                    lookup=lookup_result,
                    blocked_by_fuse="repeat_guard",
                    planner_ms=planner_ms,
                    replyer_ms=replyer_ms,
                    used_life_hint=life_hint is not None,
                )

        # 一旦一次性生活小事被注入并用于回复，立刻烧毁，绝不复读
        if reply and consumed_event_id is not None:
            self.life.mark_consumed(consumed_event_id)

        return AgentTurnResult(
            decision=decision,
            reply=reply or None,
            lookup=lookup_result,
            planner_ms=planner_ms,
            replyer_ms=replyer_ms,
            used_life_hint=life_hint is not None,
            reply_to_msg_id=reply_to_msg_id,
        )
