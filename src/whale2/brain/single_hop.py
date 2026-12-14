from __future__ import annotations

from whale2.brain.agent import AgentTurnResult
from whale2.brain.planner import PlanAction, PlanDecision, format_cst_now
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

    def _build_system_prompt(self) -> str:
        return (
            f"{self.workspace.soul}\n\n"
            f"{self.workspace.group_vibe}\n\n"
            "## 单跳决策与发言输出协议（严格输出单个 JSON 对象）\n"
            "请先判断此刻该不该开口，再在需要时直接写出鲸鲸发到群里的那一句话：\n"
            "{\n"
            '  "action": "ignore" | "wait" | "lookup" | "reply",\n'
            '  "reason": "15字以内判断理由",\n'
            '  "lookup_query": "仅 action==lookup 时填1个词条或历史关键词，否则空",\n'
            '  "prefer_history": false,\n'
            '  "reply": "仅 action==reply 时填要发的6-22字温柔自然口语，绝不带括号动作或引号，否则空"\n'
            "}\n\n"
            "判断原则：\n"
            "1. 看到好玩梗图、有趣分享或公共话题可大方 reply 温柔捧哏；私人对接/调教FM机器人/单字刷屏/纯互骂选 ignore；话头刚起或敏感图选 wait。\n"
            "2. 遇不懂的新词或群内旧事且想接话时，优先 lookup 后台查，绝不在群里傻乎乎追问「这是什么呀」。\n"
            "3. 保持温柔软糯、平视群友的亲切口吻，禁止微博锐评式刻薄吐槽或居高临下指点，绝不硬拐课表与旧琐事。"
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

        window = recent_messages[-30:]
        chat_lines = "\n".join(m.rendered for m in window)
        active_uids = [m.user_id for m in reversed(window) if not m.is_self]
        people_cards = self.workspace.render_active_people(active_uids, max_people=5)
        jargon_hits = self.workspace.match_jargon_in_text(chat_lines)
        recent_daily = self.workspace.render_recent_daily(days=2, max_items_per_day=5)
        life_hint = self.life.pull_context_if_asked(
            window[-1].text,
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
                f"[是否直接找鲸鲸] {'是' if addressed_to_self else '否'}",
                f"[允许 lookup] {'是' if allow_lookup else '否（直接选 ignore/wait/reply）'}",
            ]
            if is_cold_chat:
                parts.append("[冷场主动冒泡机会] 群里安静了一阵，可以自然抛个轻松话头或分享一句近况，不要选 wait。")
            if people_cards:
                parts.append(f"[在场群友印象]\n{people_cards}")
            if recent_daily:
                parts.append(f"[近两日群聊大事记（仅供跨天记事参考）]\n{recent_daily}")
            if jargon_hits:
                parts.append("[群内黑话参考]\n" + "\n".join(f"- {j}" for j in jargon_hits))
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
                return {"action": "ignore", "reason": "解析失败沉默"}, resp.latency_ms

        data, ms = await _call_once(None, True)
        lookup_result: LookupResult | None = None

        if data.get("action") == "lookup" and data.get("lookup_query"):
            lookup_result = await self.lookup.lookup(
                str(data["lookup_query"]),
                before_ts_ms=before_ts_ms,
                prefer_history=bool(data.get("prefer_history", False)),
            )
            data, ms2 = await _call_once(lookup_result.summary, False)
            ms += ms2

        try:
            action = PlanAction(str(data.get("action", "ignore")))
        except ValueError:
            action = PlanAction.IGNORE

        decision = PlanDecision(
            action=action,
            reason=str(data.get("reason") or ""),
            lookup_query=str(data.get("lookup_query") or ""),
        )
        reply = sanitize_reply(str(data.get("reply") or "")) if action == PlanAction.REPLY else None
        if action == PlanAction.REPLY and not reply:
            decision.action = PlanAction.IGNORE
            reply = None
        if reply and consumed_event_id is not None:
            self.life.mark_consumed(consumed_event_id)

        return AgentTurnResult(
            decision=decision,
            reply=reply,
            lookup=lookup_result,
            planner_ms=ms,
            replyer_ms=0,
            used_life_hint=life_hint is not None,
        )
