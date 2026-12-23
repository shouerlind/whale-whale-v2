from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlparse

import httpx

_RETRYABLE_STATUS = {429, 500, 502, 503, 504}
_THINK_BLOCK_RE = re.compile(r"<(?:think|thought)\b[^>]*>.*?</(?:think|thought)>", re.IGNORECASE | re.DOTALL)
_ORPHAN_THINK_CLOSE_RE = re.compile(r"</(?:think|thought)>", re.IGNORECASE)
_UNCLOSED_THINK_OPEN_RE = re.compile(r"<(?:think|thought)\b[^>]*>.*$", re.IGNORECASE | re.DOTALL)


def strip_thinking_tags(text: str) -> str:
    """剥离模型思考链残余标签（含完整 <think>...</think>、网关省略左标签的孤立 </think> 及未闭合尾段）。"""
    s = (text or "").strip()
    if not s:
        return ""
    s = _THINK_BLOCK_RE.sub("", s)
    # 实测部分上游网关会吞掉左标签 <think>，直接输出「思考草稿</think>正式回复」
    close_matches = list(_ORPHAN_THINK_CLOSE_RE.finditer(s))
    if close_matches:
        after = s[close_matches[-1].end() :].strip()
        s = after if after else s[: close_matches[0].start()].strip()
    s = _UNCLOSED_THINK_OPEN_RE.sub("", s)
    return s.strip()


@dataclass
class LLMResponse:
    content: str
    latency_ms: int
    model: str
    usage: dict[str, Any]
    finish_reason: str = ""


class LLMClient(Protocol):
    async def chat(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        temperature: float = 0.7,
        max_tokens: int = 256,
        disable_thinking: bool = True,
        json_mode: bool = False,
    ) -> LLMResponse: ...


def _repair_common_json_glitches(candidate: str) -> str:
    """
    修补实测中 WorkBuddy/DeepSeek 偶发的 JSON 畸形毛刺（仅在标准 json.loads 失败后触发）：
    1. 逗号后残留多余引号/空键（如 `,", "angle":`、`,": ""`、`,":""`）；
    2. 布尔/数字/null 后多出尾引号（如 `false","confidence":`）；
    3. 键名漏左引号或夹杂星号/中文杂字（如 `,confidence":`、`,*"angle":`、`,情绪"angle":`）；
    4. 长 JSON 行间漏逗号、字符串内裸换行、尾随逗号，以及截断未闭合括号补全。
    """
    text = candidate.replace("\ufffd", "").strip()
    # 1. 清理逗号后夹杂多余引号再接逗号的残片（如 `",", "angle":` -> `,"angle":`）
    text = re.sub(r',\s*"\s*,\s*(?="?[A-Za-z_])', ",", text)
    # 2. 删除逗号后漏键名的空键值残片（如 `,": ""` / `,:""`）
    text = re.sub(r',\s*"?\s*:\s*""(?=\s*[,}])', "", text)
    # 3. 去掉布尔/null/数字裸字面量后面误粘的孤立引号（如 `false","confidence":`）
    # 必须限定在 `: / , / [` 之后，绝不能误删 `"user_id": "1000000001",` 这类纯数字字符串的正常右引号
    text = re.sub(
        r'([:\[,]\s*)(true|false|null|-?\d+(?:\.\d+)?)"(\s*[,}\]])',
        r"\1\2\3",
        text,
    )
    # 4. 修补键名缺左引号或前面混入星号/少量中文杂字（排除 ASCII 字母防吞键名）
    text = re.sub(
        r'([,{]\s*)(?:[^\s"{}\[\],:A-Za-z0-9_]{1,6})?"?([A-Za-z_][A-Za-z0-9_]*)"?\s*:',
        r'\1"\2":',
        text,
    )
    # 5. 字符串状态感知扫描：转义字符串内裸换行、在字符串外修补行间漏逗号与未闭合截断
    text = _repair_json_newlines_and_delimiters(text)
    # 6. 去除对象/数组末尾多余尾随逗号
    text = re.sub(r",(\s*[}\]])", r"\1", text)
    return text


def _repair_json_newlines_and_delimiters(text: str) -> str:
    """按 JSON 字符串引号状态精确修补：转义串内裸换行、补齐行间漏逗号、自动闭合截断结构。"""
    out: list[str] = []
    stack: list[str] = []
    in_str = False
    escaped = False
    n = len(text)
    i = 0

    while i < n:
        ch = text[i]
        if in_str:
            if escaped:
                out.append(ch)
                escaped = False
            elif ch == "\\":
                out.append(ch)
                escaped = True
            elif ch == '"':
                # 若引号后紧跟的不是合法 JSON 分隔符（, } ] : 换行/回车），说明是字符串值内误写了未转义英文双引号
                k = i + 1
                while k < n and text[k] in (" ", "\t"):
                    k += 1
                is_inner_quote = False
                if k < n:
                    nxt = text[k]
                    if nxt not in (",", "}", "]", ":", "\n", "\r", '"'):
                        is_inner_quote = True
                    elif nxt == '"' and k + 1 < n and text[k + 1] in (",", "}", "]", "\n", "\r"):
                        is_inner_quote = True
                if is_inner_quote:
                    out.append('\\"')
                else:
                    out.append(ch)
                    in_str = False
            elif ch in ("\n", "\r"):
                # 模型偶尔在字符串值里直接换行（Unterminated string），转为合法空格
                if ch == "\r" and i + 1 < n and text[i + 1] == "\n":
                    i += 1
                out.append(" ")
            else:
                out.append(ch)
            i += 1
            continue

        # 字符串外部
        if ch == '"':
            # 若前一个有效非空白字符是值结束符（" } ] 或数字/字母），说明此处漏了逗号
            j = len(out) - 1
            saw_newline = False
            while j >= 0 and out[j] in (" ", "\t", "\n", "\r"):
                if out[j] in ("\n", "\r"):
                    saw_newline = True
                j -= 1
            if saw_newline and j >= 0 and (out[j] in ('"', "}", "]") or out[j].isalnum()):
                out.insert(j + 1, ",")
            out.append(ch)
            in_str = True
            i += 1
            continue

        if ch in ("{", "["):
            j = len(out) - 1
            saw_newline = False
            while j >= 0 and out[j] in (" ", "\t", "\n", "\r"):
                if out[j] in ("\n", "\r"):
                    saw_newline = True
                j -= 1
            if saw_newline and j >= 0 and (out[j] in ('"', "}", "]") or out[j].isalnum()):
                out.insert(j + 1, ",")
            stack.append("}" if ch == "{" else "]")
            out.append(ch)
        elif ch in ("}", "]"):
            # 若内部对象/数组少写了闭合括号（如 `{"term": "x" ]`），先自动补齐内层闭合符
            while stack and stack[-1] != ch:
                if ch in stack:
                    out.append(stack.pop())
                else:
                    break
            if stack and stack[-1] == ch:
                stack.pop()
            out.append(ch)
        else:
            out.append(ch)
        i += 1

    if in_str:
        # 截断在字符串中间时补齐结束引号
        if escaped:
            out.pop()
        out.append('"')

    repaired = "".join(out)
    if stack:
        # 截断在末尾时：
        # - 若截断在未写完的键名一半（如 `,"loo` -> `,"loo"`，尚未出现冒号），剥离该残键后闭合；
        # - 若已出现冒号但缺值（如 `"people_updates":`），不静默吞掉字段，保留为解析失败触发重试。
        if in_str and stack[-1] == "}":
            repaired = re.sub(r',\s*"[^"]*"\s*$', "", repaired)
        repaired = re.sub(r"[,:\s]+$", "", repaired)
        repaired += "".join(reversed(stack))
    return repaired


def _loads_with_repair(candidate: str) -> dict[str, Any]:
    try:
        loaded = json.loads(candidate)
    except json.JSONDecodeError:
        repaired = _repair_common_json_glitches(candidate)
        loaded = json.loads(repaired)
    if not isinstance(loaded, dict):
        raise ValueError("LLM JSON root must be an object")
    return loaded


def extract_json_object(raw: str) -> dict[str, Any]:
    """容错提取模型返回的 JSON 对象（兼容 markdown 代码块、前后夹杂文字、截断与常见语法毛刺）。"""
    text = raw.strip()
    if not text:
        raise ValueError("empty LLM response")

    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S)
    if fenced:
        return _loads_with_repair(fenced.group(1))

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            return _loads_with_repair(text[start : end + 1])
        except Exception as first_exc:
            # 兜底处理开头出现重复损坏花括号与乱码字（如 `{\n忒{\n  "new_jargon": ...`）
            alt_pos = text.find("{", start + 1)
            while alt_pos != -1 and alt_pos < min(end, start + 80):
                try:
                    return _loads_with_repair(text[alt_pos : end + 1])
                except Exception:
                    alt_pos = text.find("{", alt_pos + 1)
            if end < len(text) - 1:
                return _loads_with_repair(text[start:])
            raise first_exc
    if start != -1:
        # 截断输出只有左花括号没有右花括号时，也走容错闭合提取
        return _loads_with_repair(text[start:])

    return _loads_with_repair(text)


def _is_loopback_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").strip().lower()
    except Exception:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


class _TimeoutBoundLLM:
    """共享底层连接池的超时覆盖包装器（供睡眠期长耗时整理复用，不额外占用连接池）。"""

    def __init__(self, parent: OpenAICompatClient, timeout_seconds: float) -> None:
        self._parent = parent
        self.timeout_seconds = float(timeout_seconds)

    async def chat(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        temperature: float = 0.7,
        max_tokens: int = 256,
        disable_thinking: bool = True,
        json_mode: bool = False,
    ) -> LLMResponse:
        return await self._parent.chat(
            messages,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            disable_thinking=disable_thinking,
            json_mode=json_mode,
            timeout_seconds=self.timeout_seconds,
        )


class OpenAICompatClient:
    """兼容 OpenAI Chat Completions 协议的异步客户端（适配 magpie / WorkBuddy 等代理）。"""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        default_model: str,
        timeout_seconds: float = 15.0,
        max_retries: int = 2,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.default_model = default_model
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds),
            trust_env=not _is_loopback_url(self.base_url),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
        )

    def with_timeout(self, timeout_seconds: float) -> _TimeoutBoundLLM:
        """返回共享连接池但使用独立超时的视图（例如睡眠整理 90 秒、热路径保持 20 秒）。"""
        return _TimeoutBoundLLM(self, timeout_seconds)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def chat(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        temperature: float = 0.7,
        max_tokens: int = 256,
        disable_thinking: bool = True,
        json_mode: bool = False,
        timeout_seconds: float | None = None,
    ) -> LLMResponse:
        chosen_model = model or self.default_model
        payload: dict[str, Any] = {
            "model": chosen_model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if disable_thinking:
            payload["thinking"] = {"type": "disabled"}
        # 注意：实测 WorkBuddy/magpie 上游开启 response_format=json_object 会导致采样乱码与死循环超时，
        # 因此一律不发 response_format，统一依赖提示词约束 + extract_json_object 容错解析。
        _ = json_mode

        req_timeout = httpx.Timeout(timeout_seconds) if timeout_seconds is not None else None
        last_err: Exception | None = None
        for attempt in range(self.max_retries + 1):
            t0 = time.perf_counter()
            try:
                post_kwargs: dict[str, Any] = {"json": payload}
                if req_timeout is not None:
                    post_kwargs["timeout"] = req_timeout
                resp = await self._client.post(f"{self.base_url}/chat/completions", **post_kwargs)
                if resp.status_code in _RETRYABLE_STATUS and attempt < self.max_retries:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                resp.raise_for_status()
                data = resp.json()
                latency_ms = int((time.perf_counter() - t0) * 1000)
                choice = data["choices"][0]
                content = strip_thinking_tags(choice.get("message", {}).get("content") or "")
                finish_reason = str(choice.get("finish_reason") or "")
                return LLMResponse(
                    content=content,
                    latency_ms=latency_ms,
                    model=chosen_model,
                    usage=data.get("usage") or {},
                    finish_reason=finish_reason,
                )
            except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError) as exc:
                last_err = exc
                if attempt < self.max_retries:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                raise
        assert last_err is not None
        raise last_err
