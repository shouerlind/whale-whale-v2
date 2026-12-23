from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

_CST = timezone(timedelta(hours=8))
_PENDING_JARGON = "（来源：单人用例，待印证）"
_JARGON_LINE_RE = re.compile(r"^\s*-\s+\*\*(.+?)\*\*\s*[：:]\s*(.+)$")
_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9_\-]")
_DAILY_FILE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")
_PENDING_HABIT_LINE_RE = re.compile(r"^\s*-\s+(?:\[([a-zA-Z0-9_\-]+)\]\s+)?(.+)$")
_HABIT_ID_NUM_RE = re.compile(r"^h(\d+)$", re.IGNORECASE)
_HABIT_NORM_RE = re.compile(r"[\s，。、；：！？\"'“”‘’（）()→\->]+")
_DAILY_RECALL_CUE_RE = re.compile(r"昨天|昨晚|昨儿|前天|上次|之前|前几天|记得|还记|当时|刚才说|那天|后来呢")
_DAILY_ASCII_TERM_RE = re.compile(r"[a-z][a-z0-9_.-]{2,20}", re.IGNORECASE)
_DAILY_STOP_TOKENS = frozenset({
    "这个", "那个", "什么", "怎么", "还是", "就是", "可以", "没有", "不是", "觉得",
    "感觉", "真的", "哈哈", "一下", "一个", "我们", "你们", "他们", "今天", "明天",
    "现在", "已经", "应该", "可能", "好像", "时候", "东西", "问题", "知道", "意思",
    "表情", "图片", "媒体", "合并", "转发", "链接", "群友", "大家", "自己", "因为",
    "所以", "但是", "如果", "而且", "比较", "有点", "这里", "那里", "这样", "那样",
    "这么", "那么", "是不是", "有没有", "为什么", "鲸鲸", "回复",
    "http", "https", "www", "com", "png", "jpg", "gif", "webp", "the", "and", "for",
    "api", "bot", "url", "app", "web", "exe", "pdf", "pro", "max", "flash",
})


@dataclass(frozen=True)
class PendingHabit:
    """待审相处习惯草稿条目（存入 workspace/HABITS_PENDING.md，经人工确认后合并进 HABITS.md）。"""

    habit_id: str
    rule: str
    evidence: str = ""
    created_date: str = ""


def normalize_habit_text(text: str) -> str:
    """归一化习惯文本用于去重比较（忽略标点、空白与箭头格式差异）。"""
    cleaned = text.lstrip("-•* ").strip().lower()
    return _HABIT_NORM_RE.sub("", cleaned)


def is_duplicate_habit(candidate: str, existing_rules: Iterable[str]) -> bool:
    """判断候选习惯是否与已有规则完全重复或存在高重叠子串重复。"""
    norm = normalize_habit_text(candidate)
    if not norm:
        return True
    for raw in existing_rules:
        prev = normalize_habit_text(raw)
        if not prev:
            continue
        if norm == prev:
            return True
        if min(len(norm), len(prev)) >= 8 and (norm in prev or prev in norm):
            return True
    return False


def _sanitize_pending_field(text: str, *, max_len: int) -> str:
    cleaned = " ".join((text or "").splitlines()).replace("|", "｜").strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip()
    return cleaned


def _jargon_key_matches(key: str, lowered_text: str) -> bool:
    """
    词典词条命中判定：
    - 纯 ASCII 词条（如 wb / fm / csn / ai）强制 ASCII 词边界，防止误撞普通英文单词或网址；
    - 中文/混合词条直接做子串匹配。
    """
    if len(key) < 2:
        return False
    if key.isascii():
        return re.search(rf"(?<![a-z0-9_]){re.escape(key)}(?![a-z0-9_])", lowered_text) is not None
    return key in lowered_text


def _extract_topic_signals(text: str) -> tuple[str, set[str], set[str]]:
    """统一清洗文本并提取 (去噪短串, 去停用词中文双字集合, 专有 ASCII 词集合)，供记忆召回与防死咬冷却共用。"""
    cleaned = re.sub(r"https?://\S+", " ", (text or "").strip().lower())
    cleaned = re.sub(r"\[回复[^\]]{1,24}\]", " ", cleaned)
    cleaned = re.sub(r"@\S{1,24}", " ", cleaned).strip()
    if not cleaned:
        return "", set(), set()
    from whale2.memory.store import tokenize_for_fts

    raw_tokens = set(tokenize_for_fts(cleaned, max_tokens=32).split())
    tokens = {t for t in raw_tokens if len(t) >= 2 and t not in _DAILY_STOP_TOKENS}
    ascii_terms = {
        m.group(0).lower()
        for m in _DAILY_ASCII_TERM_RE.finditer(cleaned)
        if m.group(0).lower() not in _DAILY_STOP_TOKENS
    }
    return cleaned, tokens, ascii_terms


def _memory_relevance_score(
    item_text: str,
    *,
    cleaned_query: str,
    q_tokens: set[str],
    ascii_terms: set[str],
) -> int:
    """计算一条记忆与当前话题的相关度分值（零模型、确定性、高置信度）。"""
    lowered = (item_text or "").strip().lower()
    if not lowered or not cleaned_query:
        return 0
    score = 0
    if 2 <= len(cleaned_query) <= 16 and (
        _jargon_key_matches(cleaned_query, lowered)
        if cleaned_query.isascii()
        else (cleaned_query in lowered)
    ):
        score += 10
    if ascii_terms:
        matched_ascii = sum(1 for term in ascii_terms if _jargon_key_matches(term, lowered))
        score += matched_ascii * 6
    if q_tokens:
        _, item_tokens, _ = _extract_topic_signals(lowered)
        overlap = len(q_tokens & item_tokens)
        if overlap >= 2 or (len(q_tokens) == 1 and overlap == 1):
            score += overlap * 2
    return score


def _is_recently_mentioned(item_text: str, recent_self_texts: Iterable[str]) -> bool:
    """
    结构级防死咬冷却（Anti-Nagging Cooldown）：
    若一条记忆（人物笔记或大事记）的核心词已出现在鲸鲸最近几条发言中，
    本轮直接屏蔽该记忆不再注入，从源头杜绝同一老梗车轱辘连提多轮。
    """
    _, item_tokens, item_ascii = _extract_topic_signals(item_text)
    if not item_tokens and not item_ascii:
        return False
    for raw_self in recent_self_texts:
        cleaned_self = (raw_self or "").strip().lower()
        if not cleaned_self:
            continue
        if item_ascii and any(_jargon_key_matches(term, cleaned_self) for term in item_ascii):
            return True
        if item_tokens:
            _, self_tokens, _ = _extract_topic_signals(cleaned_self)
            shared = item_tokens & self_tokens
            if len(shared) >= 2:
                return True
            # 单条短核心词（如 2-3 字专名「五毛」「鸽子」）在极短记忆里命中即触发冷却
            if len(shared) == 1 and len(item_tokens) <= 4:
                return True
    return False


class MemoryWorkspace:
    """
    透明 Markdown 记忆台（借鉴 Letta Context Repositories 与 OpenClaw）：
    - SOUL.md：不可变核心人格与社交底线
    - GROUP.md：群语言画像与近期氛围
    - JARGON.md：群内黑话与查来的新词词典
    - PEOPLE/<user_id>.md：按活跃群友分人的印象卡（按需拼装）
    """

    def __init__(self, root: Path, *, shared_soul_path: Path | None = None) -> None:
        self.root = root
        self.shared_soul_path = shared_soul_path
        self.people_dir = root / "PEOPLE"
        self.root.mkdir(parents=True, exist_ok=True)
        self.people_dir.mkdir(parents=True, exist_ok=True)

    def ensure_initialized(self, template_dir: Path | str | None = None) -> list[str]:
        """首次启动时从通用模板目录初始化缺失的核心卡片，绝不覆盖用户已有记忆。"""
        base = Path(sys._MEIPASS) if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[3]
        src = Path(template_dir) if template_dir is not None else base / "templates" / "workspace"
        if not src.is_dir():
            return []
        self.root.mkdir(parents=True, exist_ok=True)
        created: list[str] = []
        # 若设置了 shared_soul_path（多群副群），默认继承主群 SOUL.md，不复制过时模板
        names = ("GROUP.md", "JARGON.md", "STYLE_EXAMPLES.md") if self.shared_soul_path else ("SOUL.md", "GROUP.md", "JARGON.md", "STYLE_EXAMPLES.md")
        for name in names:
            target = self.root / name
            source = src / name
            if not target.exists() and source.is_file():
                target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
                created.append(name)
        return created

    def _read_text(self, path: Path, default: str = "") -> str:
        if not path.exists():
            return default
        return path.read_text(encoding="utf-8").strip()

    @property
    def soul(self) -> str:
        local_soul = self._read_text(self.root / "SOUL.md")
        if local_soul:
            return local_soul
        if self.shared_soul_path is not None:
            return self._read_text(self.shared_soul_path)
        return ""

    @property
    def group_vibe(self) -> str:
        return self._read_text(self.root / "GROUP.md")

    def update_group_vibe(self, content: str) -> None:
        (self.root / "GROUP.md").write_text(content.strip() + "\n", encoding="utf-8")

    def load_jargon(self, *, confirmed_only: bool = False) -> dict[str, str]:
        text = self._read_text(self.root / "JARGON.md")
        entries: dict[str, str] = {}
        for line in text.splitlines():
            m = _JARGON_LINE_RE.match(line)
            if not m or (confirmed_only and line.endswith(_PENDING_JARGON)):
                continue
            raw_terms = m.group(1)
            meaning = m.group(2).strip()
            for alias in re.split(r"[/|、,，]", raw_terms):
                term = alias.strip()
                if term:
                    entries[term.lower()] = f"{raw_terms.strip()}：{meaning}"
        return entries

    def jargon_matches(self, text: str, max_items: int = 6) -> dict[str, str]:
        """只匹配对话正文，优先最近出现的词，别名合并。"""
        lowered = re.sub(r"https?://\S+", "", text.lower())
        matches: list[tuple[int, str, str]] = []
        for key, desc in self.load_jargon(confirmed_only=True).items():
            if key in lowered and _jargon_key_matches(key, lowered):
                matches.append((lowered.rfind(key), key, desc))
        hits: dict[str, str] = {}
        for _, key, desc in sorted(matches, reverse=True):
            if len(hits) >= max_items:
                break
            if desc not in hits.values():
                hits[key] = desc
        return hits

    def match_jargon_in_text(self, text: str, max_items: int = 6) -> list[str]:
        return list(self.jargon_matches(text, max_items).values())

    def list_jargon_terms(self, *, max_terms: int = 150) -> list[str]:
        """返回 JARGON.md 中去重后的规范词条名列表（供夜间睡眠整理防重复，不再在 40 条处截断）。"""
        text = self._read_text(self.root / "JARGON.md")
        terms: list[str] = []
        seen: set[str] = set()
        for line in text.splitlines():
            m = _JARGON_LINE_RE.match(line)
            if not m or line.endswith(_PENDING_JARGON):
                continue
            raw_term = m.group(1).strip()
            key = raw_term.lower()
            if raw_term and key not in seen:
                seen.add(key)
                terms.append(raw_term)
        if len(terms) > max_terms:
            return terms[-max_terms:]
        return terms

    def upsert_jargon(self, term: str, meaning: str, source: str = "后台查梗") -> bool:
        """新词追加，未印证的单人用例在多人使用后可升级，人工词条优先。"""
        clean_term = term.strip()
        clean_meaning = meaning.strip().replace("\n", " ")
        if not clean_term or not clean_meaning:
            return False
        jargon_path = self.root / "JARGON.md"
        if not jargon_path.exists():
            jargon_path.write_text("# JARGON · 群内黑话与新词词典\n\n", encoding="utf-8")
        line = f"- **{clean_term}**：{clean_meaning}（来源：{source}）\n"
        if clean_term.lower() in self.load_jargon():
            if not source.startswith("群内归纳，"):
                return False
            lines = jargon_path.read_text(encoding="utf-8").splitlines(keepends=True)
            for i, old in enumerate(lines):
                match = _JARGON_LINE_RE.match(old)
                if match and match[1].strip().lower() == clean_term.lower() and old.rstrip().endswith(_PENDING_JARGON):
                    lines[i] = line
                    jargon_path.write_text("".join(lines), encoding="utf-8")
                    return True
            return False
        with jargon_path.open("a", encoding="utf-8") as f:
            if jargon_path.stat().st_size and not jargon_path.read_bytes().endswith(b"\n"):
                f.write("\n")
            f.write(line)
        return True

    def _person_path(self, user_id: str) -> Path:
        safe = _SAFE_ID_RE.sub("_", user_id.strip()) or "unknown"
        return self.people_dir / f"{safe}.md"

    def read_person(self, user_id: str) -> str:
        return self._read_text(self._person_path(user_id))

    def write_person(self, user_id: str, markdown_card: str) -> None:
        self._person_path(user_id).write_text(markdown_card.strip() + "\n", encoding="utf-8")

    def extract_person_boundary(self, user_id: str) -> str:
        """从 PEOPLE/<uid>.md 提取置顶的「相处尺度：...」条目（供语气路由与互损安全护栏读取）。"""
        if not user_id:
            return ""
        card = self.read_person(user_id)
        if not card:
            return ""
        for raw_line in card.splitlines():
            line = raw_line.strip()
            if not line.startswith("-"):
                continue
            body = line.lstrip("-•* ").strip()
            for prefix in ("相处尺度：", "相处尺度:", "互动尺度：", "互动尺度:"):
                if body.startswith(prefix):
                    return body[len(prefix) :].strip()
        return ""

    def render_active_people(self, user_ids: Iterable[str], max_people: int = 6) -> str:
        """只动态拼装当场在说话的群友卡片，保持热路径精简。"""
        cards: list[str] = []
        seen: set[str] = set()
        for uid in user_ids:
            if not uid or uid in seen:
                continue
            seen.add(uid)
            card = self.read_person(uid)
            if card:
                cards.append(card)
            if len(cards) >= max_people:
                break
        return "\n\n".join(cards)

    def render_person_brief(
        self,
        user_id: str,
        *,
        max_notes: int = 4,
        include_boundary: bool = True,
    ) -> str:
        """提取单人精简卡片（标题 + 可选相处尺度 + 前 N 条特征），供 Planner 与背景群友轻量复用。"""
        if not user_id:
            return ""
        card = self.read_person(user_id)
        if not card:
            return ""
        header = ""
        boundary_line = ""
        notes: list[str] = []
        for raw_line in card.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("#") and not header:
                header = line
                continue
            if not line.startswith("-"):
                continue
            body = line.lstrip("-•* ").strip()
            if body.startswith(("相处尺度：", "相处尺度:", "互动尺度：", "互动尺度:")):
                if include_boundary and not boundary_line:
                    boundary_line = f"- {body}"
                continue
            if len(notes) < max_notes:
                notes.append(f"- {body}")
        out = [p for p in (header, boundary_line, *notes) if p]
        return "\n".join(out)

    def _person_header_and_notes(self, user_id: str) -> tuple[str, list[str]]:
        if not user_id:
            return "", []
        card = self.read_person(user_id)
        if not card:
            return "", []
        header = ""
        notes: list[str] = []
        for raw_line in card.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("#") and not header:
                header = line
                continue
            if not line.startswith("-"):
                continue
            body = line.lstrip("-•* ").strip()
            if body.startswith(("相处尺度：", "相处尺度:", "互动尺度：", "互动尺度:")):
                continue
            if body:
                notes.append(body)
        return header, notes

    def recall_person_notes(
        self,
        user_id: str,
        query_text: str,
        *,
        recent_self_texts: Iterable[str] = (),
        max_notes: int = 2,
        min_score: int = 4,
    ) -> list[str]:
        """按当前话题相关性门控检索单人笔记（并自动冷却刚提过的旧梗），不沾边时返回空列表。"""
        _, notes = self._person_header_and_notes(user_id)
        if not notes or max_notes <= 0:
            return []
        cleaned_q, q_tokens, ascii_terms = _extract_topic_signals(query_text)
        if not cleaned_q:
            return []
        recent_list = [t for t in recent_self_texts if (t or "").strip()]
        scored: list[tuple[int, int, str]] = []
        for idx, note in enumerate(notes):
            if recent_list and _is_recently_mentioned(note, recent_list):
                continue
            score = _memory_relevance_score(
                note,
                cleaned_query=cleaned_q,
                q_tokens=q_tokens,
                ascii_terms=ascii_terms,
            )
            if score >= min_score:
                scored.append((score, -idx, note))
        scored.sort(reverse=True)
        return [note for _, _, note in scored[:max_notes]]

    def recall_people_for_turn(
        self,
        focus_uid: str,
        active_uids: Iterable[str],
        *,
        query_text: str,
        recent_self_texts: Iterable[str] = (),
        max_focus_notes: int = 2,
        max_other_notes: int = 2,
    ) -> str:
        """
        结构级「按话题按需召回」群友记忆：
        - 绝不再每轮全量硬塞 5 个人 40 条杂事（防止发个打招呼就被硬套旧梗）；
        - 只有当前话题真撞上某条笔记、且鲸鲸最近几句还没提过该梗时，才精准抽出 1-2 条注入。
        """
        recent_list = [t for t in recent_self_texts if (t or "").strip()]
        blocks: list[str] = []
        if focus_uid:
            header, _ = self._person_header_and_notes(focus_uid)
            hits = self.recall_person_notes(
                focus_uid,
                query_text,
                recent_self_texts=recent_list,
                max_notes=max_focus_notes,
                min_score=4,
            )
            if hits:
                title = header or f"# {focus_uid}"
                blocks.append(
                    "[当前搭话对象命中记忆（仅因与眼前话题相关才召回，可顺嘴轻带一句，不硬背简历）]\n"
                    f"{title}\n" + "\n".join(f"- {n}" for n in hits)
                )

        other_lines: list[str] = []
        seen: set[str] = {focus_uid} if focus_uid else set()
        for uid in active_uids:
            if not uid or uid in seen:
                continue
            seen.add(uid)
            header, _ = self._person_header_and_notes(uid)
            hits = self.recall_person_notes(
                uid,
                query_text,
                recent_self_texts=recent_list,
                max_notes=1,
                min_score=6,
            )
            if hits:
                who = header.lstrip("# ").strip() if header else uid
                other_lines.append(f"- {who}：{hits[0]}")
                if len(other_lines) >= max_other_notes:
                    break
        if other_lines:
            blocks.append("[同场群友相关记忆]\n" + "\n".join(other_lines))
        return "\n\n".join(blocks)

    def render_people_for_turn(
        self,
        focus_uid: str,
        active_uids: Iterable[str],
        *,
        max_others: int = 3,
    ) -> str:
        """突出当前搭话主角的完整印象卡，其余在场群友压成简卡，避免 40 条杂事淹没焦点。"""
        blocks: list[str] = []
        focus_card = self.read_person(focus_uid) if focus_uid else ""
        if focus_card:
            blocks.append(
                "[当前搭话对象印象（若眼前话题正好撞上他的习惯或老梗，可顺嘴轻轻带一句熟人梗，不沾边绝不硬背简历）]\n"
                + focus_card
            )
        others: list[str] = []
        seen: set[str] = {focus_uid} if focus_uid else set()
        for uid in active_uids:
            if not uid or uid in seen:
                continue
            seen.add(uid)
            brief = self.render_person_brief(uid, max_notes=3, include_boundary=False)
            if brief:
                others.append(brief)
            if len(others) >= max_others:
                break
        if others:
            blocks.append("[同场其他群友简卡（仅作背景参考）]\n" + "\n\n".join(others))
        return "\n\n".join(blocks)

    # ---- Horon 风格「记录与自省分离」：原始反馈日志 + 离线沉淀习惯卡 ----

    @property
    def feedback_log_path(self) -> Path:
        return self.root / "FEEDBACK_LOG.md"

    @property
    def habits_path(self) -> Path:
        return self.root / "HABITS.md"

    @property
    def pending_habits_path(self) -> Path:
        return self.root / "HABITS_PENDING.md"

    def append_feedback(
        self,
        *,
        ts_label: str,
        speaker: str,
        feedback_text: str,
        self_reply: str | None = None,
    ) -> None:
        """热路径只记客观原话证据（0 延迟、不当场写认错稿），留给夜间离线自省消化。"""
        clean_fb = " ".join((feedback_text or "").splitlines()).strip()[:160]
        if not clean_fb:
            return
        clean_self = " ".join((self_reply or "").splitlines()).strip()[:100]
        if not self.feedback_log_path.exists():
            self.feedback_log_path.write_text(
                "# FEEDBACK_LOG · 群友原始反馈记录（待夜间自省消化）\n\n",
                encoding="utf-8",
            )
        parts = [f"- [{ts_label}] 群友({speaker})"]
        if clean_self:
            parts.append(f"我刚说：「{clean_self}」")
        parts.append(f"对方原话：「{clean_fb}」")
        with self.feedback_log_path.open("a", encoding="utf-8") as f:
            f.write(" | ".join(parts) + "\n")

    def read_pending_feedback(self) -> list[str]:
        """读取尚未被夜间自省消化的原始反馈行。"""
        text = self._read_text(self.feedback_log_path)
        return [line[2:].strip() for line in text.splitlines() if line.startswith("- ") and line[2:].strip()]

    def clear_pending_feedback(self) -> None:
        """夜间自省成功吸收后清空待消化反馈队列。"""
        if self.feedback_log_path.exists():
            self.feedback_log_path.write_text(
                "# FEEDBACK_LOG · 群友原始反馈记录（待夜间自省消化）\n\n",
                encoding="utf-8",
            )

    def consume_feedback(self, processed: list[str]) -> None:
        """只移除送去整理的原始前缀。模型生成期间新收到的反馈留给下一轮。"""
        current = self.read_pending_feedback()
        if processed and current[:len(processed)] == processed:
            remaining = current[len(processed):]
            self.feedback_log_path.write_text(
                "# FEEDBACK_LOG · 群友原始反馈记录（待夜间自省消化）\n\n"
                + "".join(f"- {line}\n" for line in remaining),
                encoding="utf-8",
            )

    def load_habits(self, *, max_items: int = 12) -> list[str]:
        """读取人工可审可改的相处习惯卡片（格式：情境 → 做法）。"""
        text = self._read_text(self.habits_path)
        items = [
            line[2:].strip()
            for line in text.splitlines()
            if line.startswith("- ") and line[2:].strip()
        ]
        return items[:max_items]

    def write_habits(self, habits: list[str], *, max_items: int = 12) -> None:
        cleaned = [h.lstrip("-•* ").strip() for h in habits if h and h.lstrip("-•* ").strip()]
        cleaned = cleaned[:max_items]
        body = "\n".join(f"- {h}" for h in cleaned)
        header = "# HABITS · 群聊相处习惯（由夜间自省沉淀，可随时手动增删）\n\n"
        self.habits_path.write_text((header + body).strip() + "\n", encoding="utf-8")

    def render_habits(self, *, max_items: int = 12) -> str:
        items = self.load_habits(max_items=max_items)
        if not items:
            return ""
        return "\n".join(f"- {item}" for item in items)

    def _next_pending_habit_num(self, items: Iterable[PendingHabit]) -> int:
        max_num = 0
        for item in items:
            m = _HABIT_ID_NUM_RE.match(item.habit_id.strip())
            if m:
                max_num = max(max_num, int(m.group(1)))
        return max_num + 1

    def load_pending_habits(self) -> list[PendingHabit]:
        """读取待审习惯草稿（workspace/HABITS_PENDING.md）。"""
        text = self._read_text(self.pending_habits_path)
        if not text:
            return []
        items: list[PendingHabit] = []
        used_ids: set[str] = set()
        fallback_num = 1
        for line in text.splitlines():
            m = _PENDING_HABIT_LINE_RE.match(line)
            if not m:
                continue
            raw_id = (m.group(1) or "").strip()
            body = m.group(2).strip()
            if not body:
                continue
            segments = [seg.strip() for seg in body.split("|") if seg.strip()]
            if not segments:
                continue
            rule = segments[0].lstrip("-•* ").strip()
            if not rule:
                continue
            evidence = ""
            created_date = ""
            for seg in segments[1:]:
                if seg.startswith(("证据：", "证据:")):
                    evidence = seg.split("：", 1)[-1] if "：" in seg else seg.split(":", 1)[-1]
                    evidence = evidence.strip()
                elif seg.startswith(("日期：", "日期:")):
                    created_date = seg.split("：", 1)[-1] if "：" in seg else seg.split(":", 1)[-1]
                    created_date = created_date.strip()
            if not raw_id:
                while f"h{fallback_num}" in used_ids:
                    fallback_num += 1
                raw_id = f"h{fallback_num}"
                fallback_num += 1
            used_ids.add(raw_id.lower())
            items.append(
                PendingHabit(
                    habit_id=raw_id,
                    rule=rule,
                    evidence=evidence,
                    created_date=created_date,
                )
            )
        return items

    def _write_pending_habits(self, items: list[PendingHabit]) -> None:
        header = "# HABITS_PENDING · 待审相处习惯（经人工确认后合并进 HABITS.md 生效）\n\n"
        lines: list[str] = []
        for item in items:
            parts = [f"- [{item.habit_id}] {item.rule}"]
            if item.evidence:
                parts.append(f"证据：{item.evidence}")
            if item.created_date:
                parts.append(f"日期：{item.created_date}")
            lines.append(" | ".join(parts))
        body = "\n".join(lines)
        content = (header + body).strip() + "\n"
        self.pending_habits_path.write_text(content, encoding="utf-8")

    def add_pending_habits(
        self,
        habits: Iterable[str | PendingHabit | dict[str, str]],
        *,
        evidence: str = "",
        created_date: str | None = None,
        max_pending: int = 30,
    ) -> list[PendingHabit]:
        """向 HABITS_PENDING.md 追加待审建议习惯，自动跳过与已生效/已待审重复的条目。"""
        active_rules = self.load_habits(max_items=50)
        existing_pending = self.load_pending_habits()
        known_rules = list(active_rules) + [item.rule for item in existing_pending]
        next_num = self._next_pending_habit_num(existing_pending)
        default_date = (created_date or datetime.now(tz=_CST).strftime("%Y-%m-%d")).strip()
        default_evidence = _sanitize_pending_field(evidence, max_len=100)

        added: list[PendingHabit] = []
        for raw in habits:
            if isinstance(raw, PendingHabit):
                raw_rule = raw.rule
                item_evidence = _sanitize_pending_field(raw.evidence or default_evidence, max_len=100)
                item_date = (raw.created_date or default_date).strip()
            elif isinstance(raw, dict):
                raw_rule = str(raw.get("rule") or raw.get("habit") or "")
                item_evidence = _sanitize_pending_field(
                    str(raw.get("evidence") or default_evidence), max_len=100
                )
                item_date = str(raw.get("created_date") or default_date).strip()
            else:
                raw_rule = str(raw or "")
                item_evidence = default_evidence
                item_date = default_date

            clean_rule = _sanitize_pending_field(raw_rule.lstrip("-•* "), max_len=120)
            if not clean_rule or is_duplicate_habit(clean_rule, known_rules):
                continue

            entry = PendingHabit(
                habit_id=f"h{next_num}",
                rule=clean_rule,
                evidence=item_evidence,
                created_date=item_date,
            )
            next_num += 1
            known_rules.append(clean_rule)
            added.append(entry)

        if added:
            merged = (existing_pending + added)[-max(1, int(max_pending)) :]
            self._write_pending_habits(merged)
        return added

    def approve_pending_habit(
        self,
        habit_id: str,
        *,
        max_items: int = 12,
    ) -> PendingHabit | None:
        """采纳指定编号的待审习惯：写入 HABITS.md（去重限额）并从待审队列移除。"""
        target = (habit_id or "").strip().lower()
        if not target:
            return None
        pending = self.load_pending_habits()
        chosen: PendingHabit | None = None
        remaining: list[PendingHabit] = []
        for item in pending:
            if chosen is None and item.habit_id.strip().lower() == target:
                chosen = item
            else:
                remaining.append(item)
        if chosen is None:
            return None

        self._write_pending_habits(remaining)
        active = self.load_habits(max_items=max_items)
        if not is_duplicate_habit(chosen.rule, active):
            merged = (active + [chosen.rule])[-max(1, int(max_items)) :]
            self.write_habits(merged, max_items=max_items)
        return chosen

    def reject_pending_habit(self, habit_id: str) -> PendingHabit | None:
        """驳回并移除指定编号的待审习惯，不写入 HABITS.md。"""
        target = (habit_id or "").strip().lower()
        if not target:
            return None
        pending = self.load_pending_habits()
        rejected: PendingHabit | None = None
        remaining: list[PendingHabit] = []
        for item in pending:
            if rejected is None and item.habit_id.strip().lower() == target:
                rejected = item
            else:
                remaining.append(item)
        if rejected is None:
            return None

        self._write_pending_habits(remaining)
        return rejected

    def add_manual_habit(self, rule_text: str, *, max_items: int = 12) -> bool:
        """主人手工直接录入一条生效习惯写入 HABITS.md（自动去重限额，并清理同名待审项）。"""
        clean_rule = _sanitize_pending_field((rule_text or "").lstrip("-•* "), max_len=120)
        if not clean_rule:
            return False
        active = self.load_habits(max_items=max_items)
        if is_duplicate_habit(clean_rule, active):
            return False
        merged = (active + [clean_rule])[-max(1, int(max_items)) :]
        self.write_habits(merged, max_items=max_items)

        pending = self.load_pending_habits()
        if pending:
            cleaned_pending = [
                item for item in pending if not is_duplicate_habit(item.rule, [clean_rule])
            ]
            if len(cleaned_pending) != len(pending):
                self._write_pending_habits(cleaned_pending)
        return True

    # ---- 跨天大事记读取与检索（打通 SleepConsolidator -> DAILY/*.md -> 大脑/查梗闭环） ----

    @property
    def daily_dir(self) -> Path:
        return self.root / "DAILY"

    def _recent_daily_files(self, *, max_days: int) -> list[Path]:
        if not self.daily_dir.is_dir():
            return []
        files = [
            p
            for p in self.daily_dir.iterdir()
            if p.is_file() and _DAILY_FILE_RE.match(p.name)
        ]
        files.sort(key=lambda p: p.name, reverse=True)
        return files[: max(0, max_days)]

    def turn_daily(
        self,
        text: str,
        *,
        cold: bool,
        topic_text: str = "",
        recent_self_texts: Iterable[str] = (),
    ) -> str:
        """
        跨天大事记按需召回（含刚提过自动冷却）：
        1. 冷场破冰：返回近 2 天精简大事记（过滤刚提过的条目）；
        2. 明确带时间/回忆词（昨天/上次/记得等）：检索近 7 天，泛问无词命中时兜底近 2 天；
        3. 普通接话：即使不带时间词，也用当前话题对近 3 天大事记做高置信度匹配（仅真撞上连续剧才注入 1-2 条）。
        """
        if cold:
            return self.render_recent_daily(
                days=2,
                max_items_per_day=3,
                recent_self_texts=recent_self_texts,
            )
        query = "\n".join(part for part in (text or "", topic_text or "") if part.strip()).strip()
        if not query:
            return ""
        if _DAILY_RECALL_CUE_RE.search(text or ""):
            hits = self.search_daily(
                query,
                max_days=7,
                max_hits=3,
                min_score=2,
                recent_self_texts=recent_self_texts,
            )
            if hits:
                return "\n".join(hits)
            return self.render_recent_daily(days=2, max_items_per_day=3)
        hits = self.search_daily(
            query,
            max_days=3,
            max_hits=2,
            min_score=6,
            recent_self_texts=recent_self_texts,
        )
        return "\n".join(hits)

    def render_recent_daily(
        self,
        *,
        days: int = 2,
        max_items_per_day: int = 5,
        recent_self_texts: Iterable[str] = (),
    ) -> str:
        """渲染最近 N 天的精简大事记（跳过机器人最近刚提过的条目），严格控制 token 体积。"""
        self_texts = [t for t in recent_self_texts if (t or "").strip()]
        blocks: list[str] = []
        for path in self._recent_daily_files(max_days=days):
            lines = [
                line[2:].strip()
                for line in self._read_text(path).splitlines()
                if line.startswith("- ")
                and line[2:].strip()
                and not _is_recently_mentioned(line[2:].strip(), self_texts)
            ][:max_items_per_day]
            if not lines:
                continue
            day_label = path.stem
            blocks.append(f"【{day_label}】\n" + "\n".join(f"- {item}" for item in lines))
        return "\n".join(blocks)

    def search_daily(
        self,
        query: str,
        *,
        max_days: int = 14,
        max_hits: int = 4,
        min_score: int = 1,
        recent_self_texts: Iterable[str] = (),
    ) -> list[str]:
        """在最近两周的 DAILY 大事记里按专有名词与去停用词中文双字切分快速检索跨天记忆。"""
        cleaned_q, q_tokens, ascii_terms = _extract_topic_signals(query)
        if not cleaned_q:
            return []
        recent_list = [t for t in recent_self_texts if (t or "").strip()]
        scored: list[tuple[int, str, str]] = []
        for path in self._recent_daily_files(max_days=max_days):
            day_label = path.stem
            for line in self._read_text(path).splitlines():
                if not line.startswith("- "):
                    continue
                item = line[2:].strip()
                if not item:
                    continue
                if recent_list and _is_recently_mentioned(item, recent_list):
                    continue
                score = _memory_relevance_score(
                    item,
                    cleaned_query=cleaned_q,
                    q_tokens=q_tokens,
                    ascii_terms=ascii_terms,
                )
                if score >= min_score:
                    scored.append((score, day_label, f"[{day_label}] {item}"))
        scored.sort(key=lambda row: (row[0], row[1]), reverse=True)
        return [row[2] for row in scored[:max_hits]]
