from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, time as clock_time, timedelta, timezone
from pathlib import Path
from typing import Callable

import httpx

CST = timezone(timedelta(hours=8))
DEFAULT_BASE_URL = "https://breezeblue.ai"
DAILY_RESET_TIME = clock_time(8, 0)  # 北京 08:00（UTC 00:00）结算日界

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


@dataclass
class BreezeCheckinResult:
    """一次签到尝试的结构化结果（供运行时日志与命令行共用）。"""

    configured: bool = False
    checked: bool = False
    claimed: bool = False
    issued: float = 0.0
    error_kind: str | None = None
    message: str = ""


def normalize_breeze_cookie(raw: str) -> str:
    """
    把 cookie 文件内容规范化为可放进 Cookie 请求头的形式：

    - 容忍 BOM、CRLF/多行粘贴、外层引号与 ``Cookie:`` 前缀；
    - 已包含 ``breeze_blue_session=`` 的完整 Cookie 串原样保留；
    - 其他已是 ``name=value`` 形式的 Cookie 串原样保留；
    - 只有裸 session 值时自动补 ``breeze_blue_session=`` 前缀。
    """
    text = (raw or "").lstrip("\ufeff").strip()
    if not text:
        return ""
    # 多行粘贴只取第一行，避免把说明文字一起塞进 Cookie 头
    text = text.splitlines()[0].strip()
    text = text.strip("\"'")
    if text.lower().startswith("cookie:"):
        text = text[7:].strip()
    if not text:
        return ""
    if "breeze_blue_session=" in text.lower():
        return text
    if "=" in text:
        return text
    return f"breeze_blue_session={text}"


class BreezeCheckinClient:
    """
    极薄 BreezeBlue 每日积分自动签到客户端（纯 HTTP，无浏览器、无本地模型）：

    - 复用 1.0 的 Cookie 文件（默认 ``%LOCALAPPDATA%\\WhaleWhale\\breeze.cookie``）；
    - 北京 08:00 前不请求接口，避免在结算窗口打无效请求；
    - 先查 ``/api/credits/summary``，未领取才 POST ``/api/credits/daily-claim``；
    - 401/403 归类为 ``cookie_expired``，任何异常都不上抛拖崩主进程；
    - 全程 ``trust_env=False`` 直连，避免本机系统代理干扰。
    """

    def __init__(
        self,
        cookie_path: Path | str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: float = 15.0,
        now_fn: Callable[[], datetime] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.cookie_path = Path(cookie_path)
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._now_fn = now_fn
        self._transport = transport

    def _read_cookie(self) -> str:
        try:
            return self.cookie_path.read_text(encoding="utf-8", errors="ignore").strip()
        except (OSError, ValueError):
            return ""

    def _now(self) -> datetime:
        moment = self._now_fn() if self._now_fn is not None else datetime.now(tz=CST)
        if moment.tzinfo is None:
            return moment.replace(tzinfo=CST)
        return moment.astimezone(CST)

    @staticmethod
    def _cookie_expired() -> BreezeCheckinResult:
        return BreezeCheckinResult(
            configured=True,
            checked=True,
            error_kind="cookie_expired",
            message="BreezeBlue Cookie 已失效（401/403），请重新登录后更新 breeze.cookie",
        )

    @staticmethod
    def _bad_response(message: str) -> BreezeCheckinResult:
        return BreezeCheckinResult(
            configured=True,
            checked=True,
            error_kind="bad_response",
            message=message,
        )

    async def run_once(self) -> BreezeCheckinResult:
        raw_cookie = self._read_cookie()
        cookie_header = normalize_breeze_cookie(raw_cookie)
        if not cookie_header:
            return BreezeCheckinResult(
                configured=False,
                checked=False,
                message=f"未找到有效 BreezeBlue Cookie 文件：{self.cookie_path}",
            )

        now = self._now()
        if now.time() < DAILY_RESET_TIME:
            return BreezeCheckinResult(
                configured=True,
                checked=False,
                message="北京时间 08:00 前为结算静默期，不请求签到接口",
            )

        headers = {
            "User-Agent": _BROWSER_UA,
            "Origin": self.base_url,
            "Referer": f"{self.base_url}/",
            "Accept": "application/json, text/plain, */*",
            "Cookie": cookie_header,
        }

        try:
            async with httpx.AsyncClient(
                base_url=self.base_url,
                timeout=httpx.Timeout(self.timeout_seconds),
                trust_env=False,
                headers=headers,
                transport=self._transport,
            ) as client:
                summary_resp = await client.get("/api/credits/summary")
                if summary_resp.status_code in (401, 403):
                    return self._cookie_expired()
                if summary_resp.status_code != 200:
                    return BreezeCheckinResult(
                        configured=True,
                        checked=True,
                        error_kind="http_error",
                        message=f"签到状态查询失败：HTTP {summary_resp.status_code}",
                    )
                try:
                    summary = summary_resp.json()
                except ValueError:
                    return self._bad_response("签到状态返回的不是合法 JSON")

                if not isinstance(summary, dict):
                    return self._bad_response("签到状态返回格式异常")
                if bool(summary.get("daily_claim_claimed_today")):
                    return BreezeCheckinResult(
                        configured=True,
                        checked=True,
                        claimed=True,
                        issued=0.0,
                        message="今日已签到，无需重复领取",
                    )

                claim_resp = await client.post("/api/credits/daily-claim")
                if claim_resp.status_code in (401, 403):
                    return self._cookie_expired()
                if claim_resp.status_code != 200:
                    return BreezeCheckinResult(
                        configured=True,
                        checked=True,
                        error_kind="http_error",
                        message=f"每日签到请求失败：HTTP {claim_resp.status_code}",
                    )
                try:
                    payload = claim_resp.json()
                except ValueError:
                    return self._bad_response("签到接口返回的不是合法 JSON")
                if not isinstance(payload, dict):
                    return self._bad_response("签到接口返回格式异常")

                if bool(payload.get("claimed")):
                    try:
                        issued = float(payload.get("credits_issued") or 0.0)
                    except (TypeError, ValueError):
                        issued = 0.0
                    return BreezeCheckinResult(
                        configured=True,
                        checked=True,
                        claimed=True,
                        issued=issued,
                        message=f"签到成功，领取 {issued:g} 积分",
                    )
                if bool(payload.get("already_claimed")) or bool(payload.get("claimed_today")):
                    return BreezeCheckinResult(
                        configured=True,
                        checked=True,
                        claimed=True,
                        message="今日已签到（接口标记已领取）",
                    )
                return BreezeCheckinResult(
                    configured=True,
                    checked=True,
                    error_kind="claim_failed",
                    message="签到接口既未确认领取、也未标记已领取",
                )
        except httpx.TimeoutException:
            return BreezeCheckinResult(
                configured=True,
                checked=True,
                error_kind="timeout",
                message=f"签到请求超时（{self.timeout_seconds:g}s），稍后自动重试",
            )
        except httpx.HTTPError as exc:
            return BreezeCheckinResult(
                configured=True,
                checked=True,
                error_kind="network_error",
                message=f"签到网络请求失败：{type(exc).__name__}",
            )
        except Exception as exc:  # 最后一道保险：绝不让签到异常拖崩主进程
            return BreezeCheckinResult(
                configured=True,
                checked=True,
                error_kind="unknown_error",
                message=f"签到执行异常：{type(exc).__name__}",
            )


def main() -> None:
    """命令行单次签到入口：``.\\scripts\\run.ps1 checkin``。"""
    from whale2.config import load_settings

    settings = load_settings()
    client = BreezeCheckinClient(settings.breeze_cookie_path)
    result = asyncio.run(client.run_once())
    print(f"[checkin] {result.message}", flush=True)
    if result.error_kind is not None:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
