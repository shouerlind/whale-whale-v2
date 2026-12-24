from __future__ import annotations

import re

from whale2.brain.conversation import STYLE_GUIDE, ChatVibe, VIBE_PLAYBOOK, vibe_temperature
from whale2.brain.planner import format_cst_now, format_partitioned_chat
from whale2.legacy_db import ChatMessage
from whale2.llm import LLMClient, strip_thinking_tags
from whale2.memory.store import tokenize_for_fts
from whale2.memory.workspace import MemoryWorkspace

# 兜底剥离舞台剧本式前缀，例如「（在上课，偷偷看一眼）」「(悄悄回)」
_STAGE_PREFIX_RE = re.compile(r"^\s*[（(][^）)]{1,24}[）)]\s*")
# 兜底剥离模型误吐的自身名字前缀与句首假 @ 文本（QQ 纯文本 @ 不会真提醒，显得像人机）
_SELF_PREFIX_RE = re.compile(r"^\s*(?:鲸鲸(?:\(我\))?\s*[：:]\s*)+")
_FAKE_AT_PREFIX_RE = re.compile(r"^\s*@\S{1,20}\s+")
_EM_DASH_RE = re.compile(r"\s*——+\s*")
_ECHO_LEADING_SEP_CHARS = " \t\r\n，,。、；;：:！？!?~～—-…."


def sanitize_reply(raw: str) -> str:
    """极轻底线清洗：剥离思考链残余标签、剧本括号前缀、句首假 @、长破折号和多余引号。"""
    text = strip_thinking_tags(raw)
    text = _SELF_PREFIX_RE.sub("", text)
    text = _STAGE_PREFIX_RE.sub("", text)
    stripped_at = _FAKE_AT_PREFIX_RE.sub("", text)
    if stripped_at != text and len(stripped_at.strip()) >= 4:
        text = stripped_at.strip()
    text = _EM_DASH_RE.sub("，", text).strip("， ")
    if len(text) >= 2 and text[0] in {'"', "“", "'"} and text[-1] in {'"', "”", "'"}:
        text = text[1:-1].strip()
    return text


def strip_echoed_prefix(
    reply: str,
    reference_texts: list[str],
    *,
    min_ref_len: int = 6,
    min_rest_len: int = 4,
) -> str:
    """
    轻量保守去复读开头：仅当回复原封不动把群友一整句（>=6字）照抄在最前面、
    且剥离后仍剩余完整自然短句（>=4字）时，剥掉照抄的前缀，绝不误伤正常提及的短词。
    """
    text = (reply or "").strip()
    if len(text) < min_ref_len + min_rest_len:
        return text
    lowered = text.lower()
    for raw_ref in reference_texts:
        ref = (raw_ref or "").strip()
        if len(ref) < min_ref_len:
            continue
        if lowered.startswith(ref.lower()):
            rest = text[len(ref) :].lstrip(_ECHO_LEADING_SEP_CHARS)
            if len(rest) >= min_rest_len:
                return rest
    return text


def is_repetitive_reply(
    candidate: str,
    recent_self_texts: list[str],
    *,
    threshold: float = 0.55,
) -> bool:
    """
    发群前确定性物理刹车（借鉴 Horon「门禁优于软叮嘱」）：
    基于中英混合 bigram/词集重合率拦截原地车轱辘复读，避免连续几句反复念同一旧梗。
    """
    normalized = re.sub(r"[\W_]+", "", candidate.casefold())
    if len(normalized) >= 2 and any(
        re.sub(r"[\W_]+", "", prev.casefold()) == normalized for prev in recent_self_texts
    ):
        return True
    cand_tokens = set(tokenize_for_fts(candidate or "", max_tokens=48).split())
    if len(cand_tokens) < 3:
        return False
    for prev in recent_self_texts:
        prev_tokens = set(tokenize_for_fts(prev or "", max_tokens=48).split())
        if len(prev_tokens) < 3:
            continue
        overlap = len(cand_tokens & prev_tokens) / len(cand_tokens)
        if overlap >= threshold:
            return True
    return False


class Replyer:
    """
    热路径表达器：
    - 固定前缀：SOUL.md + GROUP.md（稳定可吃前缀缓存）
    - 动态拼装：仅拼当场说话群友的 PEOPLE 卡 + 命中的 JARGON + 后台查梗结果 + 最近原话
    - 物理隔离：默认完全不包含课表与历史生活琐事，除非 LifeController 显式放行
    """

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

    def build_system_prompt(self) -> str:
        return (
            f"{self.workspace.soul}\n\n"
            f"{self.workspace.group_vibe}\n\n"
            f"{STYLE_GUIDE}\n\n"
            "## 输出要求\n"
            "- 直接输出你要发到群里的那一句话，不要解释，不要加引号，不要加角色名前缀，不要写「（正在上课）」之类的括号动作。\n"
            "- 长短跟着当场节奏，能用三个字就别凑字数，走心时可以多说半句。不要整句照抄原话或生硬转移到自己身上。\n"
            "- 严格分清主语与事实：群友的经历、账单、耗时、领证或玩笑绝不要说成是自己干的，也不把分钟/数字瞎编改大；绝不虚构自己没设定过的现实父母/家人、软件/模型亲身实测或默认北方暖气等地域常识，聊到不确定的设定坦然顺话接，绝不硬编。"
        ).strip()

    async def generate(
        self,
        recent_messages: list[ChatMessage],
        *,
        angle: str,
        vibe: ChatVibe = ChatVibe.CASUAL,
        vibe_directive: str | None = None,
        style_examples: str | None = None,
        lookup_context: str | None = None,
        life_hint: str | None = None,
        reply_to_target: str | None = None,
        target: ChatMessage | None = None,
        social_context: str | None = None,
        voice_requested: bool = False,
        is_cold_chat: bool = False,
    ) -> tuple[str, int]:
        window = recent_messages[-25:]
        partitioned_chat = format_partitioned_chat(window)
        focus_msg = target or window[-1]
        focus_uid = focus_msg.user_id if not focus_msg.is_self else ""
        focus_query = "\n".join(
            p for p in (focus_msg.text, focus_msg.media_summary or "", angle or "") if p.strip()
        )
        recent_self_texts = [m.text for m in window if m.is_self][-4:]
        active_uids = [m.user_id for m in reversed(window) if not m.is_self]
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
        habits_text = self.workspace.render_habits()
        recent_daily = self.workspace.turn_daily(
            focus_msg.text,
            cold=is_cold_chat,
            topic_text=focus_msg.media_summary or "",
            recent_self_texts=recent_self_texts,
        )

        user_parts: list[str] = [f"[当前北京时间] {format_cst_now()}"]
        if people_cards:
            user_parts.append(people_cards)
        if habits_text:
            user_parts.append(f"[近期记住的相处习惯（群友教过的偏好与分寸）]\n{habits_text}")
        if recent_daily:
            user_parts.append(
                f"[近两日群聊大事记（严格看清主语与数字，别人的事绝不说成是自己干的；完全不沾边绝不硬搬）]\n{recent_daily}"
            )
        if social_context is None:
            hits = self.workspace.match_jargon_in_text(window[-1].text)
            social_context = "\n".join(hits)
        if social_context:
            user_parts.append(social_context)
        if lookup_context:
            user_parts.append(f"[你刚默默查到的背景，自然融入别显摆查过资料]\n{lookup_context}")
        if life_hint:
            user_parts.append(f"[按需近况参考]\n{life_hint}")
        if reply_to_target and not is_cold_chat:
            user_parts.append(
                f"[本次精准引用目标]\n{reply_to_target}\n"
                "请让大家一眼听出你在接这件事，不要串台或照抄原话。"
            )
        if voice_requested:
            user_parts.append(
                "[语音条提示] 对方明确想听你发语音，系统会自动把你这句话合成语音发出；"
                "请直接自然说一句 6–18 字的软糯短话，不要说「发不了语音/害羞不发」。"
            )
        effective_directive = vibe_directive if vibe_directive is not None else VIBE_PLAYBOOK.get(vibe, "")
        if effective_directive and not is_cold_chat:
            user_parts.append(f"[本轮对话频道与分寸]\n{effective_directive}")
        if style_examples and not is_cold_chat:
            user_parts.append(style_examples)
        if angle:
            user_parts.append(f"[你想接话的角度]\n{angle}")
        if is_cold_chat:
            user_parts.append(
                "群里已经安静一阵了。请直接围绕[按需近况参考]或[你想接话的角度]随口抛一条全新的 8–22 字轻松短闲聊冒个泡，"
                "绝不要复读或翻炒半小时前的旧消息："
            )
        else:
            user_parts.append(
                f"{partitioned_chat}\n\n"
                "请只围绕[刚才新冒出来的消息]直接输出鲸鲸现在发的这一条短句（不要整句照抄群友原话当开头，不要复述图片说明，不要回头念旧梗）："
            )

        resp = await self.llm.chat(
            [
                {"role": "system", "content": self.build_system_prompt()},
                {"role": "user", "content": "\n\n".join(user_parts)},
            ],
            model=self.model,
            temperature=vibe_temperature(vibe),
            max_tokens=512,
            disable_thinking=self.disable_thinking,
            json_mode=False,
        )
        return sanitize_reply(resp.content), resp.latency_ms
