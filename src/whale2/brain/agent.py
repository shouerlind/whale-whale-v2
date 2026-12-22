from __future__ import annotations

import re
from dataclasses import dataclass

from whale2.brain.conversation import (
    ChatVibe,
    VibeCooldown,
    focus_message,
    group_context,
    quiet_reason,
    resolve_effective_vibe,
)
from whale2.brain.examples import render_style_examples, select_style_examples
from whale2.brain.planner import PlanAction, PlanDecision, Planner, history_cutoff, lookup_speaker
from whale2.brain.replyer import Replyer, is_repetitive_reply, strip_echoed_prefix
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


def resolve_target(
    window: list[ChatMessage], decision: PlanDecision, *, addressed: bool, cold: bool,
) -> ChatMessage:
    if addressed and not cold and decision.action == PlanAction.REPLY:
        target = focus_message(window, True)
        decision.reply_to_index = window.index(target) + 1 if target is not window[-1] else None
        return target
    return _resolve_quote_target(window, decision.reply_to_index, is_cold_chat=cold) or window[-1]


def guard_reply(
    result: AgentTurnResult, window: list[ChatMessage], *, addressed: bool, cold: bool,
) -> AgentTurnResult:
    """在两种生成模式下执行同一套去照抄、防复读、查不到不追问规则。"""
    if result.decision.action != PlanAction.REPLY:
        return result
    target = next((m for m in window if m.msg_id == result.reply_to_msg_id), window[-1])
    reply = result.reply or ""
    if not cold:
        refs = [m.text for m in [target, *window[-4:]] if not m.is_self]
        reply = strip_echoed_prefix(reply, refs)
    recent = [m.text for m in window if m.is_self and 0 <= window[-1].ts_ms - m.ts_ms <= 900_000][-3:]
    if not cold and not addressed and target.directed_elsewhere:
        result.blocked_by_fuse, reason = "quiet", "让对方把自己的对话说完"
    elif not reply:
        result.blocked_by_fuse, reason = "empty_reply", "空回复"
    elif is_repetitive_reply(reply, recent, threshold=0.85 if addressed else 0.55):
        result.blocked_by_fuse, reason = "repeat_guard", "避免重复最近的发言"
    elif result.lookup and not result.lookup.found and re.search(r"(?:什么|啥)(?:意思|玩意|梗)|这是(?:什么|啥)", reply):
        result.blocked_by_fuse, reason = "unknown_jargon", "查不到就不追问"
    else:
        result.reply = reply
        return result
    result.decision = PlanDecision(action=PlanAction.IGNORE, reason=reason)
    result.reply = result.reply_to_msg_id = None
    return result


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
        self.vibe_cooldown = VibeCooldown()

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

        window = recent_messages[-25:]
        if reason := quiet_reason(window, addressed_to_self, is_cold_chat):
            return AgentTurnResult(PlanDecision(reason=reason), blocked_by_fuse="quiet")
        cutoff = history_cutoff(window, before_ts_ms)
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
                before_ts_ms=cutoff,
                prefer_history=decision.prefer_history,
                speaker=lookup_speaker(window, decision.lookup_speaker_index),
            )
            if addressed_to_self and lookup_result.found and not is_cold_chat:
                # 对方已经点名，查到依据后可直接交给表达器，省去重复的开口判断。
                decision.action = PlanAction.REPLY
                decision.angle = "针对点名的问题，按查到的证据回一句，拿不准的别编"
            else:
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
        target = resolve_target(window, decision, addressed=addressed_to_self, cold=is_cold_chat)
        latest_text = target.text
        life_hint = self.life.pull_context_if_asked(
            latest_text,
            addressed_to_self=addressed_to_self,
        )
        consumed_event_id: str | None = None
        if life_hint is None and is_cold_chat and cold_fresh_event is not None:
            life_hint = f"（可选的一次性近况，若自然可提一次）{cold_fresh_event.summary}"
            consumed_event_id = cold_fresh_event.id

        # 先解析精准引用目标，并透传给 Replyer 确保回复内容与 QQ 引用楼层严格对齐
        quote_target = target if target is not window[-1] and _is_quotable_msg_id(target.msg_id) else None
        reply_to_msg_id = quote_target.msg_id if quote_target is not None else None

        # 6. 结合人物卡「相处尺度」与安全底线收敛最终对话频道，再交给表达器生成回复
        person_boundary = (
            self.replyer.workspace.extract_person_boundary(target.user_id)
            if not target.is_self
            else ""
        )
        effective_vibe, vibe_directive = resolve_effective_vibe(
            decision.vibe,
            window,
            target,
            person_boundary=person_boundary,
            cold=is_cold_chat,
            playful_cooled_down=self.vibe_cooldown.should_cool_playful(),
        )
        decision.vibe = effective_vibe
        style_examples = (
            ""
            if is_cold_chat
            else render_style_examples(
                select_style_examples(
                    self.replyer.workspace,
                    vibe=effective_vibe,
                    query_text=latest_text,
                    max_items=2 if effective_vibe == ChatVibe.CASUAL else 3,
                ),
                vibe=effective_vibe,
            )
        )

        voice_requested = (
            self.voice_enabled and addressed_to_self and is_voice_request(latest_text)
        )
        reply, replyer_ms = await self.replyer.generate(
            recent_messages,
            angle=decision.angle,
            vibe=effective_vibe,
            vibe_directive=vibe_directive,
            style_examples=style_examples or None,
            lookup_context=lookup_result.summary if lookup_result else None,
            life_hint=life_hint,
            reply_to_target=quote_target.rendered if quote_target is not None else None,
            target=target,
            social_context=(
                ""
                if is_cold_chat
                else group_context(
                    window, target, self.lookup, before_ts_ms=cutoff, vibe=effective_vibe
                )
            ),
            voice_requested=voice_requested,
            is_cold_chat=is_cold_chat,
        )

        result = AgentTurnResult(
            decision=decision,
            reply=reply or None,
            lookup=lookup_result,
            planner_ms=planner_ms,
            replyer_ms=replyer_ms,
            used_life_hint=life_hint is not None,
            reply_to_msg_id=reply_to_msg_id,
        )
        guard_reply(result, recent_messages, addressed=addressed_to_self, cold=is_cold_chat)
        if result.reply:
            self.vibe_cooldown.record(result.decision.vibe)
        if result.reply and consumed_event_id is not None:
            self.life.mark_consumed(consumed_event_id)
        return result
