from __future__ import annotations

import asyncio
import html
import re
import time
from dataclasses import dataclass
from typing import Callable
from urllib.parse import quote

import httpx

from whale2.legacy_db import ChatMessage
from whale2.memory.store import L0Store, tokenize_for_fts
from whale2.memory.workspace import MemoryWorkspace, _jargon_key_matches

_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")
_BAIDU_GENERIC_RE = re.compile(r"百度百科是一部内容开放|百度百科是.*网络百科全书", re.IGNORECASE)
_ACTIVATION_KEY_RE = re.compile(r"^[A-Z0-9]{4,}(?:-[A-Z0-9]{4,}){2,}$")
_URL_RE = re.compile(r"^https?://", re.IGNORECASE)
_QUERY_FILLER_TOKENS = {
    "是什么", "是啥", "什么意思", "啥意思", "口碑", "评价", "玩法", "玩法评价",
    "分类标准", "支持", "介绍", "含义", "缩写", "意思", "怎么用", "工具",
}
_GENERIC_PERSON_BIO_RE = re.compile(
    r"是(?:日本|中国|美国|韩国|英国|法国|香港|台湾)?(?:女|男)?(?:演员|歌手|模特|声优|作家|导演|主持人|政治家|企业家|运动员|艺人)"
)


def _is_junk_lookup_query(term: str) -> bool:
    """拦截明显无意义的查询（激活码/序列号、网址、纯符号或超长整句）。"""
    cleaned = (term or "").strip()
    if not cleaned or len(cleaned) > 32:
        return True
    if _URL_RE.match(cleaned):
        return True
    if _ACTIVATION_KEY_RE.match(cleaned.upper()):
        return True
    if not re.search(r"[\u4e00-\u9fffA-Za-z0-9]", cleaned):
        return True
    return False


def _extract_web_candidates(term: str) -> list[str]:
    """
    为外部百科生成候选词条：
    - 优先查清洗后的核心词；若 Planner 误拼了多词长短语（如「极限竞速 地平线5 口碑 玩法评价」），
      自动提取去除问答修饰词后的核心词条兜底，显著提高百科命中率。
    """
    raw = _SPACE_RE.sub(" ", (term or "").strip())
    if not raw:
        return []
    candidates: list[str] = [raw]
    tokens = [tok for tok in raw.split(" ") if tok and tok not in _QUERY_FILLER_TOKENS]
    if len(tokens) >= 2:
        joined = " ".join(tokens[:2])
        if joined not in candidates:
            candidates.append(joined)
        compact = "".join(tokens[:2])
        if compact not in candidates and not compact.isascii():
            candidates.append(compact)
    if tokens and tokens[0] not in candidates and len(tokens[0]) >= 2:
        candidates.append(tokens[0])
    return candidates[:3]


def _should_persist_web_jargon(term: str, summary: str) -> bool:
    """决定联网百科摘要是否值得写入群内 JARGON.md：跳过通用娱乐/历史人物传记，避免污染词典。"""
    clean_term = (term or "").strip()
    clean_summary = (summary or "").strip()
    if not clean_term or not clean_summary or " " in clean_term:
        return False
    if _GENERIC_PERSON_BIO_RE.search(clean_summary[:60]):
        return False
    return True


@dataclass
class LookupResult:
    query: str
    source: str  # jargon | l0_history | web | none
    summary: str
    found: bool


class LookupService:
    """
    三阶免费免 Key 查梗与翻旧账工具：
    1. 先查本地 JARGON.md 词典（0 ms）
    2. 再查 L0 原话 SQLite FTS5（几毫秒，找群里以前怎么聊这个词或谁提过）
    3. 最后可选免费联网快查（中文维基 / 萌娘百科 / 百度百科公开摘要），
       带 6 小时内存负缓存与单次总超时，避免生僻词反复超时拖慢回复。
    """

    def __init__(
        self,
        workspace: MemoryWorkspace,
        l0_store: L0Store | None = None,
        *,
        web_enabled: bool = True,
        web_timeout_seconds: float = 3.5,
        negative_ttl_seconds: float = 6 * 3600.0,
        clock: Callable[[], float] | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
        is_peer: Callable[[str, str], bool] | None = None,
    ) -> None:
        self.workspace = workspace
        self.l0_store = l0_store
        self.web_enabled = web_enabled
        self.web_timeout_seconds = web_timeout_seconds
        self.negative_ttl_seconds = negative_ttl_seconds
        self._clock = clock or time.monotonic
        self._http_transport = http_transport
        self._is_peer = is_peer
        self._negative_cache: dict[str, float] = {}

    def _is_human(self, m: ChatMessage) -> bool:
        return not m.is_self and not (self._is_peer and self._is_peer(m.nickname, m.user_id))

    def _history(
        self, term: str, before_ts_ms: int | None, *, exact_only: bool = False, speaker: str | None = None,
    ) -> list[ChatMessage]:
        """FTS 负责召回，再按完整词、双字覆盖率和发言人筛选，避免一个重合词就算命中。"""
        if self.l0_store is None:
            return []
        tokens = set(tokenize_for_fts(term).split())
        exact, related = [], []
        seen: set[str] = set()
        for hit in self.l0_store.search(term, before_ts_ms=before_ts_ms, user_id=speaker, limit=24):
            m = hit.to_message()
            if not self._is_human(m):
                continue
            body = f"{m.text} {m.media_summary or ''}".strip().lower()
            if not body or body in seen:
                continue
            seen.add(body)
            if _jargon_key_matches(term.lower(), body):
                exact.append(m)
            elif not exact_only and len(tokens) >= 3:
                overlap = tokens.intersection(tokenize_for_fts(body).split())
                if len(overlap) >= len(tokens) * 0.75:
                    related.append(m)
        return (exact or related)[:5]

    def _exchange(self, msg: ChatMessage, before_ts_ms: int | None) -> str:
        """优先保留群友明确引用的接话，拒绝把时间相邻的另一条话题拼进来。"""
        line = f"{msg.time_str[:10]} {msg.rendered[:120]}"
        if self.l0_store is not None:
            for reply in self.l0_store.replies_to(msg.msg_id):
                if before_ts_ms is not None and reply.ts_ms >= before_ts_ms:
                    continue
                if self._is_human(reply) and reply.user_id != msg.user_id:
                    return f"{line} → {reply.rendered[:90]}"
        return line

    def group_example(self, term: str, *, before_ts_ms: int, speaker: str) -> str:
        hits = self._history(term, before_ts_ms, exact_only=True)
        if not hits:
            return ""
        best = max(hits, key=lambda m: (m.user_id == speaker, m.ts_ms))
        return self._exchange(best, before_ts_ms)

    def _negative_hit(self, term: str) -> bool:
        key = term.lower()
        cached_at = self._negative_cache.get(key)
        if cached_at is None:
            return False
        if self._clock() - cached_at >= self.negative_ttl_seconds:
            self._negative_cache.pop(key, None)
            return False
        return True

    def _remember_negative(self, term: str) -> None:
        self._negative_cache[term.lower()] = self._clock()

    async def lookup(
        self,
        query: str,
        *,
        before_ts_ms: int | None = None,
        prefer_history: bool = False,
        speaker: str | None = None,
    ) -> LookupResult:
        term = query.strip()
        if _is_junk_lookup_query(term):
            return LookupResult(query=query, source="none", summary="", found=False)

        # 1. 本地黑话词典优先（含多词查询拆出的核心词）
        if speaker:
            prefer_history = True
        jargon = {} if speaker else self.workspace.load_jargon(confirmed_only=True)
        definition = None
        for cand in _extract_web_candidates(term):
            definition = jargon.get(cand.lower())
            if definition:
                if not prefer_history:
                    return LookupResult(query=cand, source="jargon", summary=definition, found=True)
                break

        # 2. 群内记忆优先。仅有单人随口一提时，仍允许查询外部百科。
        l0_hits = self._history(term, before_ts_ms, exact_only=not prefer_history, speaker=speaker)
        daily_hits = [] if speaker else self.workspace.search_daily(term, max_days=14, max_hits=3)
        local = []
        if definition:
            local.append(definition)
        if daily_hits:
            local.append("近期群聊大事记：\n" + "\n".join(daily_hits))
        if l0_hits:
            lines = [self._exchange(m, before_ts_ms) for m in sorted(l0_hits, key=lambda m: m.ts_ms)]
            local.append("群里历史原话：\n" + "\n".join(lines))
        source = "l0_history" if l0_hits else ("daily_log" if daily_hits else "jargon")
        history = LookupResult(term, source, "\n\n".join(local), True) if local else None
        shared_usage = len({m.user_id for m in l0_hits}) >= 2
        if history and (prefer_history or shared_usage or daily_hits):
            return history

        # 3. 未知的外部词才查百科。明确翻群内历史的请求始终留在本地。
        if self.web_enabled and not prefer_history and not self._negative_hit(term):
            web_term = term
            web_summary: str | None = None
            web_started = self._clock()
            for cand in _extract_web_candidates(term):
                if (self._clock() - web_started) >= max(0.2, self.web_timeout_seconds - 0.15):
                    break
                web_summary = await self._free_web_summary(cand)
                if web_summary:
                    web_term = cand
                    break
            if web_summary:
                self._negative_cache.pop(term.lower(), None)
                if _should_persist_web_jargon(web_term, web_summary):
                    self.workspace.upsert_jargon(web_term, web_summary, source="后台查梗")
                return LookupResult(
                    query=web_term,
                    source="web",
                    summary=f"{web_term}：{web_summary}",
                    found=True,
                )
            self._remember_negative(term)

        if history:
            return history

        if self.web_enabled and not prefer_history and self._negative_hit(term):
            return LookupResult(
                query=term,
                source="none",
                summary="最近查过但没有结果（已短时缓存，先不重复联网）",
                found=False,
            )

        return LookupResult(
            query=term,
            source="none",
            summary="未查到明确释义（保持自然，不要连环追问「这是什么」）",
            found=False,
        )

    async def _free_web_summary(self, term: str) -> str | None:
        """零 API Key 轻量查公开百科摘要（中文维基 → 萌娘百科 → 百度百科兜底）。"""
        headers = {"User-Agent": "WhaleWhale2/0.1 (personal-companion-research)"}
        # 严格控制三源总预算不超过 web_timeout_seconds；前面源快失败时余量留给后面源
        started = self._clock()
        min_slice = max(0.1, self.web_timeout_seconds / 3.0)
        fetchers = (
            self._wiki_summary,
            self._moegirl_summary,
            self._baidu_baike_summary,
        )
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(self.web_timeout_seconds),
            follow_redirects=True,
            headers=headers,
            trust_env=False,
            transport=self._http_transport,
        ) as client:
            for idx, fetcher in enumerate(fetchers):
                remaining = self.web_timeout_seconds - (self._clock() - started)
                if remaining <= 0.05:
                    break
                # 最后一个源吃光剩余预算；前面的源最多占剩余时间的均分/单源份额
                left_sources = len(fetchers) - idx
                budget = remaining if left_sources == 1 else min(min_slice, remaining)
                try:
                    result = await asyncio.wait_for(
                        fetcher(client, term), timeout=max(0.1, budget)
                    )
                except Exception:
                    result = None
                if result:
                    return result
        return None

    async def _wiki_summary(self, client: httpx.AsyncClient, term: str) -> str | None:
        url = f"https://zh.wikipedia.org/api/rest_v1/page/summary/{quote(term)}"
        resp = await client.get(url)
        if resp.status_code != 200:
            return None
        extract = (resp.json().get("extract") or "").strip()
        return extract[:180] if extract else None

    async def _moegirl_summary(self, client: httpx.AsyncClient, term: str) -> str | None:
        url = (
            "https://zh.moegirl.org.cn/api.php"
            f"?action=query&prop=extracts&exintro=1&explaintext=1&format=json&titles={quote(term)}"
        )
        resp = await client.get(url)
        if resp.status_code != 200:
            return None
        pages = resp.json().get("query", {}).get("pages", {})
        for page in pages.values():
            extract = (page.get("extract") or "").strip()
            if extract:
                cleaned = _TAG_RE.sub("", html.unescape(extract)).replace("\n", " ").strip()
                if cleaned:
                    return _SPACE_RE.sub(" ", cleaned)[:180]
        return None

    async def _baidu_baike_summary(
        self, client: httpx.AsyncClient, term: str
    ) -> str | None:
        """百度百科公开词条页：只读前 128 KB，提取 meta description 纯文本。"""
        url = f"https://baike.baidu.com/item/{quote(term)}"
        baidu_headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            )
        }
        async with client.stream("GET", url, headers=baidu_headers) as resp:
            if resp.status_code != 200:
                return None
            chunks: list[bytes] = []
            size = 0
            async for chunk in resp.aiter_bytes():
                chunks.append(chunk)
                size += len(chunk)
                if size >= 128 * 1024:
                    break
            raw = b"".join(chunks)[: 128 * 1024]
            encoding = resp.encoding or "utf-8"
        page = raw.decode(encoding, errors="replace")
        description = ""
        for tag in re.findall(r"<meta\b[^>]*>", page, re.IGNORECASE):
            if not re.search(r'name\s*=\s*["\']description["\']', tag, re.IGNORECASE):
                continue
            match = re.search(
                r'content\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', tag, re.IGNORECASE | re.DOTALL
            )
            if match:
                description = html.unescape(match.group(1) if match.group(1) is not None else match.group(2))
                break
        cleaned = _SPACE_RE.sub(" ", _TAG_RE.sub("", description)).strip()
        if not cleaned or len(cleaned) < 4:
            return None
        if _BAIDU_GENERIC_RE.search(cleaned):
            return None
        return cleaned[:180]
