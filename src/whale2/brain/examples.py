"""本群真人神回复范例库（workspace/STYLE_EXAMPLES.md）：读写、按频道检索、原话核验与零成本历史挖掘。"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from whale2.brain.conversation import (
    ChatVibe,
    _ACK,
    _BANTER,
    _CELEBRATE,
    _SERIOUS,
    parse_vibe,
)
from whale2.legacy_db import ChatMessage
from whale2.memory.store import L0Store, tokenize_for_fts
from whale2.memory.workspace import MemoryWorkspace

STYLE_EXAMPLES_FILENAME = "STYLE_EXAMPLES.md"

_VIBE_SECTION_ORDER: tuple[tuple[ChatVibe, str], ...] = (
    (ChatVibe.ABSURD, "absurd（抽象沙雕）"),
    (ChatVibe.PLAYFUL, "playful（互损作死 / 回撩）"),
    (ChatVibe.WARM, "warm（走心倾听）"),
    (ChatVibe.HYPE, "hype（捧场起哄）"),
    (ChatVibe.CASUAL, "casual（日常接话）"),
)

_PAIR_RE = re.compile(r"^\s*[-*•]\s*(.+?)\s*(?:->|→|=>)\s*(.+?)\s*$")
_URL_RE = re.compile(r"https?://", re.IGNORECASE)
_MEDIA_ONLY_RE = re.compile(r"^(?:\[[^\]]{1,16}\]\s*)+$")
_LAUGH_REACT_RE = re.compile(
    r"哈{2,}|笑死|草+|绷不住|逆天|离谱|绝了|卧槽|我靠|6{2,}|笑发财|太典|人才|神人|笑喷|哈哈|xswl|nb",
    re.IGNORECASE,
)
_PURE_LAUGH_RE = re.compile(r"^[哈草卧槽6？?！!~～.\s]+$")
_ABSURD_CUE_RE = re.compile(r"冰箱|火星|外星|穿越|重生|大帝|逆天|抽象|离谱|发癫|做梦|赛博|玄学|放冷冻")
_WARM_REPLY_RE = re.compile(r"歇|辛苦|抱抱|没事|慢慢来|别硬扛|不容易|难受|累|陪你|早点睡|缓一缓|理解")


@dataclass(frozen=True)
class StyleExample:
    """一条去身份化的本群真人接话范例（只学节奏、包袱和温度，不绑定具体人物）。"""

    vibe: ChatVibe
    trigger: str
    reply: str


def _clean_quote(raw: str) -> str:
    text = " ".join((raw or "").splitlines()).strip()
    if len(text) >= 2 and text[0] in {"「", '"', "“", "'"} and text[-1] in {"」", '"', "”", "'"}:
        text = text[1:-1].strip()
    return text


def _norm_key(text: str) -> str:
    return re.sub(r"[\W_]+", "", (text or "").casefold())


def _is_valid_example_text(text: str, *, is_reply: bool = False) -> bool:
    if not (2 <= len(text) <= 60):
        return False
    if _URL_RE.search(text) or _MEDIA_ONLY_RE.match(text):
        return False
    if text.isdigit():
        return False
    if is_reply and (_ACK.fullmatch(text) or _PURE_LAUGH_RE.fullmatch(text)):
        return False
    return True


def load_style_examples(workspace: MemoryWorkspace) -> list[StyleExample]:
    """解析 workspace/STYLE_EXAMPLES.md 中的分频道范例列表。"""
    path = workspace.root / STYLE_EXAMPLES_FILENAME
    if not path.is_file():
        return []
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    current_vibe = ChatVibe.CASUAL
    items: list[StyleExample] = []
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("##"):
            heading = line.lstrip("#").strip()
            current_vibe = parse_vibe(heading)
            continue
        match = _PAIR_RE.match(line)
        if not match:
            continue
        trigger = _clean_quote(match.group(1))
        reply = _clean_quote(match.group(2))
        if _is_valid_example_text(trigger) and _is_valid_example_text(reply, is_reply=True):
            items.append(StyleExample(vibe=current_vibe, trigger=trigger, reply=reply))
    return items


def _render_markdown(by_vibe: dict[ChatVibe, list[StyleExample]]) -> str:
    lines = [
        "# STYLE_EXAMPLES · 本群真人神回复范例库（夜间自动提炼，可随时手动增删）",
        "",
        "> 仅用于让鲸鲸学习本群真人的接话节奏、短句感与嘴替风格；绝不照抄原句。",
        "",
    ]
    for vibe, title in _VIBE_SECTION_ORDER:
        lines.append(f"## {title}")
        bucket = by_vibe.get(vibe) or []
        if not bucket:
            lines.append("<!-- 暂无范例，可手动按 `- 「群友原话」 -> 「神回复」` 格式补充 -->")
        else:
            for item in bucket:
                lines.append(f"- 「{item.trigger}」 -> 「{item.reply}」")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def upsert_style_examples(
    workspace: MemoryWorkspace,
    candidates: Iterable[StyleExample],
    *,
    max_per_vibe: int = 12,
) -> list[StyleExample]:
    """去重合并新范例到 workspace/STYLE_EXAMPLES.md，返回本次真正新增的条目。"""
    existing = load_style_examples(workspace)
    by_vibe: dict[ChatVibe, list[StyleExample]] = {v: [] for v, _ in _VIBE_SECTION_ORDER}
    seen_replies: set[str] = set()
    seen_pairs: set[tuple[str, str]] = set()

    for item in existing:
        by_vibe[item.vibe].append(item)
        rn = _norm_key(item.reply)
        tn = _norm_key(item.trigger)
        if rn:
            seen_replies.add(rn)
        if tn and rn:
            seen_pairs.add((tn, rn))

    added: list[StyleExample] = []
    for raw in candidates:
        trigger = _clean_quote(raw.trigger)[:60]
        reply = _clean_quote(raw.reply)[:60]
        vibe = parse_vibe(raw.vibe)
        if not _is_valid_example_text(trigger) or not _is_valid_example_text(reply, is_reply=True):
            continue
        tn = _norm_key(trigger)
        rn = _norm_key(reply)
        if not tn or not rn or rn in seen_replies or (tn, rn) in seen_pairs:
            continue
        if any(
            (rn in prev or prev in rn)
            for prev in seen_replies
            if min(len(rn), len(prev)) >= 6
        ):
            continue
        item = StyleExample(vibe=vibe, trigger=trigger, reply=reply)
        by_vibe[vibe].append(item)
        seen_replies.add(rn)
        seen_pairs.add((tn, rn))
        added.append(item)

    if not added:
        return []

    cap = max(1, int(max_per_vibe))
    for vibe in by_vibe:
        if len(by_vibe[vibe]) > cap:
            by_vibe[vibe] = by_vibe[vibe][-cap:]

    path = workspace.root / STYLE_EXAMPLES_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_render_markdown(by_vibe), encoding="utf-8")
    return added


def select_style_examples(
    workspace: MemoryWorkspace,
    *,
    vibe: ChatVibe,
    query_text: str,
    max_items: int = 3,
) -> list[StyleExample]:
    """
    热路径零模型检索：按当前 vibe 严格防串台筛选，结合 bigram 语境相关性与开场多样性排序。
    - WARM 频道绝不混入 absurd/playful 范例；
    - 其他频道优先取同频道范例，仅当该频道为空时温和回落最多 2 条 casual。
    """
    all_items = load_style_examples(workspace)
    if not all_items or max_items <= 0:
        return []

    pool = [it for it in all_items if it.vibe == vibe]
    effective_cap = max_items
    if not pool and vibe != ChatVibe.WARM:
        pool = [it for it in all_items if it.vibe == ChatVibe.CASUAL]
        effective_cap = min(max_items, 2)
    if not pool:
        return []

    q_tokens = set(tokenize_for_fts(query_text or "", max_tokens=32).split())

    def _score(idx_item: tuple[int, StyleExample]) -> tuple[float, int]:
        idx, item = idx_item
        t_tokens = set(tokenize_for_fts(item.trigger, max_tokens=32).split())
        overlap = (len(q_tokens & t_tokens) / max(1, len(q_tokens | t_tokens))) if (q_tokens and t_tokens) else 0.0
        punchy = 0.25 if 4 <= len(item.reply) <= 26 else 0.0
        # 较新的范例略加权，鼓励语感随群聊演进
        recency = 0.08 * (idx / max(1, len(pool)))
        return (overlap * 3.0 + punchy + recency, idx)

    ranked = [item for _, item in sorted(enumerate(pool), key=_score, reverse=True)]
    picked: list[StyleExample] = []
    seen_starts: set[str] = set()
    for item in ranked:
        start = item.reply[:2]
        if start in seen_starts and len(ranked) > effective_cap:
            continue
        picked.append(item)
        seen_starts.add(start)
        if len(picked) >= effective_cap:
            break
    return picked


def render_style_examples(examples: list[StyleExample], *, vibe: ChatVibe) -> str:
    if not examples:
        return ""
    lines = [
        f"[本群真人真实接话范例（当前频道={vibe.value}；只学节奏、短句感与嘴替风格，绝不照抄原句或强搬旧梗）]"
    ]
    for ex in examples:
        lines.append(f"- 群友：「{ex.trigger}」 → 接话：「{ex.reply}」")
    return "\n".join(lines)


def verify_human_reply(reply_text: str, human_texts: Iterable[str]) -> bool:
    """校验离线提炼的范例回复确实来自本批真人原话，严防大模型凭空编造或学回鲸鲸自己。"""
    cand_norm = _norm_key(reply_text)
    if len(cand_norm) < 2:
        return False
    cand_tokens = set(tokenize_for_fts(reply_text, max_tokens=32).split())
    for raw in human_texts:
        raw_norm = _norm_key(raw)
        if not raw_norm:
            continue
        if cand_norm == raw_norm or (len(cand_norm) >= 4 and cand_norm in raw_norm):
            return True
        if len(cand_tokens) >= 3:
            raw_tokens = set(tokenize_for_fts(raw, max_tokens=32).split())
            if raw_tokens and (len(cand_tokens & raw_tokens) / len(cand_tokens)) >= 0.65:
                return True
    return False


def _classify_pair_vibe(trigger: str, reply: str, reacted_laugh: bool) -> ChatVibe:
    if _SERIOUS.search(trigger) or _WARM_REPLY_RE.search(reply):
        return ChatVibe.WARM
    if _CELEBRATE.search(trigger):
        return ChatVibe.HYPE
    if _BANTER.search(trigger) or _BANTER.search(reply):
        return ChatVibe.PLAYFUL
    if reacted_laugh or _ABSURD_CUE_RE.search(trigger) or _ABSURD_CUE_RE.search(reply):
        return ChatVibe.ABSURD
    return ChatVibe.CASUAL


def mine_examples_from_messages(
    messages: list[ChatMessage],
    *,
    is_peer_fn: Callable[[ChatMessage], bool] | None = None,
    max_per_vibe: int = 8,
) -> list[StyleExample]:
    """
    零模型成本的历史范例冷启动挖掘器：
    从真实群聊流水里定位「真人触发句 → 真人接话」对，优先收录后面 45 秒内引发其他群友爆笑/共鸣，
    或明确命中走心/庆祝/互损语境的高质量短句对。
    """
    human_msgs = [
        m for m in messages
        if not m.is_self and (is_peer_fn is None or not is_peer_fn(m))
    ]
    if len(human_msgs) < 2:
        return []

    by_id = {m.msg_id: m for m in human_msgs if m.msg_id}
    buckets: dict[ChatVibe, list[tuple[float, StyleExample]]] = {v: [] for v, _ in _VIBE_SECTION_ORDER}

    for idx, msg in enumerate(human_msgs):
        reply_text = _clean_quote(msg.text)
        if not _is_valid_example_text(reply_text, is_reply=True):
            continue

        parent: ChatMessage | None = None
        if msg.reply_to and msg.reply_to in by_id:
            cand_parent = by_id[msg.reply_to]
            if cand_parent.user_id != msg.user_id and cand_parent.ts_ms <= msg.ts_ms:
                parent = cand_parent
        elif idx > 0:
            prev = human_msgs[idx - 1]
            if prev.user_id != msg.user_id and 0 <= msg.ts_ms - prev.ts_ms <= 25_000:
                parent = prev

        if parent is None:
            continue
        trigger_text = _clean_quote(parent.text)
        if not _is_valid_example_text(trigger_text):
            continue

        # 统计紧接着 45 秒内其他群友的爆笑/共鸣反馈
        laugh_reacts = 0
        for nxt in human_msgs[idx + 1 : idx + 5]:
            if nxt.ts_ms - msg.ts_ms > 45_000:
                break
            if nxt.user_id == msg.user_id:
                continue
            if _LAUGH_REACT_RE.search(nxt.text or ""):
                laugh_reacts += 1

        vibe = _classify_pair_vibe(trigger_text, reply_text, reacted_laugh=(laugh_reacts > 0))
        # 只收有明确信号的高光对：引发群友爆笑、命中显式引用、或明确走心/庆祝/互损
        quoted = bool(msg.reply_to and msg.reply_to in by_id)
        if laugh_reacts == 0 and vibe == ChatVibe.CASUAL and not quoted:
            continue
        if vibe == ChatVibe.WARM and not (_SERIOUS.search(trigger_text) and _WARM_REPLY_RE.search(reply_text)):
            continue

        score = (
            laugh_reacts * 3.0
            + (1.5 if quoted else 0.0)
            + (1.0 if 5 <= len(reply_text) <= 24 else 0.0)
            + (0.5 if 5 <= len(trigger_text) <= 28 else 0.0)
        )
        buckets[vibe].append((score, StyleExample(vibe=vibe, trigger=trigger_text, reply=reply_text)))

    results: list[StyleExample] = []
    for vibe, _ in _VIBE_SECTION_ORDER:
        ranked = sorted(buckets[vibe], key=lambda pair: pair[0], reverse=True)
        seen_reply: set[str] = set()
        picked = 0
        for _, ex in ranked:
            rn = _norm_key(ex.reply)
            if rn in seen_reply:
                continue
            seen_reply.add(rn)
            results.append(ex)
            picked += 1
            if picked >= max_per_vibe:
                break
    return results


def mine_examples_from_l0(
    l0_db_path: Path,
    workspace: MemoryWorkspace,
    *,
    is_peer_fn: Callable[[ChatMessage], bool] | None = None,
    limit: int = 8000,
    max_per_vibe: int = 8,
) -> list[StyleExample]:
    """从现有 SQLite L0 原话库一键冷启动挖掘范例并写入 workspace/STYLE_EXAMPLES.md。"""
    if not l0_db_path.is_file():
        return []
    store = L0Store(l0_db_path)
    try:
        msgs = store.recent_messages(limit=max(100, int(limit)))
    except sqlite3.Error:
        return []
    finally:
        store.close()

    mined = mine_examples_from_messages(msgs, is_peer_fn=is_peer_fn, max_per_vibe=max_per_vibe)
    if not mined:
        return []
    return upsert_style_examples(workspace, mined, max_per_vibe=max(max_per_vibe, 12))


def main() -> None:
    from whale2.config import load_settings
    from whale2.runtime.guards import PeerBotGuard

    settings = load_settings()
    ws = MemoryWorkspace(settings.workspace_dir)
    ws.ensure_initialized()
    peers = PeerBotGuard(
        settings.peer_bot_names | settings.silent_peer_bot_names,
        settings.peer_bot_ids | settings.silent_peer_bot_ids,
    )
    added = mine_examples_from_l0(
        settings.l0_db_path,
        ws,
        is_peer_fn=lambda m: peers.is_peer_bot(m.nickname, m.user_id),
    )
    print(f"[style-miner] 已从历史群聊冷启动提炼 {len(added)} 条真人接话范例 -> {ws.root / STYLE_EXAMPLES_FILENAME}")
    for item in added:
        print(f"  [{item.vibe.value}] 「{item.trigger}」 -> 「{item.reply}」")


if __name__ == "__main__":
    main()
