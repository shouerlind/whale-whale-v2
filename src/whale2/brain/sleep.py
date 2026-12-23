from __future__ import annotations

import json
import re
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from whale2.brain.conversation import parse_vibe
from whale2.brain.examples import StyleExample, upsert_style_examples, verify_human_reply
from whale2.legacy_db import ChatMessage
from whale2.llm import LLMClient, LLMResponse, extract_json_object
from whale2.memory.life import LifeController
from whale2.memory.store import L0Store
from whale2.memory.workspace import MemoryWorkspace, _jargon_key_matches

SLEEP_SYSTEM_PROMPT = """你是鲸鲸的睡眠期离线记忆整理代理（Sleep-time Agent）。
现在群里安静了，你离线阅读今天的一段群聊原话，并结合已有群友印象卡做增量合并与精简，只输出一个严格 JSON 对象：
{
  "new_jargon": [
    {"term": "原话中出现的群梗或简称", "meaning": "本群含义，含反讽时说明（不超过45字）", "usage": "什么情况下拿来接话、哪里该收手（不超过30字）"}
  ],
  "people_updates": [
    {
      "user_id": "群友id（取方括号里的id，不要填self）",
      "nickname": "常用昵称",
      "rapport": "可选：有明确互动证据时概括此人的安全雷区与语气偏好（如「聊工作烦恼时别开玩笑」「偏好温和别怼」，不超过32字；绝不写鼓励互损/开涮鲸鲸的指令；无新证据填空字符串以保留旧尺度）",
      "merged_notes": ["把该群友已有印象与今日新观察融合去重后的精炼条目，只记此人自身的兴趣/技能/生活动态，最多保留 8 条，每条不超过32字"]
    }
  ],
  "daily_highlights": [
    "今天群里发生的有意思的公共事件或新冒出来的群梗（1句不超过40字）"
  ],
  "habits_updates": [
    "从[群友原始反馈记录]或本批群聊里群友明确纠正/教导/吐槽[self]的真实互动中提炼出的新建议「情境 → 做法」条目（每条不超过40字，写具体打算采用的做法，不写检讨认错稿；将进入待审队列由主人确认；无明确证据时务必返回 []）"
  ],
  "style_examples": [
    {
      "vibe": "absurd|playful|warm|hype|casual",
      "trigger": "引发高光接话的那句真人原话（不超过35字，去掉人名）",
      "reply": "群友接得最自然/好笑/走心的真人原话（必须摘自本批真人发言，绝不摘[self]且绝不编造，不超过35字）"
    }
  ]
}

严格规则：
1. 黑话挖掘（Jargon Miner）：只提取有明确多次上下文证据、以后在群里还会用到的黑话、谐音梗或工具简称；一次性人名/普通名词/猜不准的不要写；**绝不要把群内其他机器人的名字、ID 或唤醒前缀（见[群背景与已知机器人]）误学成群友简称或黑话**。
2. 人物卡增量更新（Speaker-centered Compaction）：**只输出本批群聊中有实质新观察、新进展的群友**；如果某群友的[已有印象卡]在本批里没有值得新增或修订的新内容，**直接省略，不要把旧卡原样重抄进 people_updates**！需要更新时结合旧卡融合去重，总数严格不超过 8 条；绝不把 A 的事安到 B 头上；忽略只有一两句水话的路人。
3. 习惯自省（Feedback / Self-Interaction → Pending Habits）：优先从[群友原始反馈记录]提炼；即使没有原始反馈记录，若[本批群聊原话]里出现群友明确纠正、打假、教导或吐槽 `[self]` 发言的真实互动（如指出鲸鲸瞎编、记错事实、复读、插话突兀），也可对照[已有生效相处习惯]和[当前待审习惯]，提炼 0–1 条尚未出现过的新建议写入 habits_updates；写清「遇到什么情境 → 具体怎么做」（如「被问用什么语音合成 → 不确定的技术细节别瞎编，直接说不太清楚」），绝不写「严禁/必须/下次注意」式空洞口号。没有明确纠偏/教导证据时返回 []，切勿硬凑。
4. 防回环（Anti Recall-loop）：
   - 绝对不要把机器人自己念叨的生活琐事（如上课、食堂吃饭、烫嘴）写进长期记忆或大事记；
   - **绝对不要把群友围绕 `[self]`（鲸鲸）的斗嘴、调侃、威胁或算旧账（如「炖了鲸鲸」「回炉」「开涮鲸鲸」「吐槽鲸鲸反驳型/人机/话密」）写进 `people_updates`、`daily_highlights` 或 `style_examples`**！这类互动若有纠偏价值只能提炼到 `habits_updates`，人物卡只记录群友自身稳定的兴趣、技能与生活。
5. 重点看明确引用后别人怎么接、当事人是否跟着玩。有明确证据时在 rapport 写清此人的安全雷区与偏好（如「偏好温和别怼」「提某事时别开玩笑」「平时轻松聊即可」），绝不写成「爱开涮鲸鲸、被回嘴照样玩」这类诱发互损循环的描述；没有新证据时 rapport 留空，系统会自动保留旧卡里的相处尺度。style_examples 只挑本批里群友之间接得特别地道、好笑或走心的 0–2 组真人原话对（必须原样摘自真人，没有亮点就返回 []）。
6. JSON 格式铁律：所有字符串值内部严禁出现英文双引号 "，需要引用请一律用中文「」引号。
7. 严控单批输出体量：people_updates 最多保留本批最有实质新进展的 6 位群友，new_jargon 最多 3 条，daily_highlights 最多 3 条，确保整段 JSON 紧凑不超长截断。"""

GROUP_REFRESH_SYSTEM_PROMPT = """你是鲸鲸的周期性群像整理代理。每隔较长时间（通常 2 周），你结合旧版 GROUP.md、近期群聊大事记、已确认黑话与本群活跃统计，温和增量更新这份群聊背景文档（GROUP.md）。

直接输出更新后的完整 Markdown 内容（不要包裹 ```markdown 代码块，不要输出额外解释），并严格遵守以下要求：
1. **结构精炼**：第一行保留 `# GROUP · ...` 标题，正文 5–8 条 `- ` 要点，总字数控制在 160–420 字之间，简洁易读。
2. **温和增量，保留核心定位**：保留旧版里仍然成立的群定位与相处底线；把明显过时的旧工具名、旧阶段描述（如「刚进群」）或不再聊的话题替换成近期高频话题与真实氛围。
3. **只写群像，不重复代码已兜底的项**：
   - 不要写静态的「句长中位 X 字 / 标点占比 X%」（系统会实时统计当场聊天节奏）；
   - 不要列举群内其他机器人名单或「不要当真人搭话」（系统已在独立机器人配置里自动过滤和避让）；
   - 不要重复写 SOUL.md 的人设细则或说话禁令；
   - 不要把具体某一天的偶发琐事、机器人自己的生活事件写进长期群背景。
4. **尊重原汁原味氛围**：客观概括群里真实的玩梗风格、笑声习惯和互动热度，不要强行净化或端着说教。"""


_SELF_META_TARGET_RE = re.compile(r"(鲸鲸|\[self\]|机器人|(?<![a-z0-9])bot(?![a-z0-9])|反驳型|人机)", re.IGNORECASE)
_SELF_META_BANTER_RE = re.compile(
    r"(炖|回炉|开涮|回嘴|调侃|吐槽|调教|算账|旧账|和解|翻篇|五毛|讨债|封号|踢了|幻觉|人机|反驳型|(?<![a-z0-9])ai(?![a-z0-9])|寻思|话密|互损|怼|威胁|起哄|追着念|拔网线)",
    re.IGNORECASE,
)


def _is_self_meta_banter(text: str) -> bool:
    """过滤围绕机器人自身展开的斗嘴/调侃/吐槽，避免写入长期记忆后触发跨日互损回环。"""
    s = (text or "").strip()
    if not s:
        return False
    return bool(_SELF_META_TARGET_RE.search(s) and _SELF_META_BANTER_RE.search(s))


def _strip_rapport_prefix(text: str) -> tuple[bool, str]:
    body = " ".join((text or "").split()).lstrip("-•* ").strip()
    for prefix in ("相处尺度：", "相处尺度:", "互动尺度：", "互动尺度:"):
        if body.startswith(prefix):
            return True, body[len(prefix) :].strip()
    return False, body


def _dedupe_notes(notes: list[str], max_items: int = 8) -> list[str]:
    """代码层硬去重兜底：去掉高度相似/重复条目并严格限制单卡条目数。"""
    cleaned: list[str] = []
    seen_norm: set[str] = set()
    for raw in notes:
        item = raw.lstrip("-•* ").strip()
        if not item:
            continue
        norm = re.sub(r"[\s，。、；：！？\"'“”‘’（）()]+", "", item.lower())
        if not norm or norm in seen_norm:
            continue
        # 防止子串重复
        if any(norm in prev or prev in norm for prev in seen_norm if min(len(norm), len(prev)) >= 8):
            continue
        seen_norm.add(norm)
        cleaned.append(item)
        if len(cleaned) >= max_items:
            break
    return cleaned


def _format_parse_error_detail(resp: LLMResponse, exc: Exception) -> str:
    """格式化睡眠整理 JSON 解析失败诊断摘要（含总长度、finish_reason、token 与出错片段）。"""
    content = resp.content or ""
    total_len = len(content)
    finish_reason = getattr(resp, "finish_reason", "") or "-"
    usage = resp.usage if isinstance(resp.usage, dict) else {}
    completion_tokens = usage.get("completion_tokens", "-")
    if total_len <= 200:
        snippet_part = f"raw={content!r}"
    else:
        pos = getattr(exc, "pos", None) if isinstance(exc, json.JSONDecodeError) else None
        if isinstance(pos, int) and 0 <= pos <= total_len:
            near = content[max(0, pos - 50) : min(total_len, pos + 50)]
            snippet_part = (
                f"head={content[:80]!r} near={near!r} tail={content[-60:]!r}"
            )
        else:
            snippet_part = f"head={content[:100]!r} tail={content[-80:]!r}"
    return (
        f"len={total_len} finish={finish_reason!r} "
        f"comp_tokens={completion_tokens} {snippet_part}"
    )


@dataclass
class SleepReport:
    added_jargon: list[str] = field(default_factory=list)
    updated_people: list[str] = field(default_factory=list)
    updated_habits: list[str] = field(default_factory=list)
    pending_habits: list[str] = field(default_factory=list)
    daily_highlights: list[str] = field(default_factory=list)
    added_style_examples: int = 0
    filtered_loop_messages: int = 0
    batches_run: int = 0
    failed_batches: int = 0
    processed_count: int = 0
    latency_ms: int = 0


class SleepConsolidator:
    """
    睡眠期离线固结（Letta Sleep-time Compute + MaiBot Jargon Miner + OpenClaw Daily Log & 防回环）：
    - 在空闲或夜间分批消化群聊原话，不抢热路径延迟；
    - 过滤已消费的生活琐事，防止 Recall-loop 污染长期记忆；
    - 读取旧人物卡做语义融合去重并限制单卡最多 8 条，长期运行不膨胀。
    """

    def __init__(
        self,
        llm: LLMClient,
        workspace: MemoryWorkspace,
        life: LifeController,
        *,
        model: str,
        disable_thinking: bool = True,
        max_notes_per_person: int = 8,
        peer_bot_ids: set[str] | None = None,
        peer_bot_names: set[str] | None = None,
        parse_retries: int = 1,
        store: L0Store | None = None,
    ) -> None:
        self.llm = llm
        self.workspace = workspace
        self.life = life
        self.model = model
        self.disable_thinking = disable_thinking
        self.max_notes_per_person = max_notes_per_person
        self.parse_retries = max(0, int(parse_retries))
        self.store = store
        # 默认空集合，由外部配置（Settings.peer_bot_ids / peer_bot_names）注入
        self.peer_bot_ids = set(peer_bot_ids) if peer_bot_ids is not None else set()
        self.peer_bot_names = (
            {name.strip().upper() for name in peer_bot_names if name.strip()}
            if peer_bot_names is not None
            else set()
        )

    def _is_peer_bot(self, message: ChatMessage) -> bool:
        """按 QQ 号与昵称识别同类/播报机器人：英文名精确匹配，中文名子串匹配。"""
        if message.user_id in self.peer_bot_ids:
            return True
        nick_upper = message.nickname.strip().upper()
        for name in self.peer_bot_names:
            if (nick_upper == name) if name.isascii() else (name in nick_upper):
                return True
        return False

    def _jargon_speakers(self, term: str, batch: list[tuple[int, ChatMessage]]) -> set[str]:
        key = term.lower()
        speakers = {
            m.user_id for _, m in batch if not m.is_self and _jargon_key_matches(key, m.text.lower())
        }
        # 本批至少有一条真人原话，再向前核实其他人是否也用过这个词。
        if len(speakers) == 1 and self.store is not None:
            for hit in self.store.search(term, before_ts_ms=batch[0][1].ts_ms, limit=24):
                if hit.is_self or self._is_peer_bot(hit.to_message()):
                    continue
                if _jargon_key_matches(key, hit.text.lower()):
                    speakers.add(hit.user_id)
        return speakers

    async def consolidate(
        self,
        messages: list[ChatMessage],
        *,
        day_label: str | None = None,
        batch_size: int = 120,
        min_split_batch: int = 10,
    ) -> SleepReport:
        report = SleepReport()
        clean_entries: list[tuple[int, ChatMessage]] = []
        for index, m in enumerate(messages, start=1):
            if m.is_self and self.life.is_recall_loop_text(m.text):
                report.filtered_loop_messages += 1
                continue
            # 跳过群内其他 bot（如聊天/播报机器人），减少噪音与避免写入人物印象卡
            if self._is_peer_bot(m):
                continue
            if not (m.text or "").strip() and not (m.media_summary or "").strip():
                continue
            clean_entries.append((index, m))

        pending_feedback = self.workspace.read_pending_feedback()[:30]
        existing_habits = self.workspace.load_habits(max_items=12)
        existing_pending_habits = self.workspace.load_pending_habits()
        if not clean_entries and not pending_feedback:
            return report

        initial_batches = (
            [clean_entries[offset : offset + batch_size] for offset in range(0, len(clean_entries), batch_size)]
            if clean_entries
            else [[]]
        )
        queue: deque[tuple[list[tuple[int, ChatMessage]], bool]] = deque(
            (b, idx == 0 and bool(pending_feedback)) for idx, b in enumerate(initial_batches)
        )
        feedback_consumed = False
        group_vibe = self.workspace.group_vibe
        bot_names_line = (
            "已知群内其他机器人（发言已过滤，切勿把它们的名字或唤醒前缀误学成黑话/群友简称）："
            + "、".join(sorted(self.peer_bot_names))
            if self.peer_bot_names
            else ""
        )
        min_split = max(1, int(min_split_batch))

        while queue:
            batch, allow_feedback = queue.popleft()
            report.batches_run += 1

            speakers = {m.user_id: m.nickname for _, m in batch if not m.is_self}
            batch_uids = list(speakers)
            existing_cards = self.workspace.render_active_people(batch_uids, max_people=10)
            existing_jargon = self.workspace.list_jargon_terms(max_terms=150)

            user_parts: list[str] = []
            if group_vibe or bot_names_line:
                bg_lines = [part for part in (group_vibe, bot_names_line) if part]
                user_parts.append("[群背景与已知机器人]\n" + "\n".join(bg_lines))
            if existing_jargon:
                user_parts.append(
                    "[已有黑话词条（勿重复输出或改写同义词）]\n" + ", ".join(existing_jargon)
                )
            if existing_cards:
                user_parts.append(f"[本批活跃群友已有印象卡（请融合去重后输出）]\n{existing_cards}")
            batch_has_self = any(m.is_self for _, m in batch)
            want_habit_review = (allow_feedback and bool(pending_feedback)) or batch_has_self
            if want_habit_review:
                if existing_habits:
                    user_parts.append(
                        "[已有生效相处习惯 HABITS.md（勿重复输出）]\n"
                        + "\n".join(f"- {h}" for h in existing_habits)
                    )
                if existing_pending_habits:
                    user_parts.append(
                        "[当前待审习惯 HABITS_PENDING.md（勿重复输出）]\n"
                        + "\n".join(f"- {item.rule}" for item in existing_pending_habits)
                    )
            if allow_feedback and pending_feedback:
                user_parts.append(
                    "[今日群友原始反馈记录（请提炼新增「情境 → 做法」写入 habits_updates 待审）]\n"
                    + "\n".join(f"- {fb}" for fb in pending_feedback)
                )
            if batch:
                positions = {m.msg_id: i for i, m in batch}
                lines = []
                for i, m in batch:
                    uid = "self" if m.is_self else m.user_id
                    quote = f" 接#{positions[m.reply_to]}" if m.reply_to in positions else ""
                    lines.append(f"[{uid}] [#{i}{quote}] {m.rendered[:150]}")
                user_parts.append("[本批群聊原话]\n" + "\n".join(lines))

            prompt_messages = [
                {"role": "system", "content": SLEEP_SYSTEM_PROMPT},
                {"role": "user", "content": "\n\n".join(user_parts)},
            ]
            data: dict[str, Any] | None = None
            max_attempts = 1 + self.parse_retries
            for attempt in range(max_attempts):
                try:
                    resp = await self.llm.chat(
                        prompt_messages,
                        model=self.model,
                        temperature=0.2,
                        max_tokens=8192,
                        disable_thinking=self.disable_thinking,
                        json_mode=False,
                    )
                except Exception as exc:
                    print(f"  [sleep batch {report.batches_run} error] {exc!r}", flush=True)
                    data = None
                    break
                report.latency_ms += resp.latency_ms

                try:
                    if getattr(resp, "finish_reason", "") == "length":
                        raise ValueError("睡眠整理输出触达 max_tokens 截断")
                    data = extract_json_object(resp.content)
                    for field_name in ("people_updates", "new_jargon", "daily_highlights", "habits_updates", "style_examples"):
                        if not isinstance(data.get(field_name, []), list):
                            raise ValueError(f"{field_name} 应为数组")
                    break
                except Exception as exc:
                    detail = _format_parse_error_detail(resp, exc)
                    if attempt + 1 < max_attempts:
                        print(
                            f"  [sleep batch {report.batches_run} parse retry] {exc!r} ({detail})",
                            flush=True,
                        )
                        continue
                    print(
                        f"  [sleep batch {report.batches_run} parse error] {exc!r} ({detail})",
                        flush=True,
                    )
                    data = None
                    break

            if data is None:
                # 批次偏大导致超时(502)或输出超长截断时，自动折半拆小重试，避免死卡在同一批
                if len(batch) > min_split:
                    mid = len(batch) // 2
                    print(
                        f"  [sleep batch {report.batches_run} split] 批次失败（{len(batch)} 条），自动折半为 {mid} + {len(batch) - mid} 条继续整理",
                        flush=True,
                    )
                    queue.appendleft((batch[mid:], False))
                    queue.appendleft((batch[:mid], allow_feedback))
                    continue
                # 已拆到最小批次仍失败：只提交连续成功的前缀，下次从失败批次开始，保留人物卡的时间顺序。
                report.failed_batches += 1
                break

            for item in data.get("new_jargon") or []:
                if not isinstance(item, dict):
                    continue
                term = str(item.get("term") or "").strip()
                meaning = " ".join(str(item.get("meaning") or "").split())[:80]
                if not 2 <= len(term) <= 24 or not meaning or term.upper() in self.peer_bot_names:
                    continue
                if term.isdigit() or re.search(r"[\r\n*/|、,，]", term):
                    continue
                evidence = self._jargon_speakers(term, batch)
                if not evidence:
                    continue
                usage = " ".join(str(item.get("usage") or "").split())[:30]
                if usage and len(evidence) > 1:
                    meaning += f"。用法：{usage}"
                source = f"群内归纳，{len(evidence)} 人使用" if len(evidence) > 1 else "单人用例，待印证"
                if self.workspace.upsert_jargon(term, meaning, source=source):
                    report.added_jargon.append(term)

            for p in data.get("people_updates") or []:
                if not isinstance(p, dict):
                    continue
                uid = str(p.get("user_id") or "").strip()
                if uid not in speakers or not uid or uid.lower() == "self":
                    continue
                nick = " ".join((speakers[uid] or uid).split())
                existing = self.workspace.read_person(uid)
                old_boundary = self.workspace.extract_person_boundary(uid)
                if _is_self_meta_banter(old_boundary):
                    old_boundary = ""
                old_lines = [
                    line[2:].strip()
                    for line in existing.splitlines()
                    if line.startswith("- ")
                    and not _strip_rapport_prefix(line[2:])[0]
                    and not _is_self_meta_banter(line[2:])
                ]

                raw_rapport = p.get("rapport")
                rapport = ""
                if isinstance(raw_rapport, str):
                    _, cleaned_rapport = _strip_rapport_prefix(raw_rapport)
                    if (
                        cleaned_rapport
                        and not self.life.is_recall_loop_text(cleaned_rapport)
                        and not _is_self_meta_banter(cleaned_rapport)
                    ):
                        rapport = cleaned_rapport[:50]

                # 兼容新版 merged_notes 与旧版 notes 字段
                raw_notes = p.get("merged_notes") or p.get("notes") or []
                if not isinstance(raw_notes, list):
                    raw_notes = []
                extracted_notes: list[str] = []
                for n in raw_notes:
                    if (
                        not isinstance(n, str)
                        or self.life.is_recall_loop_text(n)
                        or _is_self_meta_banter(n)
                    ):
                        continue
                    is_rap, clean_n = _strip_rapport_prefix(n)
                    if is_rap:
                        if clean_n and not rapport and not _is_self_meta_banter(clean_n):
                            rapport = clean_n[:50]
                        continue
                    if clean_n:
                        extracted_notes.append(clean_n[:80])

                notes = _dedupe_notes(extracted_notes, max_items=self.max_notes_per_person)
                final_rapport = rapport or old_boundary
                if not notes and not rapport:
                    continue

                if p.get("merged_notes") and notes:
                    final_notes = notes
                else:
                    final_notes = _dedupe_notes(
                        old_lines + notes,
                        max_items=self.max_notes_per_person,
                    )

                lines_out: list[str] = []
                if final_rapport:
                    lines_out.append(f"- 相处尺度：{final_rapport}")
                lines_out.extend(f"- {n}" for n in final_notes)
                if not lines_out:
                    continue
                header = f"# {nick}（{uid}）\n\n"
                self.workspace.write_person(uid, header + "\n".join(lines_out))
                if uid not in report.updated_people:
                    report.updated_people.append(uid)

            for hl in data.get("daily_highlights") or []:
                hl_str = str(hl).strip()
                if (
                    hl_str
                    and not self.life.is_recall_loop_text(hl_str)
                    and not _is_self_meta_banter(hl_str)
                    and hl_str not in report.daily_highlights
                ):
                    report.daily_highlights.append(hl_str)

            raw_examples = data.get("style_examples") or []
            if raw_examples and batch:
                human_texts = [m.text for _, m in batch if not m.is_self]
                verified_examples: list[StyleExample] = []
                for ex in raw_examples[:3]:
                    if not isinstance(ex, dict):
                        continue
                    trig = " ".join(str(ex.get("trigger") or "").split())[:60]
                    rep = " ".join(str(ex.get("reply") or "").split())[:60]
                    if not trig or not rep:
                        continue
                    if (
                        self.life.is_recall_loop_text(trig)
                        or self.life.is_recall_loop_text(rep)
                        or _is_self_meta_banter(trig)
                        or _is_self_meta_banter(rep)
                    ):
                        continue
                    if not verify_human_reply(rep, human_texts):
                        continue
                    verified_examples.append(
                        StyleExample(vibe=parse_vibe(ex.get("vibe")), trigger=trig, reply=rep)
                    )
                if verified_examples:
                    added_ex = upsert_style_examples(self.workspace, verified_examples)
                    report.added_style_examples += len(added_ex)

            if want_habit_review:
                raw_habits = data.get("habits_updates") or []
                if isinstance(raw_habits, list):
                    from_feedback = allow_feedback and bool(pending_feedback)
                    default_evidence = (
                        "；".join(pending_feedback[-2:])
                        if from_feedback
                        else "夜间群聊复盘（群友与鲸鲸互动自动提炼）"
                    )
                    max_batch_habits = 6 if from_feedback else 2
                    candidates: list[str | dict[str, str]] = []
                    for raw_item in raw_habits[:max_batch_habits]:
                        if isinstance(raw_item, dict):
                            candidates.append(
                                {
                                    "rule": str(raw_item.get("rule") or raw_item.get("habit") or ""),
                                    "evidence": str(raw_item.get("evidence") or default_evidence),
                                }
                            )
                        else:
                            text_item = str(raw_item).strip()
                            if text_item:
                                candidates.append(text_item)
                    if candidates:
                        added_pending = self.workspace.add_pending_habits(
                            candidates,
                            evidence=default_evidence,
                            created_date=day_label,
                        )
                        if added_pending:
                            report.pending_habits.extend(item.rule for item in added_pending)
                            existing_pending_habits = self.workspace.load_pending_habits()
                    if from_feedback:
                        feedback_consumed = True
            if batch:
                report.processed_count = batch[-1][0]

        if feedback_consumed:
            self.workspace.consume_feedback(pending_feedback)

        if day_label and report.daily_highlights:
            daily_dir = self.workspace.root / "DAILY"
            daily_dir.mkdir(parents=True, exist_ok=True)
            daily_file = daily_dir / f"{day_label}.md"
            old_highlights: list[str] = []
            if daily_file.exists():
                old_highlights = [
                    line[2:].strip()
                    for line in daily_file.read_text(encoding="utf-8").splitlines()
                    if line.startswith("- ") and line[2:].strip()
                ]
            merged_highlights = _dedupe_notes(
                old_highlights + report.daily_highlights,
                max_items=25,
            )
            content = f"# 群聊大事记 · {day_label}\n\n" + "\n".join(
                f"- {h}" for h in merged_highlights
            )
            daily_file.write_text(content + "\n", encoding="utf-8")

        return report

    async def refresh_group_profile(
        self,
        *,
        recent_daily: str = "",
        activity_summary: str = "",
        group_label: str = "",
    ) -> str | None:
        """
        低频周期刷新 GROUP.md：结合旧版群背景、近两周大事记、已确认黑话与活跃统计，
        温和淘汰过时话题并保持核心定位；任何异常或畸形输出都绝不覆盖原 GROUP.md。
        """
        current_group = self.workspace.group_vibe
        jargon_terms = self.workspace.list_jargon_terms(max_terms=60)
        parts: list[str] = []
        if group_label:
            parts.append(f"[当前群标识]\n{group_label}")
        if current_group:
            parts.append(f"[当前旧版 GROUP.md]\n{current_group}")
        if activity_summary:
            parts.append(f"[近期群活跃统计（仅作参考，不要生硬抄数字）]\n{activity_summary}")
        if recent_daily:
            parts.append(f"[近期群聊大事记]\n{recent_daily}")
        if jargon_terms:
            parts.append(f"[群内已收录高频词/黑话]\n{', '.join(jargon_terms)}")
        if len(parts) <= 1:
            return None

        try:
            resp = await self.llm.chat(
                [
                    {"role": "system", "content": GROUP_REFRESH_SYSTEM_PROMPT},
                    {"role": "user", "content": "\n\n".join(parts)},
                ],
                model=self.model,
                temperature=0.3,
                max_tokens=2048,
                disable_thinking=self.disable_thinking,
                json_mode=False,
            )
        except Exception as exc:
            print(f"[sleep] 周期刷新 GROUP.md 调用失败（保留旧版）: {exc!r}", flush=True)
            return None

        raw = (resp.content or "").strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", raw)
            raw = re.sub(r"\s*```$", "", raw).strip()
        # 基本质量门禁：长度合理、含要点、无 Recall-loop 污染
        bullet_count = sum(1 for line in raw.splitlines() if line.lstrip().startswith("- "))
        if not (60 <= len(raw) <= 1500) or bullet_count < 2:
            print(
                f"[sleep] 周期刷新 GROUP.md 输出不合规范（len={len(raw)}, bullets={bullet_count}），保留旧版",
                flush=True,
            )
            return None
        if self.life.is_recall_loop_text(raw):
            print("[sleep] 周期刷新 GROUP.md 触发防回环检查，保留旧版", flush=True)
            return None
        if not raw.startswith("#"):
            title = f"# GROUP · {group_label}" if group_label else "# GROUP · 群聊氛围与背景"
            raw = f"{title}\n\n{raw}"
        self.workspace.update_group_vibe(raw)
        return raw
