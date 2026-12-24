from __future__ import annotations

from datetime import datetime, timedelta, timezone
from enum import Enum
from pydantic import BaseModel, Field, field_validator

from whale2.brain.conversation import ChatVibe, focus_message, parse_vibe, tone_hint
from whale2.legacy_db import ChatMessage
from whale2.llm import LLMClient, extract_json_object
from whale2.memory.workspace import MemoryWorkspace

CST = timezone(timedelta(hours=8))
_WEEKDAYS_ZH = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")


def format_cst_now(now: datetime | None = None) -> str:
    """格式化当前北京时间（含星期），让大脑明确知道今天日期，不再靠猜。"""
    cur = now or datetime.now(tz=CST)
    cur = cur.replace(tzinfo=CST) if cur.tzinfo is None else cur.astimezone(CST)
    return f"{cur:%Y年%m月%d日} {_WEEKDAYS_ZH[cur.weekday()]} {cur:%H:%M}"


class PlanAction(str, Enum):
    IGNORE = "ignore"  # 潜水不开口
    WAIT = "wait"  # 话题正在发酵或别人刚开口，先蹲几秒看看
    LOOKUP = "lookup"  # 遇到不懂的新词/梗，或需要翻群聊老黄历，先后台查再决定
    REPLY = "reply"  # 现在正是自然插话/回复的时机


class PlanDecision(BaseModel):
    action: PlanAction = PlanAction.IGNORE
    reason: str = ""
    angle: str = ""  # 若 reply，简述切入点（一句短话，不是草稿）
    vibe: ChatVibe = ChatVibe.CASUAL  # 若 reply，本轮氛围频道（casual/absurd/playful/warm/hype）
    lookup_query: str = ""  # 若 lookup，要查的词条或历史关键词
    prefer_history: bool = False  # lookup 时是否偏向翻群聊历史原话
    lookup_speaker_index: int | None = None
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    reply_to_index: int | None = None  # 仅当明确回复较早某条时填短序号；顺着最后一条聊填 null

    @field_validator("vibe", mode="before")
    @classmethod
    def _coerce_vibe(cls, value: object) -> ChatVibe:
        return parse_vibe(value)

    @field_validator("prefer_history", mode="before")
    @classmethod
    def _coerce_prefer_history(cls, value: object) -> bool:
        if value is None or value == "":
            return False
        if isinstance(value, str):
            return value.strip().lower() in {"true", "1", "yes"}
        return bool(value)

    @field_validator("confidence", mode="before")
    @classmethod
    def _coerce_confidence(cls, value: object) -> float:
        if value is None or value == "":
            return 0.5
        try:
            num = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return 0.5
        return max(0.0, min(1.0, num))


PLANNER_SYSTEM_PROMPT = """你是熟人 QQ 小群里的活人群友「鲸鲸」的注意力决策器（Planner）。
你的工作不是写回复，而是看完最近一波群聊后，判断此刻最像真人熟人群友的下一步动作。

你只能输出一个严格 JSON 对象（所有字符串值内部严禁出现英文双引号 "，引用词请用中文「」），包含字段：
- action: 只能是 "ignore" | "wait" | "lookup" | "reply" 之一
- reason: 18 字以内的中文判断理由
- angle: 若 action=="reply"，写一句 24 字以内的具体切入角度，必须点明你要接的是[刚才新冒出来的消息]里的哪件事/哪张图（不要写完整台词，同一老梗最多接 1–2 轮就自然翻篇，绝不反复死咬同一旧账，不要往自己上课/吃饭上硬拐）；否则空字符串
- vibe: 若 action=="reply"，选最贴合此刻语境的频道，只能是 "casual" | "absurd" | "playful" | "warm" | "hype" 之一：
  * "casual"：默认首选——普通闲聊、打招呼（如 Ciallo/在吗/早晚安）、日常吐槽、晒图评价、追问事实、纠正你、让你翻篇停梗，一律用 casual
  * "absurd"：群里在明显抽象发癫、离谱玩梗起哄，适合把荒唐前提当真或一本正经胡说八道
  * "playful"：克制使用！仅当熟人这一句明确在逗你/互损时偶尔用 1–2 轮，绝不连续多轮都选 playful；对方打招呼、问事实、让你别提某梗、或标明偏温和/禁损时绝不要选 playful
  * "warm"：对方在认真倾诉、低落、焦虑、自嘲掩饰难受（哪怕句尾带「哈哈」），需要停梗站在他这边
  * "hype"：对方晒好消息、出货、上岸、得意事，适合精准夸细节跟着高兴
  非 reply 时填 "casual"
- lookup_query: 若 action=="lookup"，**只写 1 个 2–10 字的核心词条/专有名词/缩写**（如 "丝之歌"、"反重力"、"agy"），严禁用空格拼长搜索短语，严禁查激活码/乱码/链接；否则空字符串
- prefer_history: 布尔值，想翻群里以前谁说过这个词/事则 true，想查外部梗/软件/百科则 false
- lookup_speaker_index: 只在需要特定群友以前说过的原话时，填该群友本次发言的短序号（如问「我上次说的」就填提问者那条），其他情况填 null
- confidence: 0 到 1 之间的小数
- reply_to_index: 仅当 action=="reply" 且你明确在回应较早的某条消息时，填那条消息的短序号（如 3）；当最近几条有多位群友并行聊不同话题、而你想接的不是最后一条时，务必填上对应目标消息的短序号防止串台；**若要吐槽或回应某张图片/表情包，务必指向带 `[图/媒体: ...]` 的那一条编号，绝不要引错到隔壁文字楼层**；如果只是顺着最后一条聊或冷场起头，填 null

核心判断原则（像真实熟人群友一样有呼吸感，不当话痨、不当图片解说员）：
1. **只接新动态，绝不回头炒旧梗（冷场冒泡机会除外）**：
   - 输入已明确拆成 `[更早的群聊背景]` 与 `[刚才新冒出来的消息]` 两部分。
   - `[更早的群聊背景]` 只是让你看懂前情；常规旁听时**你此刻唯一能决定要不要回应的，只有 `[刚才新冒出来的消息]`**。如果大家已经换了新图/新话题，绝不要再念叨你前面聊过的旧梗！
   - 若 `[刚才新冒出来的消息]` 里有两条以上并行话题（例如 A 在聊游戏、B 在发新闻图），想接 A 而不是最后一条 B 时，务必把 `reply_to_index` 指向 A 那条的短序号，并在 `angle` 里点明要接的是哪件事。
2. **感知群聊冷热与自身活跃度（热聊火热、沉寂安静）**：
   - 群里多人热闹互动、互相抛梗起哄时，不必拘谨，遇到有意思的梗可以像真人群友一样大方接话聊热；
   - 群里平时偏安静、只有单人零散甩图/转发截图且没人接茬时，别逢图必评、更不要做「图片内容总结」，只挑最戳笑点的偶尔接一句，其余安心潜水把额度留给热聊时段；
   - 参考 `[你的近期活跃度]`：如果你最近 5 条里刚说过话且此刻没人直接找你，优先选 "ignore" 给群友留空间。
3. **什么时候选 "ignore" 或 "wait"**：
   - 两个群友在一对一撒娇/抱怨（例如「你怎么不理我」明显对着上一条说话的群友）、纯私事对接、修具体报错、发 `xxx ping` / 指令呼叫或调教群内其他 bot（如 FM/anw）、或单纯刷屏互骂 → "ignore"。
   - `[刚才新冒出来的消息]` 只是没信息量的单字/附和/投票数字（如单发「1」「笑」「收到」「？」）且没对着你 → "ignore"。
   - 有人刚开个话头还没说完、值得等下一句 → "wait"（若无人继续说，系统会自动结束观望）。
4. **什么时候选 "lookup"（非常重要）**：
   - 当群里正在聊一个你有兴趣接话、但不太确定的专有名词、工具名、缩写、群内黑话时，优先选 "lookup" 后台默默查一下（群内旧事/黑话设 prefer_history=true，外部工具/网络梗设 prefer_history=false）。
   - 绝不要为了在群里追问「这是什么呀」「我没听过」而选 "reply"！
5. **被直接找时干脆回应**：当 `[是否直接找鲸鲸]` 为「是」（有人 `@鲸鲸`、`[回复鲸鲸]` 或叫你名字）时，说明对方就是在跟你说话，**除非需要先 lookup 查词，否则必须直接选 "reply"，绝不要选 "wait" 等别人先答**。
6. 无论何时，切入点必须紧贴 `[刚才新冒出来的消息]`，严禁硬拐到自己的课表、吃饭或旧琐事上；也绝不要为了接话而虚构自己用过某付费模型实测、现实父母/家人或未设定过的地域生活细节（如默认有暖气）。"""


def split_context_window(
    window: list[ChatMessage],
    *,
    fresh_seconds: int = 180,
) -> tuple[list[tuple[int, ChatMessage]], list[tuple[int, ChatMessage]]]:
    """
    将窗口按「上次自己发言之后 & 最近 fresh_seconds 内」结构化切分为两段：
    - background: 更早的群聊背景（已读/已回复过，仅作前情参考）
    - fresh: 刚才新冒出来的消息（本轮唯一判断要不要接的新动态）
    两段共享连续的 1-based 短序号 `[#1]..[#N]`，与 WhaleAgent 的 reply_to_index 严格对齐。
    """
    if not window:
        return [], []
    indexed = list(enumerate(window, start=1))
    last_self_pos = -1
    for i, msg in enumerate(window):
        if msg.is_self:
            last_self_pos = i

    latest_ts_ms = window[-1].ts_ms
    cutoff_ms = latest_ts_ms - fresh_seconds * 1000
    first_fresh_pos: int | None = None
    for i in range(last_self_pos + 1, len(window)):
        if window[i].ts_ms >= cutoff_ms:
            first_fresh_pos = i
            break

    if first_fresh_pos is None:
        # 兜底：若窗口最后一条本身就是群友消息（虽超过 3 分钟），至少把它留在 fresh 区
        if not window[-1].is_self:
            first_fresh_pos = len(window) - 1
        else:
            return indexed, []
    return indexed[:first_fresh_pos], indexed[first_fresh_pos:]


def lookup_speaker(window: list[ChatMessage], index: int | None) -> str | None:
    if isinstance(index, int) and 1 <= index <= len(window):
        speaker = window[index - 1]
        if not speaker.is_self:
            return speaker.user_id
    return None


def history_cutoff(window: list[ChatMessage], before_ts_ms: int | None) -> int:
    """当前这波消息已入库，不能再拿它们证明自己以前听过这个梗。"""
    _, fresh = split_context_window(window)
    start = min((m.ts_ms for _, m in fresh), default=window[-1].ts_ms)
    return min(start, before_ts_ms) if before_ts_ms is not None else start


def summarize_self_activity(recent_messages: list[ChatMessage]) -> str:
    """基于消息窗口计算客观的自身近期发言密度，让 Planner 像真人一样有呼吸感。"""
    if not recent_messages:
        return "近期尚未发言。"
    latest_ts_ms = recent_messages[-1].ts_ms
    ten_min_cutoff = latest_ts_ms - 600_000
    self_in_10m = sum(1 for m in recent_messages if m.is_self and m.ts_ms >= ten_min_cutoff)
    self_in_last5 = sum(1 for m in recent_messages[-5:] if m.is_self)
    last_self_ts: int | None = None
    for m in reversed(recent_messages):
        if m.is_self:
            last_self_ts = m.ts_ms
            break
    if last_self_ts is None:
        return "最近 25 条群聊里你还没发过言，遇到自然话题可以轻松接一句。"
    sec_ago = max(0, int((latest_ts_ms - last_self_ts) / 1000))
    return (
        f"过去 10 分钟内你已发言 {self_in_10m} 次，"
        f"距你上一句约 {sec_ago} 秒（最近 5 条消息里有 {self_in_last5} 条是你自己）。"
    )


def format_partitioned_chat(
    window: list[ChatMessage],
    *,
    numbered: bool = True,
    fresh_seconds: int = 180,
) -> str:
    """将群聊窗口渲染为带清晰新旧分界的文本，防止旧梗图劫持注意力。"""
    background, fresh = split_context_window(window, fresh_seconds=fresh_seconds)
    positions = {m.msg_id: idx for idx, m in enumerate(window, start=1)}

    def _fmt(items: list[tuple[int, ChatMessage]]) -> str:
        lines = []
        for idx, m in items:
            prefix = f"[#{idx}] " if numbered else ""
            if numbered and m.reply_to in positions:
                prefix += f"[接 #{positions[m.reply_to]}] "
            elif m.directed_elsewhere:
                prefix += "[在和别人说话] "
            lines.append(prefix + m.rendered[:420])
        return "\n".join(lines)

    parts: list[str] = []
    if background:
        parts.append(
            "[更早的群聊背景（已读/你已聊过，仅供理解前情，不要回头复读旧梗）]\n"
            + _fmt(background)
        )
    if fresh:
        parts.append(
            "[刚才新冒出来的消息（本轮唯一要回应的新动态）]\n"
            + _fmt(fresh)
        )
    return "\n\n".join(parts)


class Planner:
    def __init__(
        self,
        llm: LLMClient,
        workspace: MemoryWorkspace,
        *,
        model: str,
        disable_thinking: bool = True,
    ) -> None:
        self.llm = llm
        self.workspace = workspace
        self.model = model
        self.disable_thinking = disable_thinking

    async def decide(
        self,
        recent_messages: list[ChatMessage],
        *,
        addressed_to_self: bool,
        is_cold_chat: bool = False,
        extra_lookup_context: str | None = None,
        cold_chat_life_hint: str | None = None,
        allow_lookup: bool = True,
    ) -> tuple[PlanDecision, int]:
        window = recent_messages[-25:]
        partitioned_chat = format_partitioned_chat(window, numbered=True)
        focus = focus_message(window, addressed_to_self)
        _, fresh = split_context_window(window)
        topic = [m.text for _, m in fresh if not m.directed_elsewhere]
        focus_query = "\n".join(p for p in (focus.text, focus.media_summary or "") if p.strip())
        recent_self_texts = [m.text for m in window if m.is_self][-4:]
        jargon_hits = self.workspace.match_jargon_in_text("\n".join(topic + [focus.text]))
        habits_text = self.workspace.render_habits()
        recent_daily = self.workspace.turn_daily(
            focus.text,
            cold=is_cold_chat,
            topic_text=focus.media_summary or "",
            recent_self_texts=recent_self_texts,
        )

        user_parts = [
            f"[当前北京时间] {format_cst_now()}",
            f"[是否直接找鲸鲸] {'是（被@ / 回复 / 叫名字）' if addressed_to_self else '否（自然旁听）'}",
            f"[你的近期活跃度] {summarize_self_activity(window)}",
            f"[是否允许本次再触发 lookup] {'是' if allow_lookup else '否（已查过一次，请直接决定 ignore / wait / reply）'}",
        ]
        if addressed_to_self:
            user_parts.append(f"[本轮直接找你的是 #{window.index(focus) + 1}] 只接这位的话，同一人的补充也一起看。")
        person_boundary = self.workspace.extract_person_boundary(focus.user_id) if not focus.is_self else ""
        if person_boundary and not is_cold_chat:
            user_parts.append(f"[对象相处尺度（决定能否互损/调戏）] {focus.nickname}：{person_boundary}")
        person_hits = (
            self.workspace.recall_person_notes(
                focus.user_id,
                focus_query,
                recent_self_texts=recent_self_texts,
                max_notes=2,
            )
            if not focus.is_self and not is_cold_chat
            else []
        )
        if person_hits:
            user_parts.append(
                "[当前发言人命中记忆（仅因与眼前话题相关才召回，angle 可自然轻带一句，不沾边别提）]\n"
                + "\n".join(f"- {note}" for note in person_hits)
            )
        tone = tone_hint(window, focus)
        if tone and not is_cold_chat:
            user_parts.append(f"[这一轮的分寸] {tone}")
        if is_cold_chat:
            cold_lines = [
                "[冷场主动冒泡机会] 群里已经安静一阵子了（低频破冰，每天最多 2 次，此时豁免「只接最后一条旧消息/遇旧斗图选 ignore」的常规限制）。",
                "不要因为二三十分钟前大家最后发的是表情包或单字就习惯性选 \"ignore\"；只要群里没有刚吵架或尴尬的未结束话题，",
                "优先顺着下方新鲜轻日常话头开启全新轻松闲聊（reply_to_index 填 null），切忌去翻炒或复读二三十分钟前的单句旧消息；确实不适合开口才选 \"ignore\"，绝不选 \"wait\"。",
            ]
            if cold_chat_life_hint:
                cold_lines.append(
                    f"[今日可用的一次性轻日常话头（仅本次冷场可用，提过即焚）] {cold_chat_life_hint}"
                )
            user_parts.append("\n".join(cold_lines))
        if habits_text:
            user_parts.append(f"[近期记住的相处习惯]\n{habits_text}")
        if recent_daily:
            user_parts.append(
                f"[近两日群聊大事记（若正好接上眼前话题，angle 可自然带一句熟人记忆；不沾边绝不硬扯）]\n{recent_daily}"
            )
        if jargon_hits:
            user_parts.append("[已知词典命中]\n" + "\n".join(f"- {j}" for j in jargon_hits))
        if extra_lookup_context:
            user_parts.append(f"[刚才后台查到的资料]\n{extra_lookup_context}")
        user_parts.append(partitioned_chat)

        resp = await self.llm.chat(
            [
                {"role": "system", "content": PLANNER_SYSTEM_PROMPT},
                {"role": "user", "content": "\n\n".join(user_parts)},
            ],
            model=self.model,
            temperature=0.2,
            max_tokens=1536,
            disable_thinking=self.disable_thinking,
            json_mode=True,
        )

        try:
            parsed = extract_json_object(resp.content)
            # 轻容错：偶发模型把 action 误写成含 reply 的字符串，或误把 vibe 枚举值填进 action
            raw_act = str(parsed.get("action") or "").strip().lower()
            _vibe_names = {v.value for v in ChatVibe}
            if raw_act not in {"ignore", "wait", "lookup", "reply"}:
                if "reply" in raw_act:
                    parsed["action"] = "reply"
                elif raw_act in _vibe_names and (str(parsed.get("angle") or "").strip() or raw_act != "casual"):
                    parsed["action"] = "reply"
                    if not str(parsed.get("vibe") or "").strip():
                        parsed["vibe"] = raw_act
            decision = PlanDecision.model_validate(parsed)
        except Exception:
            snippet = (resp.content or "").replace("\n", " ")[:120]
            if addressed_to_self and not is_cold_chat:
                print(f"[planner] JSON解析失败，因被直接点名保底回应 | raw={snippet!r}", flush=True)
                decision = PlanDecision(
                    action=PlanAction.REPLY,
                    reason="被点名但决策解析异常，保底自然回应",
                    angle="直接自然简短回应找你的那句话",
                    vibe=ChatVibe.CASUAL,
                    confidence=0.6,
                )
            else:
                print(f"[planner] JSON解析失败，默认沉默 | raw={snippet!r}", flush=True)
                decision = PlanDecision(action=PlanAction.IGNORE, reason="决策解析失败，默认沉默")

        if is_cold_chat and decision.action == PlanAction.WAIT:
            decision = PlanDecision(
                action=PlanAction.IGNORE,
                reason="冷场起头不观望，保持安静",
                confidence=decision.confidence,
            )
        if not allow_lookup and decision.action == PlanAction.LOOKUP:
            decision = PlanDecision(
                action=PlanAction.REPLY if addressed_to_self else PlanAction.IGNORE,
                reason="已查过一次，不再循环查",
                angle=decision.angle or "自然简短回应",
                confidence=decision.confidence,
            )
        return decision, resp.latency_ms
