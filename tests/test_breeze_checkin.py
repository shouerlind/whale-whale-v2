from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from whale2.config import Settings
from whale2.memory.store import L0Store
from whale2.runtime.runner import WhaleRuntime
from whale2.tools.checkin import BreezeCheckinClient, BreezeCheckinResult, normalize_breeze_cookie

CST = timezone(timedelta(hours=8))


def _write_cookie(tmp_path: Path, value: str) -> Path:
    path = tmp_path / "breeze.cookie"
    path.write_text(value, encoding="utf-8")
    return path


def _at(hour: int, minute: int = 0, day: int = 29) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=CST)


class _Recorder:
    """记录请求并按路径返回预设响应，完全离线。"""

    def __init__(
        self,
        *,
        summary_payload: dict[str, Any] | None = None,
        claim_payload: dict[str, Any] | None = None,
        summary_status: int = 200,
        claim_status: int = 200,
    ) -> None:
        self.summary_payload = summary_payload or {}
        self.claim_payload = claim_payload or {}
        self.summary_status = summary_status
        self.claim_status = claim_status
        self.requests: list[tuple[str, str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(
            (request.method, request.url.path, request.headers.get("cookie", ""))
        )
        if request.url.path == "/api/credits/summary":
            return httpx.Response(self.summary_status, json=self.summary_payload)
        if request.url.path == "/api/credits/daily-claim":
            return httpx.Response(self.claim_status, json=self.claim_payload)
        return httpx.Response(404, json={"error": "not found"})


def test_normalize_breeze_cookie_variants() -> None:
    assert normalize_breeze_cookie("") == ""
    assert normalize_breeze_cookie("   \n") == ""
    assert normalize_breeze_cookie("  raw-session-value \n") == "breeze_blue_session=raw-session-value"
    assert (
        normalize_breeze_cookie("breeze_blue_session=already-prefixed")
        == "breeze_blue_session=already-prefixed"
    )
    assert normalize_breeze_cookie("foo=bar; baz=qux") == "foo=bar; baz=qux"
    # BOM / 引号 / Cookie: 前缀 / 多行粘贴
    assert normalize_breeze_cookie('\ufeff"breeze_blue_session=abc"\r\n第二行说明') == "breeze_blue_session=abc"
    assert normalize_breeze_cookie("Cookie: breeze_blue_session=abc") == "breeze_blue_session=abc"


async def test_missing_cookie_file_reports_not_configured(tmp_path: Path) -> None:
    client = BreezeCheckinClient(tmp_path / "missing.cookie", now_fn=lambda: _at(9))
    result = await client.run_once()
    assert result.configured is False
    assert result.checked is False
    assert result.claimed is False
    assert result.error_kind is None
    assert "未找到" in result.message

    # 文件只写了空前缀 "Cookie: " 同样视为未配置，不发空 Cookie 头
    empty_prefix = _write_cookie(tmp_path, "Cookie:   \n")
    result2 = await BreezeCheckinClient(empty_prefix, now_fn=lambda: _at(9)).run_once()
    assert result2.configured is False
    assert result2.checked is False


async def test_before_beijing_0800_sends_no_request(tmp_path: Path) -> None:
    recorder = _Recorder(summary_payload={"daily_claim_claimed_today": False})
    cookie_path = _write_cookie(tmp_path, "raw-session")
    client = BreezeCheckinClient(
        cookie_path,
        now_fn=lambda: _at(7, 30),
        transport=httpx.MockTransport(recorder),
    )
    result = await client.run_once()
    assert result.configured is True
    assert result.checked is False
    assert result.claimed is False
    assert result.error_kind is None
    assert recorder.requests == []


async def test_morning_claim_calls_summary_then_daily_claim(tmp_path: Path) -> None:
    recorder = _Recorder(
        summary_payload={"daily_claim_claimed_today": False},
        claim_payload={"claimed": True, "credits_issued": 400.0},
    )
    cookie_path = _write_cookie(tmp_path, "raw-session")
    client = BreezeCheckinClient(
        cookie_path,
        now_fn=lambda: _at(9),
        transport=httpx.MockTransport(recorder),
    )
    result = await client.run_once()

    assert result.configured is True
    assert result.checked is True
    assert result.claimed is True
    assert result.issued == 400.0
    assert result.error_kind is None
    assert [method for method, _, _ in recorder.requests] == ["GET", "POST"]
    assert [path for _, path, _ in recorder.requests] == [
        "/api/credits/summary",
        "/api/credits/daily-claim",
    ]
    # 裸 session 已自动补前缀并作为 Cookie 头发送（不泄漏到日志）
    assert recorder.requests[0][2] == "breeze_blue_session=raw-session"


async def test_already_claimed_today_skips_daily_claim(tmp_path: Path) -> None:
    recorder = _Recorder(summary_payload={"daily_claim_claimed_today": True})
    cookie_path = _write_cookie(tmp_path, "breeze_blue_session=abc")
    client = BreezeCheckinClient(
        cookie_path,
        now_fn=lambda: _at(10),
        transport=httpx.MockTransport(recorder),
    )
    result = await client.run_once()

    assert result.checked is True
    assert result.claimed is True  # 语义：今天领过了（含本来就已经领过）
    assert result.issued == 0.0
    assert [path for _, path, _ in recorder.requests] == ["/api/credits/summary"]


async def test_unauthorized_is_cookie_expired_without_raising(tmp_path: Path) -> None:
    recorder = _Recorder(summary_payload={"error": "unauthorized"}, summary_status=401)
    cookie_path = _write_cookie(tmp_path, "expired-session")
    client = BreezeCheckinClient(
        cookie_path,
        now_fn=lambda: _at(9),
        transport=httpx.MockTransport(recorder),
    )
    result = await client.run_once()

    assert result.configured is True
    assert result.checked is True  # 已经问过服务端，只是没通过认证
    assert result.error_kind == "cookie_expired"
    assert "Cookie" in result.message


async def test_runtime_checkin_once_marks_day_and_skips_same_day(tmp_path: Path) -> None:
    class FakeCheckin:
        def __init__(self) -> None:
            self.calls = 0

        async def run_once(self) -> BreezeCheckinResult:
            self.calls += 1
            return BreezeCheckinResult(
                configured=True,
                checked=True,
                claimed=True,
                issued=400.0,
                message="签到成功，领取 400 积分",
            )

    fake = FakeCheckin()
    settings = Settings(_env_file=None, shadow_log_path=tmp_path / "shadow.jsonl", vision_enabled=False)
    l0 = L0Store(":memory:")
    runtime = WhaleRuntime(settings, channel=None, brain=None, l0_store=l0, checkin=fake)  # type: ignore[arg-type]
    try:
        first = await runtime._run_checkin_once(now=_at(9))
        second = await runtime._run_checkin_once(now=_at(10))
        assert first is not None and first.claimed is True
        assert second is None
        assert fake.calls == 1

        # 次日重新检查（即使仍在 08:00 前也会尝试，由客户端自行静默）
        await runtime._run_checkin_once(now=_at(7, 30, day=30))
        assert fake.calls == 2
    finally:
        l0.close()
