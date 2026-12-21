from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import AsyncIterator

from whale2.brain.agent import AgentTurnResult
from whale2.brain.planner import PlanAction, PlanDecision
from whale2.channel.onebot11 import IncomingMessage
from whale2.config import Settings
from whale2.legacy_db import ChatMessage
from whale2.memory.store import L0Store
from whale2.memory.workspace import MemoryWorkspace
from whale2.runtime.context import GroupContext
from whale2.runtime.delivery import DeliveryPipeline
from whale2.runtime.media import MediaEnricher
from whale2.runtime.owner_commands import OWNER_MENU_TEXT, OwnerCommandRouter
from whale2.runtime.scheduler import BackgroundScheduler
from whale2.tools.checkin import BreezeCheckinResult

CST = timezone(timedelta(hours=8))


class _FakeChannel:
    def __init__(self, *, forward_summary: str | None = None, fail_voice: bool = False) -> None:
        self.group_sent: list[tuple[str, str, str | None]] = []
        self.private_sent: list[tuple[str, str]] = []
        self.images_sent: list[Path] = []
        self.voices_sent: list[Path] = []
        self.forward_summary = forward_summary
        self.fail_voice = fail_voice

    async def events(self) -> AsyncIterator[IncomingMessage]:
        if False:
            yield  # pragma: no cover

    async def get_forward_summary(self, forward_id: str, *, max_nodes: int = 5) -> str | None:
        return self.forward_summary

    async def send_group_message(
        self, group_id: str, text: str, reply_to: str | None = None
    ) -> str | None:
        self.group_sent.append((group_id, text, reply_to))
        return f"m_{len(self.group_sent)}"

    async def send_private_message(self, user_id: str, text: str) -> str | None:
        self.private_sent.append((user_id, text))
        return f"pm_{len(self.private_sent)}"

    async def send_group_image(self, group_id: str, image_path: Path) -> str | None:
        self.images_sent.append(image_path)
        return "img_1"

    async def send_group_voice(self, group_id: str, audio_path: Path) -> str | None:
        if self.fail_voice:
            raise RuntimeError("voice failed")
        self.voices_sent.append(audio_path)
        return "v_1"

    async def close(self) -> None:
        pass


async def test_media_enricher_priority_and_peer_skip() -> None:
    class _FakeVision:
        async def describe_url(self, url: str, *, ts_ms: int) -> str | None:
            return f"图片:{url}"

    class _FakeLink:
        def summary_for_text(self, text: str) -> str | None:
            return "B站标题" if "bilibili.com" in text else None

    ch = _FakeChannel(forward_summary="群友A：哈哈")
    enricher = MediaEnricher(ch, vision=_FakeVision(), link_cache=_FakeLink())  # type: ignore[arg-type]

    # 同行机器人一律跳过
    inc_peer = IncomingMessage(
        "m1", "100000001", "90002", "播报鸭", "看图", 1000, image_urls=["https://a.png"]
    )
    assert await enricher.enrich(inc_peer, is_peer=True) is None

    # 优先级：图片 > 分享卡片 > 合并转发 > 链接标题
    inc_img = IncomingMessage(
        "m2", "100000001", "u1", "阿哲", "https://bilibili.com/v", 1000,
        image_urls=["https://a.png"], card_summary="卡片摘要", forward_ids=["f1"]
    )
    assert await enricher.enrich(inc_img, is_peer=False) == "图片:https://a.png"

    inc_card = IncomingMessage(
        "m3", "100000001", "u1", "阿哲", "https://bilibili.com/v", 1000,
        card_summary="卡片摘要", forward_ids=["f1"]
    )
    assert await enricher.enrich(inc_card, is_peer=False) == "卡片摘要"

    inc_fwd = IncomingMessage(
        "m4", "100000001", "u1", "阿哲", "https://bilibili.com/v", 1000, forward_ids=["f1"]
    )
    assert await enricher.enrich(inc_fwd, is_peer=False) == "合并转发：群友A：哈哈"

    inc_link = IncomingMessage(
        "m5", "100000001", "u1", "阿哲", "快看 https://bilibili.com/v", 1000
    )
    assert await enricher.enrich(inc_link, is_peer=False) == "链接：B站标题"


async def test_owner_command_router_standalone_whitelist_and_commands(tmp_path: Path) -> None:
    l0 = L0Store(":memory:")
    ws = MemoryWorkspace(tmp_path)
    settings = Settings(_env_file=None, owner_ids="10002", shadow_log_path=tmp_path / "shadow.jsonl")
    ctx = GroupContext(settings, l0, workspace=ws)
    ch = _FakeChannel()
    sleep_calls = 0

    async def _manual_sleep() -> str:
        nonlocal sleep_calls
        sleep_calls += 1
        return "手动整理完成"

    router = OwnerCommandRouter(ctx, ch, run_manual_sleep=_manual_sleep)

    # 非白名单直接忽略
    stranger = IncomingMessage("p0", "", "123456", "路人", "状态", 1000, is_private=True)
    assert await router.handle(stranger) is False
    assert ch.private_sent == []

    # 白名单主人指令完整生效
    owner_msg = lambda txt: IncomingMessage("p1", "", "10002", "阿哲", txt, 1000, is_private=True)
    assert await router.handle(owner_msg("闭麦")) is True
    assert ctx.muted is True
    assert await router.handle(owner_msg("3")) is True
    assert ctx.muted is False
    assert await router.handle(owner_msg("整理")) is True
    assert sleep_calls == 1
    assert await router.handle(owner_msg("?")) is True
    assert ch.private_sent[-1][1] == OWNER_MENU_TEXT
    l0.close()


async def test_delivery_pipeline_mute_voice_fallback_and_quote(tmp_path: Path) -> None:
    class _FakeVoice:
        def should_synthesize(self, text: str, *, force: bool = False) -> bool:
            return force

        async def synthesize(self, text: str) -> Path | None:
            p = tmp_path / "v.wav"
            p.write_bytes(b"RIFF")
            return p

    l0 = L0Store(":memory:")
    settings = Settings(
        _env_file=None,
        group_id="100000001",
        self_id="10001",
        shadow_mode=False,
        shadow_log_path=tmp_path / "shadow.jsonl",
    )
    ctx = GroupContext(settings, l0, voice=_FakeVoice())  # type: ignore[arg-type]
    ch = _FakeChannel(fail_voice=True)
    pipeline = DeliveryPipeline(ctx, ch)

    result = AgentTurnResult(
        decision=PlanDecision(action=PlanAction.REPLY, reason="ok", confidence=0.9),
        reply="测试引用回复",
        planner_ms=5000,
        replyer_ms=5000,
        reply_to_msg_id="m_target",
    )

    # 静音时不外发
    ctx.muted = True
    receipt_muted = await pipeline.deliver(result, trigger_text="hi")
    assert receipt_muted.delivered is False
    assert ch.group_sent == []

    # 解除静音 + 强制语音失败 -> 自动降级为带引用的文字发送并写 L0 与 recent
    ctx.muted = False
    receipt = await pipeline.deliver(result, trigger_text="hi", force_voice=True)
    assert receipt.delivered is True
    assert receipt.voice_file is None
    assert ch.group_sent == [("100000001", "测试引用回复", "m_target")]
    assert ctx.sent_count_today == 1
    assert ctx.recent[-1].is_self is True
    l0.close()


async def test_background_scheduler_manual_sleep_and_checkin(tmp_path: Path) -> None:
    @dataclass
    class _FakeReport:
        added_jargon: list[str]
        updated_people: list[str]
        batches_run: int = 1
        failed_batches: int = 0

    class _FakeSleeper:
        async def consolidate(self, messages, *, day_label: str, batch_size: int = 60):
            return _FakeReport(added_jargon=["新梗"], updated_people=["阿哲"])

    class _FakeCheckin:
        def __init__(self) -> None:
            self.calls = 0

        async def run_once(self) -> BreezeCheckinResult:
            self.calls += 1
            return BreezeCheckinResult(
                configured=True, checked=True, claimed=True, issued=10.0, message="签到成功 +10"
            )

    l0 = L0Store(":memory:")
    now_ms = int(time.time() * 1000)
    l0.append_many([ChatMessage("m1", now_ms + 500, "u1", "阿哲", "今晚打游戏", False)])
    settings = Settings(_env_file=None, shadow_log_path=tmp_path / "shadow.jsonl", snapshots_dir=tmp_path / "snaps")
    ws = MemoryWorkspace(tmp_path / "ws")
    ws.root.mkdir(parents=True, exist_ok=True)
    (ws.root / "SOUL.md").write_text("# SOUL\n", encoding="utf-8")
    ctx = GroupContext(settings, l0, workspace=ws)
    ch = _FakeChannel()
    delivery = DeliveryPipeline(ctx, ch)
    checkin = _FakeCheckin()
    scheduler: BackgroundScheduler
    router = OwnerCommandRouter(ctx, ch, run_manual_sleep=lambda: scheduler.run_manual_sleep())
    scheduler = BackgroundScheduler(
        ctx, None, delivery, router, sleeper=_FakeSleeper(), checkin=checkin  # type: ignore[arg-type]
    )

    msg = await scheduler.run_manual_sleep()
    assert "整理完成：1 条群聊" in msg and "新学黑话 1 条" in msg
    assert ctx.snapshots is not None and len(ctx.snapshots.list_snapshots()) == 1

    day = datetime(2026, 12, 2, 9, 0, tzinfo=CST)
    assert await scheduler.run_checkin_once(now=day) is not None
    assert await scheduler.run_checkin_once(now=day) is None
    assert checkin.calls == 1
    l0.close()


async def test_llm_with_timeout_overrides_sleep_timeout_without_affecting_hot_path() -> None:
    import httpx
    from whale2.llm import OpenAICompatClient

    seen_timeouts: list[httpx.Timeout | None] = []

    class _FakeResp:
        status_code = 200

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict:
            return {"choices": [{"message": {"content": "ok"}}], "usage": {}}

    client = OpenAICompatClient(
        base_url="http://127.0.0.1:3425/v1",
        api_key="test",
        default_model="fast",
        timeout_seconds=20.0,
        max_retries=0,
    )
    try:
        async def _fake_post(url: str, **kwargs):
            seen_timeouts.append(kwargs.get("timeout"))
            return _FakeResp()

        client._client.post = _fake_post  # type: ignore[method-assign]
        await client.chat([{"role": "user", "content": "hi"}])
        sleep_client = client.with_timeout(90.0)
        await sleep_client.chat([{"role": "user", "content": "consolidate"}])

        assert seen_timeouts[0] is None  # 热路径使用客户端默认 20s 超时
        assert seen_timeouts[1] is not None and seen_timeouts[1].read == 90.0
    finally:
        await client.aclose()


async def test_windows_proactor_10054_filter_silences_benign_reset_only() -> None:
    import asyncio
    from whale2.runtime.bootstrap import install_windows_proactor_exception_filter

    loop = asyncio.get_running_loop()
    forwarded: list[dict] = []
    old = loop.get_exception_handler()
    loop.set_exception_handler(lambda _l, ctx: forwarded.append(ctx))
    try:
        install_windows_proactor_exception_filter(loop)
        benign = ConnectionResetError("远程主机强迫关闭了一个现有的连接")
        benign.winerror = 10054  # type: ignore[attr-defined]
        loop.call_exception_handler({"exception": benign, "transport": object()})
        assert forwarded == []

        # 其他真异常必须照常透传，绝不吞错
        real_err = RuntimeError("unexpected failure")
        loop.call_exception_handler({"exception": real_err, "transport": object()})
        assert len(forwarded) == 1 and forwarded[0]["exception"] is real_err
    finally:
        loop.set_exception_handler(old)


async def test_periodic_group_vibe_refresh_gates_snapshot_and_fallback(tmp_path: Path) -> None:
    import os
    from whale2.brain.sleep import SleepConsolidator
    from whale2.llm import LLMResponse
    from whale2.memory.life import LifeController
    from whale2.memory.workspace import MemoryWorkspace
    from whale2.runtime.group_profile import save_group_profile
    from whale2.runtime.scheduler import GROUP_REFRESH_CURSOR_KEY
    from whale2.runtime.storage import WorkspaceSnapshotManager

    ws = MemoryWorkspace(tmp_path / "ws")
    original_group = "# GROUP · 测试群\n\n- 定位：旧版熟人测试群。\n- 话题：老旧话题。"
    ws.update_group_vibe(original_group)
    ws.upsert_jargon("专武", "顺手的专用工具", source="群内归纳，3 人使用")
    save_group_profile(
        ws.root,
        {
            "alias": "测试小群",
            "bots": [{"name": "播报酱", "user_id": "9001", "kind": "silent"}],
        },
    )

    class _StubLLM:
        def __init__(self) -> None:
            self.calls = 0
            self.prompts: list[str] = []
            self.reply_text = ""

        async def chat(self, messages, **_kwargs) -> LLMResponse:
            self.calls += 1
            self.prompts.append(messages[-1]["content"])
            return LLMResponse(content=self.reply_text, model="sleep-m", usage={}, latency_ms=5)

    llm = _StubLLM()
    life = LifeController(ws.root / "life_state.json")
    l0 = L0Store(":memory:")
    snaps = WorkspaceSnapshotManager(ws.root, tmp_path / "snapshots")
    try:
        settings = Settings(
            _env_file=None,
            group_id="123456",
            workspace_dir=ws.root,
            shadow_log_path=tmp_path / "shadow.jsonl",
            group_refresh_days=14,
        )
        ctx = GroupContext(settings, l0, workspace=ws, life=life, snapshots=snaps)
        sleeper = SleepConsolidator(llm, ws, life, model="sleep-m", store=l0)
        ch = _FakeChannel()
        async def _noop_sleep() -> str:
            return "ok"

        scheduler = BackgroundScheduler(
            ctx,
            brain=None,
            delivery=DeliveryPipeline(ctx, ch),
            owner_router=OwnerCommandRouter(ctx, ch, run_manual_sleep=_noop_sleep),
            sleeper=sleeper,
        )
        now = datetime(2026, 12, 21, 3, 30, tzinfo=CST)

        # 1. 刚修改的 GROUP.md（未满 14 天）应跳过
        fresh_ts = (now - timedelta(days=2)).timestamp()
        os.utime(ws.root / "GROUP.md", (fresh_ts, fresh_ts))
        assert await scheduler.maybe_refresh_group_vibe(now=now) is False
        assert llm.calls == 0

        # 2. 超过 14 天但近期既无大事记也无足够消息，应跳过
        old_ts = (now - timedelta(days=16)).timestamp()
        os.utime(ws.root / "GROUP.md", (old_ts, old_ts))
        assert await scheduler.maybe_refresh_group_vibe(now=now) is False
        assert llm.calls == 0

        # 补充近两周大事记，满足证据门控
        daily_dir = ws.root / "DAILY"
        daily_dir.mkdir(parents=True, exist_ok=True)
        (daily_dir / "2026-12-19.md").write_text("# 群聊大事记 · 2026-12-19\n\n- 大家折腾输入法和AI工具\n", encoding="utf-8")
        (daily_dir / "2026-12-20.md").write_text("# 群聊大事记 · 2026-12-20\n\n- 群里斗图接龙非常热闹\n", encoding="utf-8")

        # 3. 模型返回畸形过短文本时：绝不覆盖原 GROUP.md 且不推进游标
        llm.reply_text = "太短了"
        assert await scheduler.maybe_refresh_group_vibe(now=now) is False
        assert llm.calls == 1
        assert ws.group_vibe == original_group
        assert l0.get_kv(GROUP_REFRESH_CURSOR_KEY) is None

        # 4. 正常输出：更新 GROUP.md、留快照并推进游标（不向 GROUP.md 重复注入机器人清单）
        llm.reply_text = (
            "# GROUP · 测试小群（123456）\n\n"
            "- **定位**：熟人高活跃测试小群。\n"
            "- **近期高频话题**：输入法折腾、AI 工具与表情包斗图。\n"
            "- **群聊氛围**：熟人起哄玩梗轻松自然。"
        )
        assert await scheduler.maybe_refresh_group_vibe(now=now) is True
        assert llm.calls == 2
        assert "播报酱" not in llm.prompts[-1]
        assert "输入法折腾" in ws.group_vibe
        assert l0.get_kv(GROUP_REFRESH_CURSOR_KEY) == str(int(now.timestamp() * 1000))
        assert len(snaps.list_snapshots()) >= 1

        # 5. 刚刷新完，3 天后再查应跳过
        assert await scheduler.maybe_refresh_group_vibe(now=now + timedelta(days=3)) is False
        assert llm.calls == 2

        # 6. 关闭开关（group_refresh_days=0）时哪怕过了 30 天也不触发
        ctx.settings = settings.model_copy(update={"group_refresh_days": 0})
        assert await scheduler.maybe_refresh_group_vibe(now=now + timedelta(days=30)) is False
        assert llm.calls == 2
    finally:
        l0.close()
