from __future__ import annotations

import base64
import hashlib
import re
import sqlite3
from collections.abc import Callable
from pathlib import Path

import httpx

from whale2.tools.link import is_safe_public_url

VISION_PROMPT = (
    "开头先用方括号标出图片类型（只能从 [表情包] [截图] [照片] [插画] [其他] 五选一；"
    "仅纯表情包/斗图梗图/Q版反应贴纸标 [表情包]，游戏界面/皮肤商店/聊天记录/报错弹窗/网页/实拍均标 [截图] 或 [照片]），"
    "再紧跟一句不超过 45 字的简短中文概括【画面内容 + 玩梗笑点或情绪】，不要写「这是一张图片」之类的套话。"
)

_VISION_CATEGORY_RE = re.compile(
    r"^\s*[\[【]\s*(表情包|截图|照片|插画|其他)\s*[\]】]\s*[:：\-—]?\s*"
)


def parse_vision_summary(raw: str) -> tuple[str | None, str]:
    """解析视觉摘要开头的类型标签，返回 (类型或 None, 去掉标签后的干净摘要)。"""
    text = " ".join((raw or "").split()).strip()
    if not text:
        return None, ""
    m = _VISION_CATEGORY_RE.match(text)
    if not m:
        return None, text
    return m.group(1), text[m.end() :].strip()

_MAX_IMAGE_BYTES = 6 * 1024 * 1024

# 过滤上游模型安全策略/敏感词拒答套话，防止把报错文案存进 vision_cache 或当图片摘要喂给聊天大脑
_VISION_REFUSAL_RE = re.compile(
    r"系统检测到您当前输入|存在敏感内容|无法响应您的请求|违反.*(?:安全|内容)?政策|"
    r"不符合安全(?:规范|策略)|不便(?:描述|处理|展示)|无法协助处理|"
    r"(?:cannot|can't|unable to)\s+(?:assist|process|describe|fulfill)|content\s+policy",
    re.IGNORECASE,
)


def is_vision_refusal(summary: str) -> bool:
    text = (summary or "").strip()
    return bool(text and _VISION_REFUSAL_RE.search(text))


async def _reject_unsafe_redirect(request: httpx.Request) -> None:
    """拦截图片下载过程中重定向到本机/内网地址的 SSRF。"""
    if not is_safe_public_url(str(request.url)):
        raise httpx.RequestError(f"blocked unsafe image url: {request.url}", request=request)


_VISION_SCHEMA = """
CREATE TABLE IF NOT EXISTS vision_cache (
    sha256   TEXT PRIMARY KEY,
    summary  TEXT NOT NULL,
    ts_ms    INTEGER NOT NULL
);
"""


class VisionCache:
    """
    轻量多模态看图缓存：
    - 下载图片后按内容 sha256 缓存进 SQLite，群里重复发的表情包 0 成本秒出；
    - 调 magpie 里自带视觉能力的快模型提炼「画面 + 玩梗/情绪意图」；
    - 任何网络/模型失败静默降级返回 None，绝不阻塞热路径。
    """

    def __init__(
        self,
        db_path: Path | str,
        *,
        llm_base_url: str,
        llm_api_key: str,
        vision_model: str,
        enabled: bool = True,
        timeout_seconds: float = 8.0,
    ) -> None:
        self.db_path = str(db_path)
        self.llm_base_url = llm_base_url.rstrip("/")
        self.llm_api_key = llm_api_key
        self.vision_model = vision_model
        self.enabled = enabled
        self.timeout_seconds = timeout_seconds
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._con = sqlite3.connect(self.db_path)
        self._con.execute("PRAGMA busy_timeout = 3000;")
        self._con.execute("PRAGMA temp_store = MEMORY;")
        self._init_schema()

    def _init_schema(self) -> None:
        """与 L0Store 一致：WAL 优先，网络盘/虚拟盘不可用时回退 TRUNCATE。"""
        last_error: Exception | None = None
        for journal_mode in ("WAL", "TRUNCATE"):
            try:
                self._con.execute(f"PRAGMA journal_mode = {journal_mode};")
                self._con.executescript(_VISION_SCHEMA)
                self._con.commit()
                row = self._con.execute(
                    "SELECT COUNT(*) FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'vision_cache'"
                ).fetchone()
                if row and int(row[0]) == 1:
                    return
            except sqlite3.Error as exc:
                last_error = exc
                self._con.rollback()
        raise RuntimeError(f"vision_cache 初始化失败: {self.db_path}") from last_error

    def close(self) -> None:
        self._con.close()

    def get_cached(self, sha256_hex: str) -> str | None:
        row = self._con.execute(
            "SELECT summary FROM vision_cache WHERE sha256 = ?", (sha256_hex,)
        ).fetchone()
        return str(row[0]) if row else None

    def put_cached(self, sha256_hex: str, summary: str, ts_ms: int) -> None:
        with self._con:
            self._con.execute(
                "INSERT OR REPLACE INTO vision_cache (sha256, summary, ts_ms) VALUES (?, ?, ?)",
                (sha256_hex, summary, ts_ms),
            )

    async def describe_url(
        self,
        image_url: str,
        *,
        ts_ms: int,
        on_described: Callable[[bytes, str, str, str], None] | None = None,
    ) -> str | None:
        if not self.enabled or not image_url.startswith(("http://", "https://")):
            return None
        # 防 SSRF：群图片 URL 来自外部消息，本机/内网地址一律不下载
        if not is_safe_public_url(image_url):
            return None
        try:
            # 客户端 1：下载群图片（外部网络，限制单图 ≤6 MB 且每跳校验防重定向 SSRF）
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout_seconds),
                follow_redirects=True,
                event_hooks={"request": [_reject_unsafe_redirect]},
            ) as download_client:
                async with download_client.stream("GET", image_url) as img_resp:
                    img_resp.raise_for_status()
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in img_resp.aiter_bytes():
                        total += len(chunk)
                        if total > _MAX_IMAGE_BYTES:
                            return None
                        chunks.append(chunk)
                    raw_bytes = b"".join(chunks)
                    if not raw_bytes:
                        return None
                    mime = img_resp.headers.get("content-type", "image/jpeg").split(";")[0].strip()

            digest = hashlib.sha256(raw_bytes).hexdigest()
            cached = self.get_cached(digest)
            if cached and not is_vision_refusal(cached):
                if on_described is not None:
                    try:
                        on_described(raw_bytes, mime, digest, cached)
                    except Exception:
                        pass
                _, clean_cached = parse_vision_summary(cached)
                return clean_cached or cached

            b64 = base64.b64encode(raw_bytes).decode("ascii")
            payload = {
                "model": self.vision_model,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": VISION_PROMPT},
                            {
                                "type": "image_url",
                                "image_url": {"url": f"data:{mime};base64,{b64}"},
                            },
                        ],
                    }
                ],
                "max_tokens": 120,
                "temperature": 0.2,
                "thinking": {"type": "disabled"},
            }
            # 客户端 2：调本机 magpie；trust_env=False 防止系统代理把 127.0.0.1 请求转偏
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout_seconds),
                trust_env=False,
            ) as llm_client:
                llm_resp = await llm_client.post(
                    f"{self.llm_base_url}/chat/completions",
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {self.llm_api_key}",
                        "Content-Type": "application/json",
                    },
                )
                llm_resp.raise_for_status()
                summary = (
                    llm_resp.json()["choices"][0]["message"].get("content") or ""
                ).strip()
                if summary and not is_vision_refusal(summary):
                    stored_summary = summary[:110]
                    self.put_cached(digest, stored_summary, ts_ms)
                    if on_described is not None:
                        try:
                            on_described(raw_bytes, mime, digest, stored_summary)
                        except Exception:
                            pass
                    _, clean_summary = parse_vision_summary(stored_summary)
                    return (clean_summary or stored_summary)[:100]
        except Exception:
            return None
        return None
