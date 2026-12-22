from __future__ import annotations

from whale2.brain.agent import AgentTurnResult, _is_quotable_msg_id, guard_reply, resolve_target
from whale2.brain.conversation import (
    STYLE_GUIDE,
    ChatVibe,
    VibeCooldown,
    focus_message,
    group_context,
    quiet_reason,
    resolve_effective_vibe,
)
from whale2.brain.examples import render_style_examples, select_style_examples
from whale2.brain.planner import (
    PlanAction, PlanDecision, format_cst_now, format_partitioned_chat, history_cutoff, lookup_speaker,
    summarize_self_activity,
)
from whale2.brain.replyer import sanitize_reply
from whale2.legacy_db import ChatMessage
from whale2.llm import LLMClient, extract_json_object
from whale2.memory.life import LifeController
from whale2.memory.workspace import MemoryWorkspace
from whale2.tools.lookup import LookupResult, LookupService


class SingleHopBrain:
    """
    单跳极速实验版大脑：
    将决策（ignore / wait / lookup / reply）与温柔自然回复合并进单次调用，
    普通轮次仅 1 次 LLM 调用（~2 秒），只有命中 lookup 时才查资料并补一次回复。
    """

    def __init__(
        self,
        llm: LLMClient,
        workspace: MemoryWorkspace,
        lookup: LookupService,
        life: LifeController,
        *,
        model: str,
        disable_thinking: bool = True,
    ) -> None:
        self.llm = llm
        self.workspace = workspace
        self.lookup = lookup
        self.life = life
        self.model = model
        self.disable_thinking = disable_thinking
        self.vibe_cooldown = VibeCooldown()

    def _build_system_prompt(self) -> str:
        return (
            f"{self.workspace.soul}\n\n"
            f"{self.workspace.group_vibe}\n\n"
            f"{STYLE_GUIDE}\n\n"
            "## 单跳决策与发言输出协议（严格输出单个 JSON 对象）\n"
            "请先判断此刻该不该开口，再在需要时直接写出鲸鲸发到群里的那一句话：\n"
            "{\n"
            '  "action": "ignore" | "wait" | "lookup" | "reply",\n'
            '  "reason": "15字以内判断理由",\n'
            '  "vibe": "casual" | "absurd" | "playful" | "warm" | "hype",\n'
            '  "lookup_query": "仅 action==lookup 时填1个词条或历史关键词，否则空",\n'
            '  "prefer_history": false,\n'
            '  "lookup_speaker_index": null,\n'
            '  "reply_to_index": null,\n'
            '  "reply": "仅 reply 时填要发的口语短句，不写括号动作或引号，否则空"\n'
            "}\n\n"
            "判断原则：\n"
            "1. 被点名就接找你的那句。旁听时只接新话题，已经很活跃或别人在单独对接就 ignore，话头没说完选 wait。\n"
            "2. 遇不懂的新词或群内旧事且想接话时，优先 lookup 后台查，绝不在群里傻乎乎追问「这是什么呀」。\n"
            "3. 只接一个人的话。接较早一条时 reply_to_index 填对应的 # 序号，接最后一句或冷场填 null。\n"
            "4. 查群聊旧事时 prefer_history 填 true，只查特定发言人时 lookup_speaker_index 填他本次发言的 # 序号。\n"
            "5. 按语境与[对象相处尺度]选择 vibe 并匹配对应口吻：casual(日常) / absurd(抽象把荒唐前提当真) / playful(熟人互损或轻轻回撩，对方禁损时勿选) / warm(对方低落自嘲或倾诉时立刻停梗站在他这边) / hype(跟着高兴夸细节)。"
        )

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
        if self.life.should_block_for_sleep(is_direct_mention=addressed_to_self):
            return AgentTurnResult(
                decision=PlanDecision(action=PlanAction.IGNORE, reason="作息睡眠静音"),
                blocked_by_fuse="asleep",
            )

        window = recent_messages[-25:]
        focus = focus_message(window, addressed_to_self)
        if reason := quiet_reason(window, addressed_to_self, is_cold_chat):
            return AgentTurnResult(PlanDecision(reason=reason), blocked_by_fuse="quiet")
        cutoff = history_cutoff(window, before_ts_ms)
        chat_lines = format_partitioned_chat(window)
        active_uids = [m.user_id for m in reversed(window) if not m.is_self]
        focus_uid = focus.user_id if not focus.is_self else ""
        focus_query = "\n".join(p for p in (focus.text, focus.media_summary or "") if p.strip())
        recent_self_texts = [m.text for m in window if m.is_self][-4:]
        people_cards = (
            ""
            if is_cold_chat
            else self.workspace.recall_people_for_turn(
                focus_uid,
                active_uids,
                query_text=focus_query,
                recent_self_texts=recent_self_texts,
                max_focus_notes=2,
                max_other_notes=2,
            )
        )
        focus_boundary = self.workspace.extract_person_boundary(focus.user_id) if not focus.is_self else ""
        baseline_vibe, baseline_directive = resolve_effective_vibe(
            ChatVibe.CASUAL,
            window,
            focus,
            person_boundary=focus_boundary,
            cold=is_cold_chat,
            playful_cooled_down=self.vibe_cooldown.should_cool_playful(),
        )
        social = (
            ""
            if is_cold_chat
            else group_context(window, focus, self.lookup, before_ts_ms=cutoff, vibe=baseline_vibe)
        )
        style_examples = (
            ""
            if is_cold_chat
            else render_style_examples(
                select_style_examples(
                    self.workspace,
                    vibe=baseline_vibe,
                    query_text=focus.text,
                    max_items=3,
                ),
                vibe=baseline_vibe,
            )
        )
        habits = self.workspace.render_habits()
        recent_daily = self.workspace.turn_daily(
            focus.text,
            cold=is_cold_chat,
            topic_text=focus.media_summary or "",
            recent_self_texts=recent_self_texts,
        )
        life_hint = self.life.pull_context_if_asked(
            focus.text,
            addressed_to_self=addressed_to_self,
        )
        consumed_event_id: str | None = None
        if life_hint is None and is_cold_chat:
            fresh = self.life.peek_fresh_ephemeral_event(is_cold_chat=True)
            if fresh is not None:
                life_hint = f"（可选的一次性近况，若自然可提一次）{fresh.summary}"
                consumed_event_id = fresh.id

        async def _call_once(extra_lookup: str | None, allow_lookup: bool) -> tuple[dict, int]:
            parts = [
                f"[当前北京时间] {format_cst_now()}",
                f"[你的近期活跃度] {summarize_self_activity(window)}",
                f"[是否直接找鲸鲸] {'是' if addressed_to_self else '否'}",
                f"[允许 lookup] {'是' if allow_lookup else '否（直接选 ignore/wait/reply）'}",
            ]
            if addressed_to_self:
                parts.append(f"[本轮直接找你的是 #{window.index(focus) + 1}] 请接这句话。")
            if is_cold_chat:
                parts.append("[冷场主动冒泡机会] 群里安静了一阵，可以自然抛个轻松话头或分享一句近况，不要选 wait。")
            if people_cards:
                parts.append(people_cards)
            if not is_cold_chat and (focus_boundary or baseline_vibe != ChatVibe.CASUAL):
                parts.append(f"[本轮频道与相处尺度]\n{baseline_directive}")
            if style_examples:
                parts.append(style_examples)
            if recent_daily:
                parts.append(f"[近两日群聊大事记（仅供跨天记事参考）]\n{recent_daily}")
            if habits:
                parts.append(f"[已确认的相处习惯]\n{habits}")
            if social:
                parts.append(social)
            if extra_lookup:
                parts.append(f"[后台刚查到的资料，自然融入别显摆]\n{extra_lookup}")
            if life_hint:
                parts.append(f"[按需近况]\n{life_hint}")
            parts.append(f"[最近群聊]\n{chat_lines}")

            resp = await self.llm.chat(
                [
                    {"role": "system", "content": self._build_system_prompt()},
                    {"role": "user", "content": "\n\n".join(parts)},
                ],
                model=self.model,
                temperature=0.65,
                max_tokens=600,
                disable_thinking=self.disable_thinking,
                json_mode=True,
            )
            try:
                return extract_json_object(resp.content), resp.latency_ms
            except Exception:
                return {"action": "ignore", "reason": "决策解析失败，默认沉默"}, resp.latency_ms

        data, ms = await _call_once(None, True)
        lookup_result: LookupResult | None = None

        if data.get("action") == "lookup" and data.get("lookup_query"):
            lookup_result = await self.lookup.lookup(
                str(data["lookup_query"]),
                before_ts_ms=cutoff,
                prefer_history=bool(data.get("prefer_history", False)),
                speaker=lookup_speaker(window, data.get("lookup_speaker_index")),
            )
            data, ms2 = await _call_once(lookup_result.summary, False)
            ms += ms2

        try:
            decision = PlanDecision.model_validate(data)
        except ValueError:
            decision = PlanDecision(reason="决策解析失败，默认沉默")
        if decision.action == PlanAction.LOOKUP or (decision.action == PlanAction.WAIT and is_cold_chat):
            decision = PlanDecision(reason="本轮结束，保持安静")
        target = resolve_target(window, decision, addressed=addressed_to_self, cold=is_cold_chat)
        if decision.action == PlanAction.REPLY:
            target_boundary = (
                self.workspace.extract_person_boundary(target.user_id)
                if not target.is_self
                else ""
            )
            decision.vibe, _ = resolve_effective_vibe(
                decision.vibe,
                window,
                target,
                person_boundary=target_boundary,
                cold=is_cold_chat,
                playful_cooled_down=self.vibe_cooldown.should_cool_playful(),
            )
        reply = sanitize_reply(str(data.get("reply") or "")) if decision.action == PlanAction.REPLY else None
        result = AgentTurnResult(
            decision=decision,
            reply=reply,
            lookup=lookup_result,
            planner_ms=ms,
            replyer_ms=0,
            used_life_hint=life_hint is not None,
            reply_to_msg_id=(
                target.msg_id if reply and target is not window[-1] and _is_quotable_msg_id(target.msg_id) else None
            ),
        )
        guard_reply(result, recent_messages, addressed=addressed_to_self, cold=is_cold_chat)
        if result.reply:
            self.vibe_cooldown.record(result.decision.vibe)
        if result.reply and consumed_event_id is not None:
            self.life.mark_consumed(consumed_event_id)
        return result
