from __future__ import annotations

import gzip
import html
import ipaddress
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from pathlib import Path
from typing import Callable

_URL_RE = re.compile(r"https?://[^\s<>\"'（）【】「」《》，。；：！？、]+", re.IGNORECASE)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_SPACE_RE = re.compile(r"\s+")
_TRAILING_CHARS = ".,;:!?)]}，。；：！？）》」】'\""
_LOCAL_HOSTS = {"localhost", "0.0.0.0", "::1"}


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """拦截跳转到本机/内网地址的 HTTP 301/302 重定向，防止重定向型 SSRF。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        target = urllib.parse.urljoin(req.full_url, newurl)
        if not is_safe_public_url(target):
            raise urllib.error.URLError(f"blocked unsafe redirect: {target}")
        return super().redirect_request(req, fp, code, msg, headers, target)


_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    _SafeRedirectHandler(),
)

_LINK_SCHEMA = """
CREATE TABLE IF NOT EXISTS link_cache (
    url     TEXT PRIMARY KEY,
    summary TEXT NOT NULL,
    ts_ms   INTEGER NOT NULL
);
"""


def extract_first_url(text: str) -> str | None:
    """提取正文里第一个 HTTP(S) 链接，去掉尾部中英文标点。"""
    if not text:
        return None
    match = _URL_RE.search(text)
    if not match:
        return None
    url = match.group(0).rstrip(_TRAILING_CHARS)
    return url or None


def _normalize_url(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))


def _host_is_public(host: str) -> bool:
    host = (host or "").strip().lower().strip("[]")
    if not host or host in _LOCAL_HOSTS or host.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # 域名只做字面校验，不做 DNS 解析（避免解析型 SSRF 与额外延迟）
        return True
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def is_safe_public_url(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    return _host_is_public(parts.hostname or "")


def _extract_title(html_text: str, *, max_chars: int = 120) -> str:
    match = _TITLE_RE.search(html_text or "")
    if not match:
        return ""
    title = html.unescape(match.group(1))
    return _SPACE_RE.sub(" ", title).strip()[:max_chars]


def _decompress_body(raw: bytes, content_encoding: str, *, max_out_bytes: int) -> bytes:
    """兼容强制下发 gzip/deflate 的站点（如 B 站），并限制解压后体积防炸弹。"""
    enc = (content_encoding or "").strip().lower()
    if "gzip" in enc:
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
        return decompressor.decompress(raw, max_out_bytes)
    if "deflate" in enc:
        try:
            decompressor = zlib.decompressobj(zlib.MAX_WBITS)
            return decompressor.decompress(raw, max_out_bytes)
        except zlib.error:
            decompressor = zlib.decompressobj(-zlib.MAX_WBITS)
            return decompressor.decompress(raw, max_out_bytes)
    if raw[:2] == b"\x1f\x8b":
        # 兜底：部分站点漏标 header 但实际仍发 gzip 流
        return gzip.decompress(raw)[:max_out_bytes]
    return raw


def fetch_html(url: str, *, timeout: float = 3.0, max_bytes: int = 256 * 1024) -> str | None:
    """限时抓取网页 HTML（最多 256 KB，自动解 gzip/deflate），任何异常静默降级 None。"""
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.8",
            "Accept-Encoding": "gzip, deflate",
        },
    )
    try:
        with _OPENER.open(request, timeout=timeout) as resp:
            content_type = (resp.headers.get_content_type() or "").lower()
            if content_type and "html" not in content_type and "text" not in content_type:
                return None
            raw = resp.read(max_bytes)
            body = _decompress_body(
                raw,
                resp.headers.get("Content-Encoding") or "",
                max_out_bytes=max_bytes * 4,
            )
            charset = resp.headers.get_content_charset() or "utf-8"
        return body.decode(charset, errors="replace")
    except Exception:
        return None


class LinkSummaryCache:
    """复用 v2_l0.db 的链接标题缓存：成功长缓、失败短缓（默认 10 分钟），避免永久锁死坏结果。"""

    def __init__(
        self,
        db_path: Path | str,
        *,
        timeout: float = 3.0,
        max_bytes: int = 256 * 1024,
        negative_ttl_seconds: float = 600.0,
        fetcher: Callable[[str], str | None] | None = None,
    ) -> None:
        self.db_path = str(db_path)
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.negative_ttl_seconds = max(0.0, float(negative_ttl_seconds))
        self._fetcher = fetcher or (
            lambda url: fetch_html(url, timeout=self.timeout, max_bytes=self.max_bytes)
        )
        self._lock = threading.Lock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._con = self._open()

    def _open(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path, check_same_thread=False)
        con.execute("PRAGMA busy_timeout = 3000;")
        con.execute("PRAGMA temp_store = MEMORY;")
        last_error: Exception | None = None
        for journal_mode in ("WAL", "TRUNCATE"):
            try:
                con.execute(f"PRAGMA journal_mode = {journal_mode};")
                con.executescript(_LINK_SCHEMA)
                con.commit()
                row = con.execute(
                    "SELECT COUNT(*) FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'link_cache'"
                ).fetchone()
                if row and int(row[0]) == 1:
                    return con
            except sqlite3.Error as exc:
                last_error = exc
                con.rollback()
        con.close()
        raise RuntimeError(f"link_cache 初始化失败: {self.db_path}") from last_error

    def close(self) -> None:
        self._con.close()

    def _get_cached(self, url: str, *, now_ms: int | None = None) -> str | None:
        with self._lock:
            row = self._con.execute(
                "SELECT summary, ts_ms FROM link_cache WHERE url = ?", (url,)
            ).fetchone()
        if not row:
            return None
        summary = str(row[0])
        ts_ms = int(row[1])
        if summary == "":
            cur_ms = int(time.time() * 1000) if now_ms is None else now_ms
            if (cur_ms - ts_ms) >= int(self.negative_ttl_seconds * 1000):
                return None
        return summary

    def _save(self, url: str, summary: str) -> None:
        with self._lock, self._con:
            self._con.execute(
                "INSERT OR REPLACE INTO link_cache(url, summary, ts_ms) VALUES (?, ?, ?)",
                (url, summary, int(time.time() * 1000)),
            )

    def summary_for(self, url: str) -> str | None:
        if not url:
            return None
        normalized = _normalize_url(url)
        if not is_safe_public_url(normalized):
            return None
        cached = self._get_cached(normalized)
        if cached is not None:
            return cached or None
        page = self._fetcher(normalized)
        title = _extract_title(page) if page else ""
        self._save(normalized, title)
        return title or None

    def summary_for_text(self, text: str) -> str | None:
        url = extract_first_url(text)
        return self.summary_for(url) if url else None
