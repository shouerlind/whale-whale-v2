from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import websockets

from whale2.brain.agent import AgentTurnResult
from whale2.brain.planner import PlanAction, PlanDecision
from whale2.brain.sleep import SleepReport
from whale2.channel.onebot11 import IncomingMessage, OneBot11Client, parse_onebot_event
from whale2.config import Settings
from whale2.legacy_db import ChatMessage
from whale2.memory.store import L0Store
from whale2.memory.workspace import MemoryWorkspace
from whale2.runtime.guards import (
    PeerBotGuard,
    RateFuse,
    calc_typing_delay_seconds,
    split_natural_segments,
)
from whale2.runtime.runner import WhaleRuntime, is_feedback_signal
from whale2.tools.link import LinkSummaryCache
from whale2.tools.stickers import StickerPicker
from whale2.tools.vision import VisionCache
from whale2.tools.voice import BreezeVoiceSynthesizer, is_voice_request

CST = timezone(timedelta(hours=8))


class NullChannel:
    """只记录外发内容，不连任何协议端。"""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.images: list[Path] = []
        self.private_sent: list[tuple[str, str]] = []

    async def events(self):
        if False:  # pragma: no cover - 仅用于满足协议签名
            yield None

    async def send_group_message(
        self, group_id: str, text: str, *, reply_to: str | None = None
    ) -> str | None:
        self.sent.append(text)
        return "ok"

    async def send_group_voice(self, group_id: str, audio_path: Path) -> str | None:
        return None

    async def send_group_image(self, group_id: str, image_path: Path) -> str | None:
        self.images.append(image_path)
        return None

    async def send_private_message(self, user_id: str, text: str) -> str | None:
        self.private_sent.append((user_id, text))
        return "ok"

    async def close(self) -> None:
        return None


class ScriptedBrain:
    def __init__(
        self,
        reply_text: str = "这个听起来好有趣呀",
        reply_to_msg_id: str | None = None,
    ) -> None:
        self.reply_text = reply_text
        self.reply_to_msg_id = reply_to_msg_id
        self.invocations: list[tuple[list[ChatMessage], bool]] = []

    async def process_turn(
        self,
        recent_messages: list[ChatMessage],
        *,
        addressed_to_self: bool,
        is_cold_chat: bool = False,
        before_ts_ms: int | None = None,
    ) -> AgentTurnResult:
        self.invocations.append((list(recent_messages), addressed_to_self))
        return AgentTurnResult(
            decision=PlanDecision(action=PlanAction.REPLY, reason="自然接梗"),
            reply=self.reply_text,
            planner_ms=2000,
            replyer_ms=2000,
            reply_to_msg_id=self.reply_to_msg_id,
        )


class RecordingSleeper:
    """离线记录送入睡眠整理器的批次，可选模拟失败。"""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.batches: list[list[ChatMessage]] = []
        self.day_labels: list[str | None] = []

    async def consolidate(self, messages, *, day_label=None, batch_size=60):
        if self.fail:
            raise RuntimeError("fake sleep failure")
        self.batches.append(list(messages))
        self.day_labels.append(day_label)
        return SleepReport(
            added_jargon=["新梗"],
            updated_people=["u1"],
            daily_highlights=["今天群里聊了新梗"],
        )


def test_parse_onebot_event_segments_and_cq() -> None:
    seg_evt = {
        "post_type": "message",
        "message_type": "group",
        "group_id": 100000001,
        "user_id": 10002,
        "message_id": 1001,
        "time": 1795900000,
        "sender": {"card": "阿哲", "nickname": "azhe"},
        "message": [
            {"type": "reply", "data": {"id": "999"}},
            {"type": "at", "data": {"qq": "10001"}},
            {"type": "text", "data": {"text": " 鲸鲸你看这图"}},
            {"type": "image", "data": {"url": "https://example.com/a.jpg"}},
        ],
    }
    msg = parse_onebot_event(seg_evt, self_id="10001")
    assert msg is not None
    assert msg.nickname == "阿哲"
    assert msg.reply_to == "999"
    assert "10001" in msg.mentions
    assert msg.image_urls == ["https://example.com/a.jpg"]
    assert msg.text == "鲸鲸你看这图"


def test_guards_rate_fuse_peer_yield_and_rhythm() -> None:
    fuse = RateFuse(max_per_hour=2, max_per_day=5, min_gap_seconds=20.0)
    t0 = 10_000.0
    assert fuse.check_reason(t0) is None
    fuse.record_sent(t0)
    assert fuse.check_reason(t0 + 10) == "min_gap"
    assert fuse.check_reason(t0 + 25) is None
    fuse.record_sent(t0 + 25)
    assert fuse.check_reason(t0 + 50) == "hourly_limit"

    peer = PeerBotGuard({"BotA", "播报鸭"}, peer_bot_ids={"90001", "90002"}, yield_seconds=8.0)
    assert peer.is_peer_bot("bota") is True
    assert peer.is_peer_bot("播报鸭 ぼっち", "90002") is True
    assert peer.is_peer_bot("改名后的播报鸭", "90002") is True
    assert peer.is_peer_bot("阿哲", "10002") is False
    peer.note_peer_message(t0)
    assert peer.should_yield(addressed_to_self=False, now=t0 + 3) is True
    assert peer.should_yield(addressed_to_self=True, now=t0 + 3) is False

    # 扣除模型已花耗时，不白等
    assert calc_typing_delay_seconds("你好", "哈哈哈", elapsed_ms=4000) == 0.4
    assert split_natural_segments("一二三四五六七八九十 一二三四五六七八九十一二三四五六七八") == [
        "一二三四五六七八九十",
        "一二三四五六七八九十一二三四五六七八",
    ]


def test_voice_synthesizer_guards_length_url_and_quota(tmp_path: Path) -> None:
    # 未配 api_key 自动禁用
    disabled = BreezeVoiceSynthesizer(enabled=True, api_key="", output_dir=tmp_path)
    assert disabled.should_synthesize("今天好开心呀", rng_val=0.0) is False

    synth = BreezeVoiceSynthesizer(
        enabled=True,
        api_key="test-key",
        voice_id="voc_demo",
        probability=0.5,
        max_per_day=1,
        max_chars=24,
        output_dir=tmp_path,
    )
    assert synth.should_synthesize("好", rng_val=0.1) is False  # 太短
    assert synth.should_synthesize("这是一段超过二十四个字的长句子不要用语音念以免塌缩", rng_val=0.1) is False
    assert synth.should_synthesize("看这个 https://example.com", rng_val=0.1) is False
    assert synth.should_synthesize("再水五分钟就去吃嘛", rng_val=0.1) is True
    assert synth.should_synthesize("再水五分钟就去吃嘛", rng_val=0.9) is False
    # 被点名要听语音时 force=True 跳过随机概率，仍遵守长度与每日上限护栏
    assert is_voice_request("@鲸鲸 你说句语音听一下") is True
    assert is_voice_request("今天吃啥") is False
    assert synth.should_synthesize("好呀给你听一句", force=True, rng_val=0.99) is True
    assert synth.should_synthesize("好", force=True, rng_val=0.0) is False  # 太短仍拦

    # 模拟用完今日额度后立即拦截（即使 force=True 也不突破日上限）
    synth._sent_ts.append(time.time())
    assert synth.should_synthesize("再水五分钟就去吃嘛", rng_val=0.1) is False
    assert synth.should_synthesize("好呀给你听一句", force=True, rng_val=0.0) is False


def test_parse_onebot_event_forward_segment() -> None:
    evt = {
        "post_type": "message",
        "message_type": "group",
        "group_id": 100000001,
        "user_id": 10002,
        "message_id": 2001,
        "time": 1795900000,
        "sender": {"card": "阿哲"},
        "message": [
            {"type": "forward", "data": {"id": "fw_abc"}},
            {"type": "text", "data": {"text": "看这个"}},
        ],
    }
    msg = parse_onebot_event(evt, self_id="10001")
    assert msg is not None
    assert msg.forward_ids == ["fw_abc"]
    assert msg.text == "看这个"

    cq_evt = dict(evt)
    cq_evt["message"] = "[CQ:forward,id=fw_xyz] 看看这个"
    msg2 = parse_onebot_event(cq_evt, self_id="10001")
    assert msg2 is not None
    assert msg2.forward_ids == ["fw_xyz"]


async def test_call_action_forward_summary_and_event_stream() -> None:
    ready = asyncio.Event()
    received_actions: list[dict[str, Any]] = []
    got_messages: list[Any] = []

    async def fake_handler(ws: Any) -> None:
        ready.set()
        now_sec = int(time.time())
        await ws.send(
            json.dumps(
                {
                    "post_type": "message",
                    "message_type": "group",
                    "group_id": 100000001,
                    "user_id": 10002,
                    "message_id": 7001,
                    "time": now_sec,
                    "sender": {"card": "阿哲"},
                    "message": [{"type": "forward", "data": {"id": "fw_1"}}],
                },
                ensure_ascii=False,
            )
        )
        async for raw in ws:
            action = json.loads(raw)
            received_actions.append(action)
            if action.get("action") != "get_forward_msg":
                continue
            await ws.send(
                json.dumps(
                    {
                        "status": "ok",
                        "retcode": 0,
                        "echo": action["echo"],
                        "data": {
                            "messages": [
                                {
                                    "sender": {"nickname": "阿哲"},
                                    "content": [{"type": "text", "data": {"text": "周末去爬山吗"}}],
                                },
                                {
                                    "sender": {"nickname": "小明"},
                                    "content": "[CQ:face,id=1] 好啊好啊",
                                },
                            ]
                        },
                    },
                    ensure_ascii=False,
                )
            )
            # 回包之后立刻推一条普通消息，验证动作回包没有卡住事件流
            await ws.send(
                json.dumps(
                    {
                        "post_type": "message",
                        "message_type": "group",
                        "group_id": 100000001,
                        "user_id": 2000100009,
                        "message_id": 7002,
                        "time": now_sec + 1,
                        "sender": {"card": "阿明"},
                        "message": [{"type": "text", "data": {"text": "第二条"}}],
                    },
                    ensure_ascii=False,
                )
            )

    async with websockets.serve(fake_handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        ws_url = f"ws://127.0.0.1:{port}"
        client = OneBot11Client(ws_url, self_id="10001", target_group_id="100000001")

        async def consume() -> None:
            async for message in client.events():
                got_messages.append(message)

        task = asyncio.create_task(consume())
        await asyncio.wait_for(ready.wait(), timeout=3.0)
        for _ in range(60):
            if got_messages:
                break
            await asyncio.sleep(0.02)

        assert got_messages and got_messages[0].forward_ids == ["fw_1"]

        summary = await client.get_forward_summary("fw_1")
        assert summary is not None
        assert "阿哲" in summary and "周末去爬山吗" in summary
        assert "好啊好啊" in summary
        assert len(summary) <= 160
        assert any(action.get("action") == "get_forward_msg" for action in received_actions)

        for _ in range(60):
            if len(got_messages) >= 2:
                break
            await asyncio.sleep(0.02)
        assert len(got_messages) == 2
        assert got_messages[1].msg_id == "7002"

        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await client.close()


def test_link_summary_cache_title_cache_and_ssrf(tmp_path: Path) -> None:
    calls: list[str] = []

    def fake_fetch(url: str) -> str:
        calls.append(url)
        return "<html><head><title> 鲸鲸 &amp; 朋友们 | B站 </title></head></html>"

    cache = LinkSummaryCache(tmp_path / "links.db", fetcher=fake_fetch)
    try:
        title = cache.summary_for_text("刚刷到这个 https://www.bilibili.com/video/BV1xx，笑死")
        assert title == "鲸鲸 & 朋友们 | B站"
        assert calls == ["https://www.bilibili.com/video/BV1xx"]

        # 同 URL 命中 SQLite 缓存，不再抓第二次
        assert cache.summary_for("https://www.bilibili.com/video/BV1xx") == "鲸鲸 & 朋友们 | B站"
        assert len(calls) == 1

        # 防 SSRF：本机与内网地址（含 IPv6 映射）一律不抓
        for bad in (
            "http://127.0.0.1/admin",
            "http://localhost:8080/x",
            "http://192.168.1.10/x",
            "http://10.0.0.5/x",
            "http://172.16.0.9/x",
            "http://[::ffff:127.0.0.1]/secret",
        ):
            assert cache.summary_for_text(bad) is None
        assert len(calls) == 1
    finally:
        cache.close()

    # 防重定向型 SSRF：公网 URL 302 跳到 127.0.0.1 必须被 _SafeRedirectHandler 拦截
    import urllib.error
    import urllib.request
    import pytest
    from whale2.tools.link import _SafeRedirectHandler

    handler = _SafeRedirectHandler()
    req = urllib.request.Request("https://example.com/go")
    with pytest.raises(urllib.error.URLError):
        handler.redirect_request(req, None, 302, "Found", {}, "http://127.0.0.1:3425/v1/models")


def test_sticker_picker_requires_index_and_cooldown(tmp_path: Path) -> None:
    assert StickerPicker(tmp_path / "nope").pick("好开心") is None

    stickers = tmp_path / "STICKERS"
    stickers.mkdir()
    image = stickers / "happy.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    (stickers / "index.json").write_text(
        json.dumps(
            [
                {"filename": "happy.png", "tags": ["开心", "笑"], "mood": "happy"},
                {"filename": "missing.png", "tags": ["开心"]},
                {"filename": "../escape.png", "tags": ["开心"]},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (tmp_path / "escape.png").write_bytes(b"nope")

    picker = StickerPicker(stickers, cooldown_seconds=300)
    assert len(picker) == 1  # 缺失文件与目录穿越文件均不进索引
    assert picker.pick("哈哈哈哈好开心", now=0.0) == image
    assert picker.pick("又开心了", now=100.0) is None  # now=0.0 同样触发冷却
    assert picker.pick("又开心了", now=300.0) == image

    # 概率门控与特异性打分：更具体的多字标签优先命中
    prob_picker = StickerPicker(stickers, cooldown_seconds=0, probability=0.3)
    assert prob_picker.pick("哈哈哈哈好开心", now=0.0, rng_val=0.8) is None
    assert prob_picker.pick("哈哈哈哈好开心", now=0.0, rng_val=0.1) == image


async def test_live_reply_uses_precise_quote_frame(tmp_path: Path) -> None:
    received_actions: list[dict[str, Any]] = []
    ready = asyncio.Event()
    got_action = asyncio.Event()

    async def fake_handler(ws: Any) -> None:
        ready.set()
        now_sec = int(time.time())
        await ws.send(
            json.dumps(
                {
                    "post_type": "message",
                    "message_type": "group",
                    "group_id": 100000001,
                    "user_id": 2000100009,
                    "message_id": 6001,
                    "time": now_sec,
                    "sender": {"card": "阿明"},
                    "message": [{"type": "text", "data": {"text": "周末有人去爬山吗"}}],
                },
                ensure_ascii=False,
            )
        )
        async for raw in ws:
            received_actions.append(json.loads(raw))
            got_action.set()

    async with websockets.serve(fake_handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        ws_url = f"ws://127.0.0.1:{port}"
        settings = Settings(
            _env_file=None,
            onebot_ws_url=ws_url,
            shadow_mode=False,
            shadow_log_path=tmp_path / "quote.jsonl",
            debounce_seconds=0.05,
            mention_debounce_seconds=0.02,
            bot_nicknames="",
            vision_enabled=False,
        )
        brain = ScriptedBrain("我也想去爬山", reply_to_msg_id="6001")
        l0 = L0Store(":memory:")
        client = OneBot11Client(ws_url, self_id="10001", target_group_id="100000001")
        runtime = WhaleRuntime(settings, client, brain, l0)

        runner_task = asyncio.create_task(runtime.run_forever())
        await asyncio.wait_for(ready.wait(), timeout=3.0)
        await asyncio.wait_for(got_action.wait(), timeout=3.0)
        runner_task.cancel()
        try:
            await runner_task
        except asyncio.CancelledError:
            pass
        l0.close()

        assert len(received_actions) == 1
        segments = received_actions[0]["params"]["message"]
        assert segments[0] == {"type": "reply", "data": {"id": "6001"}}
        assert segments[1] == {"type": "text", "data": {"text": "我也想去爬山"}}


async def test_proactive_cold_chat_obeys_gate_and_shadow(tmp_path: Path) -> None:
    base = datetime(2026, 11, 29, 15, 0, tzinfo=CST)

    def _store_with(ts_ms: int) -> L0Store:
        store = L0Store(":memory:")
        store.append_many([ChatMessage("m_old", ts_ms, "u1", "阿哲", "有人吗", False)])
        return store

    settings = Settings(
        _env_file=None,
        shadow_mode=True,
        shadow_log_path=tmp_path / "cold.jsonl",
        proactive_enabled=True,
        proactive_silence_minutes=25,
        proactive_max_per_day=2,
        vision_enabled=False,
    )

    # 1. 群安静 40 分钟：影子模式只落 cold_chat 日志，绝不外发
    channel = NullChannel()
    brain = ScriptedBrain("在的在的")
    l0 = _store_with(int((base - timedelta(minutes=40)).timestamp() * 1000))
    runtime = WhaleRuntime(settings, channel, brain, l0)

    assert await runtime._maybe_cold_chat(now=base) is True
    assert channel.sent == []
    assert brain.invocations[0][1] is False  # is_cold_chat 由 brain 内部接收
    lines = [
        json.loads(line)
        for line in (tmp_path / "cold.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert lines[-1]["cold_chat"] is True
    assert lines[-1]["reply"] == "在的在的"

    # 2. 今日已满 2 次：同样的安静条件也不再起头
    runtime._proactive_count_today = 2
    assert await runtime._maybe_cold_chat(now=base) is False

    # 3. 刚刚还有人说话：门控拒绝，连大脑都不调用
    l0_recent = _store_with(int((base - timedelta(minutes=1)).timestamp() * 1000))
    channel2 = NullChannel()
    brain2 = ScriptedBrain("不该出现")
    runtime2 = WhaleRuntime(settings, channel2, brain2, l0_recent)
    assert await runtime2._maybe_cold_chat(now=base) is False
    assert brain2.invocations == []

    # 4. /mute 期间直接拒绝冷场冒泡，不调大脑也不消耗额度
    l0_muted = _store_with(int((base - timedelta(minutes=40)).timestamp() * 1000))
    brain_muted = ScriptedBrain("静音不该说")
    runtime_muted = WhaleRuntime(settings, NullChannel(), brain_muted, l0_muted)
    runtime_muted._muted = True
    assert await runtime_muted._maybe_cold_chat(now=base) is False
    assert brain_muted.invocations == []

    l0.close()
    l0_recent.close()
    l0_muted.close()


def test_parse_private_message_event() -> None:
    raw = {
        "post_type": "message",
        "message_type": "private",
        "user_id": 10002,
        "message_id": 7001,
        "time": int(time.time()),
        "sender": {"nickname": "主人"},
        "message": [{"type": "text", "data": {"text": "/status"}}],
    }
    msg = parse_onebot_event(raw, self_id="10001")
    assert msg is not None
    assert msg.is_private is True
    assert msg.group_id == ""
    assert msg.user_id == "10002"
    assert msg.text == "/status"


async def test_client_events_pass_private_but_filter_other_groups() -> None:
    ready = asyncio.Event()

    async def fake_handler(ws: Any) -> None:
        ready.set()
        now_sec = int(time.time())
        await ws.send(
            json.dumps(
                {
                    "post_type": "message",
                    "message_type": "private",
                    "user_id": 10002,
                    "message_id": 7002,
                    "time": now_sec,
                    "sender": {"nickname": "主人"},
                    "message": [{"type": "text", "data": {"text": "/status"}}],
                },
                ensure_ascii=False,
            )
        )
        # 别的群：应被 target_group_id 挡掉
        await ws.send(
            json.dumps(
                {
                    "post_type": "message",
                    "message_type": "group",
                    "group_id": 111111,
                    "user_id": 1,
                    "message_id": 1,
                    "time": now_sec,
                    "sender": {"nickname": "别群"},
                    "message": [{"type": "text", "data": {"text": "别群消息"}}],
                },
                ensure_ascii=False,
            )
        )
        # 目标群：正常放行
        await ws.send(
            json.dumps(
                {
                    "post_type": "message",
                    "message_type": "group",
                    "group_id": 100000001,
                    "user_id": 2,
                    "message_id": 2,
                    "time": now_sec,
                    "sender": {"nickname": "阿哲"},
                    "message": [{"type": "text", "data": {"text": "本群消息"}}],
                },
                ensure_ascii=False,
            )
        )
        await asyncio.sleep(0.5)

    async with websockets.serve(fake_handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = OneBot11Client(
            f"ws://127.0.0.1:{port}",
            self_id="10001",
            target_group_id="100000001",
        )
        got: list[IncomingMessage] = []

        async def collect() -> None:
            async for msg in client.events():
                got.append(msg)
                if len(got) >= 2:
                    break

        task = asyncio.create_task(collect())
        await asyncio.wait_for(ready.wait(), timeout=3.0)
        await asyncio.wait_for(task, timeout=3.0)
        await client.close()

        assert [m.is_private for m in got] == [True, False]
        assert got[0].user_id == "10002"
        assert got[0].text == "/status"
        assert got[1].text == "本群消息"


async def test_owner_private_commands_whitelist_mute_and_status(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        shadow_mode=False,
        shadow_log_path=tmp_path / "owner.jsonl",
        owner_ids="10002",
        vision_enabled=False,
        debounce_seconds=30.0,  # 手动 flush，避免定时器抢跑
        min_gap_seconds=0.0,
    )
    channel = NullChannel()
    brain = ScriptedBrain("我也想去爬山")
    l0 = L0Store(":memory:")
    workspace = MemoryWorkspace(tmp_path / "workspace")
    assert workspace.upsert_jargon("赛博梗", "群友口癖") is True
    workspace.write_person("u1", "# 阿哲\n- 爱爬山")
    runtime = WhaleRuntime(settings, channel, brain, l0, workspace=workspace)

    def _private(uid: str, text: str) -> IncomingMessage:
        return IncomingMessage(
            msg_id=f"p_{uid}_{text}",
            group_id="",
            user_id=uid,
            nickname="某人",
            text=text,
            ts_ms=int(time.time() * 1000),
            is_private=True,
        )

    def _group(text: str) -> IncomingMessage:
        return IncomingMessage(
            msg_id=f"g_{text}",
            group_id="100000001",
            user_id="u1",
            nickname="阿哲",
            text=text,
            ts_ms=int(time.time() * 1000),
        )

    async def _flush_manual() -> AgentTurnResult | None:
        if runtime._debounce_task is not None:
            runtime._debounce_task.cancel()
        return await runtime.flush_pending()

    # 1. 陌生人私聊 /mute 与 /status：100% 忽略，不回包、不改状态
    await runtime.handle_incoming(_private("111", "/mute"))
    await runtime.handle_incoming(_private("111", "/status"))
    assert channel.private_sent == []
    assert runtime._muted is False

    # 2. 主人 /mute → 群聊不再外发，但群消息仍进 L0
    await runtime.handle_incoming(_private("10002", "/mute"))
    assert runtime._muted is True
    assert channel.private_sent[-1][0] == "10002"

    before = l0.count()
    await runtime.handle_incoming(_group("周末去爬山吗"))
    result = await _flush_manual()
    assert result is not None and result.reply == "我也想去爬山"
    assert channel.sent == []
    assert l0.count() > before

    # 3. /status 回包含模式、静音与记忆台统计
    await runtime.handle_incoming(_private("10002", "/status"))
    status_text = channel.private_sent[-1][1]
    assert "LIVE" in status_text
    assert "静音：是" in status_text
    assert "记忆台黑话：1 条" in status_text
    assert "群友卡：1 张" in status_text

    # 4. /unmute 后恢复外发
    await runtime.handle_incoming(_private("10002", "/unmute"))
    assert runtime._muted is False
    await runtime.handle_incoming(_group("那到底去不去"))
    result = await _flush_manual()
    assert result is not None
    assert channel.sent == ["我也想去爬山"]

    # 5. /shadow 运行期切换与 /sleep 无整理器时的安全提示
    await runtime.handle_incoming(_private("10002", "/shadow on"))
    assert settings.shadow_mode is True
    await runtime.handle_incoming(_private("10002", "/shadow off"))
    assert settings.shadow_mode is False
    await runtime.handle_incoming(_private("10002", "/sleep"))
    assert "睡眠整理器未启用" in channel.private_sent[-1][1]

    # 6. 有整理器时 /sleep 真的跑一次并汇报新学黑话与更新人数；且整理期间新来的消息不能被清掉
    class FakeSleeper:
        def __init__(self) -> None:
            self.batches: list[int] = []

        async def consolidate(self, batch, *, day_label, batch_size=60):
            self.batches.append(len(batch))
            # 模拟整理异步耗时期间新到一条群消息
            runtime._day_buffer.append(
                ChatMessage("g_during_sleep", int(time.time() * 1000), "u1", "阿哲", "刚新发一句", False)
            )
            return SimpleNamespace(added_jargon=["赛博梗"], updated_people=["u1"])

    fake_sleeper = FakeSleeper()
    runtime.sleeper = fake_sleeper
    await runtime.handle_incoming(_private("10002", "/sleep"))
    sleep_reply = channel.private_sent[-1][1]
    assert "整理完成" in sleep_reply
    assert "新学黑话 1 条" in sleep_reply
    assert "更新群友卡 1 位" in sleep_reply
    assert fake_sleeper.batches and fake_sleeper.batches[0] > 0
    assert [m.msg_id for m in runtime._day_buffer] == ["g_during_sleep"]

    l0.close()


async def test_e2e_fake_onebot_ws_shadow_and_live_modes(tmp_path: Path) -> None:
    received_actions: list[dict[str, Any]] = []
    ready = asyncio.Event()
    got_action = asyncio.Event()

    async def fake_llbot_handler(ws: Any) -> None:
        ready.set()
        now_sec = int(time.time())
        # 连续推送 2 条普通刷屏消息（验证短防抖合并为 1 次大脑调用）+ 1 条 BotA 同类 bot 消息
        events = [
            {
                "post_type": "message",
                "message_type": "group",
                "group_id": 100000001,
                "user_id": 2000100009,
                "message_id": 5001,
                "time": now_sec,
                "sender": {"card": "阿明"},
                "message": [{"type": "text", "data": {"text": "豆包刚又更新了"}}],
            },
            {
                "post_type": "message",
                "message_type": "group",
                "group_id": 100000001,
                "user_id": 2000100009,
                "message_id": 5002,
                "time": now_sec,
                "sender": {"card": "阿明"},
                "message": [{"type": "text", "data": {"text": "新版本双拼还挺顺手"}}],
            },
            {
                "post_type": "message",
                "message_type": "group",
                "group_id": 100000001,
                "user_id": 99999,
                "message_id": 5003,
                "time": now_sec,
                "sender": {"card": "BotA"},
                "message": [{"type": "text", "data": {"text": "BotA机器播报"}}],
            },
        ]
        for ev in events:
            await ws.send(json.dumps(ev, ensure_ascii=False))
            await asyncio.sleep(0.03)

        try:
            async for raw in ws:
                req = json.loads(raw)
                received_actions.append(req)
                if req.get("echo"):
                    await ws.send(
                        json.dumps(
                            {
                                "status": "ok",
                                "retcode": 0,
                                "data": {"message_id": 9001},
                                "echo": req["echo"],
                            }
                        )
                    )
                got_action.set()
        except Exception:
            pass

    async with websockets.serve(fake_llbot_handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        ws_url = f"ws://127.0.0.1:{port}"

        # 1) 验证影子模式：防抖合并后只触发大脑 1 次，写 shadow_log.jsonl，但绝不外发 WS 动作
        shadow_log = tmp_path / "shadow.jsonl"
        settings_shadow = Settings(
            _env_file=None,
            onebot_ws_url=ws_url,
            shadow_mode=True,
            shadow_log_path=shadow_log,
            debounce_seconds=0.15,
            mention_debounce_seconds=0.05,
            bot_nicknames="",  # 先测合并本身
            vision_enabled=False,
        )
        brain = ScriptedBrain("豆包最近更新好勤快呀")
        l0 = L0Store(":memory:")
        client = OneBot11Client(ws_url, self_id="10001", target_group_id="100000001")
        runtime = WhaleRuntime(settings_shadow, client, brain, l0)

        runner_task = asyncio.create_task(runtime.run_forever())
        await asyncio.wait_for(ready.wait(), timeout=3.0)
        await asyncio.sleep(0.45)
        runner_task.cancel()
        try:
            await runner_task
        except asyncio.CancelledError:
            pass
        l0.close()

        assert len(brain.invocations) == 1
        assert len(brain.invocations[0][0]) == 3
        assert received_actions == []  # 影子模式硬闸：0 条外发！
        assert shadow_log.exists()
        logged = json.loads(shadow_log.read_text(encoding="utf-8").splitlines()[0])
        assert logged["shadow_mode"] is True
        assert logged["reply"] == "豆包最近更新好勤快呀"

        # 2) 验证 LIVE 模式：真正经 WebSocket 发出 send_group_msg
        ready.clear()
        settings_live = Settings(
            _env_file=None,
            onebot_ws_url=ws_url,
            shadow_mode=False,
            shadow_log_path=tmp_path / "live.jsonl",
            debounce_seconds=0.12,
            mention_debounce_seconds=0.05,
            bot_nicknames="",
            vision_enabled=False,
        )
        brain_live = ScriptedBrain("豆包听劝起来挺厉害的呀")
        l0_live = L0Store(":memory:")
        client_live = OneBot11Client(ws_url, self_id="10001", target_group_id="100000001")
        runtime_live = WhaleRuntime(settings_live, client_live, brain_live, l0_live)

        runner_task2 = asyncio.create_task(runtime_live.run_forever())
        await asyncio.wait_for(ready.wait(), timeout=3.0)
        await asyncio.wait_for(got_action.wait(), timeout=3.0)
        runner_task2.cancel()
        try:
            await runner_task2
        except asyncio.CancelledError:
            pass
        l0_live.close()

        assert len(received_actions) == 1
        assert received_actions[0]["action"] == "send_group_msg"
        assert received_actions[0]["params"]["message"][0]["data"]["text"] == "豆包听劝起来挺厉害的呀"


def test_parse_onebot_event_json_card_and_mface() -> None:
    card = {
        "app": "com.tencent.structmsg",
        "prompt": "[分享] 快来看看",
        "meta": {
            "news": {
                "title": "【测试】某个很好看的视频",
                "desc": "视频简介占位",
                "tag": "哔哩哔哩",
            }
        },
    }
    event = {
        "post_type": "message",
        "message_type": "group",
        "group_id": 100000001,
        "user_id": 10002,
        "message_id": 9101,
        "time": 1795900000,
        "sender": {"card": "阿哲"},
        "message": [{"type": "json", "data": {"data": json.dumps(card, ensure_ascii=False)}}],
    }
    msg = parse_onebot_event(event, self_id="10001")
    assert msg is not None
    assert msg.text == ""  # text 保持干净
    assert msg.card_summary is not None
    assert msg.card_summary.startswith("[分享卡片] 哔哩哔哩：")
    assert "某个很好看的视频" in msg.card_summary
    assert len(msg.card_summary) <= 120

    # 小程序风格：只有 prompt 也能提取；坏 JSON 静默不崩
    mini = {
        "prompt": "[QQ小程序] 拼好饭",
    }
    mini_event = dict(event)
    mini_event["message"] = [
        {"type": "json", "data": {"data": json.dumps(mini, ensure_ascii=False)}}
    ]
    mini_msg = parse_onebot_event(mini_event, self_id="10001")
    assert mini_msg is not None
    assert mini_msg.card_summary == "[分享卡片] [QQ小程序] 拼好饭"

    broken_event = dict(event)
    broken_event["message"] = [{"type": "json", "data": {"data": "{not valid json"}}]
    broken_msg = parse_onebot_event(broken_event, self_id="10001")
    assert broken_msg is not None
    assert broken_msg.card_summary is None

    # 商城表情：summary 写进文本，避免整条消息变空被忽略
    mface_event = dict(event)
    mface_event["message"] = [{"type": "mface", "data": {"summary": "[笑死]"}}]
    mface_msg = parse_onebot_event(mface_event, self_id="10001")
    assert mface_msg is not None
    assert mface_msg.text == "[笑死]"


async def test_card_summary_enters_media_summary_and_peer_skips(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, shadow_log_path=tmp_path / "shadow.jsonl", vision_enabled=False)
    l0 = L0Store(":memory:")
    runtime = WhaleRuntime(settings, NullChannel(), ScriptedBrain(), l0)
    try:
        inc = IncomingMessage(
            msg_id="card1",
            group_id="100000001",
            user_id="u1",
            nickname="阿哲",
            text="",
            ts_ms=1,
            card_summary="[分享卡片] 哔哩哔哩：某个很好看的视频",
        )
        assert (
            await runtime._enrich_media_summary(inc, is_peer=False)
            == "[分享卡片] 哔哩哔哩：某个很好看的视频"
        )
        assert await runtime._enrich_media_summary(inc, is_peer=True) is None
    finally:
        l0.close()


def test_vision_cache_table_roundtrip_and_busy_timeout(tmp_path: Path) -> None:
    db = tmp_path / "vision.db"
    cache = VisionCache(
        db,
        llm_base_url="http://127.0.0.1:3425/v1",
        llm_api_key="test",
        vision_model="test-model",
    )
    try:
        assert cache.get_cached("missing") is None
        cache.put_cached("sha-abc", "一只橘猫趴在键盘上", 123456)
        assert cache.get_cached("sha-abc") == "一只橘猫趴在键盘上"
    finally:
        cache.close()

    reopened = VisionCache(
        db,
        llm_base_url="http://127.0.0.1:3425/v1",
        llm_api_key="test",
        vision_model="test-model",
    )
    try:
        assert reopened.get_cached("sha-abc") == "一只橘猫趴在键盘上"
    finally:
        reopened.close()


async def test_vision_cache_blocks_local_and_private_ssrf(tmp_path: Path) -> None:
    cache = VisionCache(
        tmp_path / "vision.db",
        llm_base_url="http://127.0.0.1:3425/v1",
        llm_api_key="test",
        vision_model="test-model",
    )
    try:
        for url in (
            "http://127.0.0.1/x.png",
            "http://localhost:8080/x.png",
            "http://192.168.1.10/x.png",
            "http://10.0.0.5/x.png",
            "http://[::ffff:127.0.0.1]/x.png",
        ):
            assert await cache.describe_url(url, ts_ms=1) is None
    finally:
        cache.close()

    # 防重定向型 SSRF：事件钩子必须拦截跳向本机/内网的请求
    import httpx
    import pytest
    from whale2.tools.vision import _reject_unsafe_redirect

    with pytest.raises(httpx.RequestError):
        await _reject_unsafe_redirect(httpx.Request("GET", "http://127.0.0.1:3425/v1/models"))


async def test_manual_sleep_uses_l0_cursor_after_restart(tmp_path: Path) -> None:
    """模拟重启：内存 _day_buffer 为空，但 L0 里有新于游标的群聊。"""
    store = L0Store(":memory:")
    store.set_kv("last_sleep_ts_ms", "1000")
    store.append_many(
        [
            ChatMessage("old", 1000, "u0", "旧人", "游标前的旧消息", False),
            ChatMessage("new1", 2000, "u1", "阿哲", "重启后第一条", False),
            ChatMessage("new2", 3000, "u1", "阿哲", "重启后第二条", False),
        ]
    )
    sleeper = RecordingSleeper()
    settings = Settings(_env_file=None, shadow_log_path=tmp_path / "shadow.jsonl", vision_enabled=False)
    runtime = WhaleRuntime(settings, None, None, store, sleeper=sleeper)  # type: ignore[arg-type]
    try:
        first = await runtime._run_manual_sleep()
        assert "整理完成：2 条群聊" in first
        assert [[m.msg_id for m in batch] for batch in sleeper.batches] == [["new1", "new2"]]
        assert store.get_kv("last_sleep_ts_ms") == "3000"

        second = await runtime._run_manual_sleep()
        assert "无需整理" in second
        assert len(sleeper.batches) == 1
    finally:
        store.close()


async def test_first_sleep_cursor_init_skips_imported_history(tmp_path: Path) -> None:
    """首次无游标：初始化为当前时间，绝不把远古历史库全量送进整理器。"""
    store = L0Store(":memory:")
    store.append_many(
        [ChatMessage(f"legacy{i}", 1000 + i, "u0", "旧人", f"远古消息{i}", False) for i in range(8)]
    )
    sleeper = RecordingSleeper()
    settings = Settings(_env_file=None, shadow_log_path=tmp_path / "shadow.jsonl", vision_enabled=False)
    runtime = WhaleRuntime(settings, None, None, store, sleeper=sleeper)  # type: ignore[arg-type]
    try:
        cursor = store.get_kv("last_sleep_ts_ms")
        assert cursor is not None and int(cursor) > 1_000_000_000_000
        reply = await runtime._run_manual_sleep()
        assert "无需整理" in reply
        assert sleeper.batches == []
    finally:
        store.close()


async def test_sleep_catchup_after_long_gap_and_failure_keeps_cursor(tmp_path: Path) -> None:
    base = datetime(2026, 11, 28, 3, 30, tzinfo=CST)
    cursor_ms = int(base.timestamp() * 1000)
    store = L0Store(":memory:")
    store.set_kv("last_sleep_ts_ms", str(cursor_ms))
    store.append_many(
        [
            ChatMessage("m1", cursor_ms + 60_000, "u1", "阿哲", "昨晚错过的消息一", False),
            ChatMessage("m2", cursor_ms + 120_000, "u2", "小明", "昨晚错过的消息二", False),
        ]
    )
    settings = Settings(_env_file=None, shadow_log_path=tmp_path / "shadow.jsonl", vision_enabled=False)
    sleeper = RecordingSleeper()
    runtime = WhaleRuntime(settings, None, None, store, sleeper=sleeper)  # type: ignore[arg-type]
    try:
        # 30 小时后启动：判定需要补消化并推进游标
        ran = await runtime._catch_up_sleep_if_needed(now=datetime(2026, 11, 29, 10, 0, tzinfo=CST))
        assert ran is True
        assert [[m.msg_id for m in batch] for batch in sleeper.batches] == [["m1", "m2"]]
        assert store.get_kv("last_sleep_ts_ms") == str(cursor_ms + 120_000)

        # 整理失败时游标保持不动，消息不丢
        store.set_kv("last_sleep_ts_ms", str(cursor_ms))
        store.append_many([ChatMessage("m3", cursor_ms + 180_000, "u1", "阿哲", "会失败的一条", False)])
        failing = RecordingSleeper(fail=True)
        runtime_fail = WhaleRuntime(settings, None, None, store, sleeper=failing)  # type: ignore[arg-type]
        reply = await runtime_fail._run_manual_sleep()
        assert "失败" in reply
        assert store.get_kv("last_sleep_ts_ms") == str(cursor_ms)

        # 所有批次在 consolidate 内部吞掉异常（failed_batches == batches_run）同样不得推进游标
        class AllBatchesFailedSleeper:
            async def consolidate(self, batch, *, day_label, batch_size=60):
                return SimpleNamespace(
                    added_jargon=[],
                    updated_people=[],
                    batches_run=1,
                    failed_batches=1,
                )

        runtime_all_fail = WhaleRuntime(settings, None, None, store, sleeper=AllBatchesFailedSleeper())  # type: ignore[arg-type]
        reply_all_fail = await runtime_all_fail._run_manual_sleep()
        assert "失败" in reply_all_fail
        assert store.get_kv("last_sleep_ts_ms") == str(cursor_ms)

        # 启动补消化 48 小时下限保护：10 天前的远古积压被跳过，仅消化近 48 小时新消息
        ancient_store = L0Store(":memory:")
        now_dt = datetime(2026, 11, 30, 10, 0, tzinfo=CST)
        now_ms = int(now_dt.timestamp() * 1000)
        ancient_store.set_kv("last_sleep_ts_ms", str(now_ms - 10 * 86400 * 1000))
        ancient_store.append_many(
            [
                ChatMessage("old_10d", now_ms - 9 * 86400 * 1000, "u1", "旧人", "九天前的消息", False),
                ChatMessage("recent_10h", now_ms - 10 * 3600 * 1000, "u2", "阿哲", "十小时前的消息", False),
            ]
        )
        catchup_sleeper = RecordingSleeper()
        rt_catchup = WhaleRuntime(settings, None, None, ancient_store, sleeper=catchup_sleeper)  # type: ignore[arg-type]
        assert await rt_catchup._catch_up_sleep_if_needed(now=now_dt) is True
        assert [[m.msg_id for m in b] for b in catchup_sleeper.batches] == [["recent_10h"]]
        ancient_store.close()
    finally:
        store.close()


def test_rate_fuse_separates_passive_mentions_and_protects_evening_period() -> None:
    # 13:00 CST 日间段：max_per_day=10 -> 日间/晚间各独立 5 条主动额度
    day_ts = datetime(2026, 11, 30, 13, 0, tzinfo=CST).timestamp()
    evening_ts = datetime(2026, 11, 30, 18, 5, tzinfo=CST).timestamp()
    fuse = RateFuse(max_per_hour=10, max_per_day=10, min_gap_seconds=10.0)

    # 连续 20 次被 @ 被动回复绝不消耗主动额度（仅刷新 min_gap）
    for i in range(20):
        fuse.record_sent(day_ts + i * 20, is_proactive=False)
    assert fuse.check_reason(day_ts + 20 * 20 + 15) is None

    # 打满日间 5 条主动额度后触发 period_limit
    base = day_ts + 1000
    for i in range(5):
        fuse.record_sent(base + i * 20, is_proactive=True)
    assert fuse.check_reason(base + 5 * 20 + 15) == "period_limit"

    # 到了 18:05 晚高峰：独立晚间预算自动解锁，不再被上午透支饿死！
    assert fuse.check_reason(evening_ts) is None


async def test_in_flight_delivery_is_never_cancelled_by_new_messages(tmp_path: Path) -> None:
    """复现并根治根因一：新消息到达时，绝不能拦腰取消正在打字/外发中的上一轮回复。"""
    settings = Settings(
        _env_file=None,
        shadow_mode=False,
        shadow_log_path=tmp_path / "inflight.jsonl",
        debounce_seconds=0.05,
        mention_debounce_seconds=0.02,
        min_gap_seconds=0.0,
        vision_enabled=False,
    )
    channel = NullChannel()
    brain = ScriptedBrain("第一条绝不能被砍死")
    l0 = L0Store(":memory:")
    runtime = WhaleRuntime(settings, channel, brain, l0)

    now_ms = int(time.time() * 1000)
    await runtime.handle_incoming(
        IncomingMessage("m1", "100000001", "u1", "阿哲", "第一句话", now_ms)
    )
    # 立即触发第一轮思考+外发（_deliver_reply 含 >=0.4s 拟人打字延迟）
    if runtime._debounce_task is not None:
        runtime._debounce_task.cancel()
    runtime._trigger_flush()
    await asyncio.sleep(0.1)  # 此时 _flush_task 正在 _deliver_reply 的打字睡眠中

    # 途中突然涌入第二条群聊消息：必须不能取消 _flush_task，而是打脏标记排队
    await runtime.handle_incoming(
        IncomingMessage("m2", "100000001", "u2", "小明", "紧接着第二句", now_ms + 100)
    )
    assert runtime._flush_task is not None
    await asyncio.wait_for(runtime._flush_task, timeout=3.0)

    # 第一条回复必须完整发出并入 L0、入 _recent，且 shadow_log 标 delivered=True
    assert len(channel.sent) >= 1
    assert channel.sent[0] == "第一条绝不能被砍死"
    assert any(m.is_self and m.text == "第一条绝不能被砍死" for m in runtime._recent)
    log_entry = json.loads((tmp_path / "inflight.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert log_entry["delivered"] is True

    # 清理后续防抖定时器
    if runtime._debounce_task is not None:
        runtime._debounce_task.cancel()
    if runtime._flush_task is not None and not runtime._flush_task.done():
        runtime._flush_task.cancel()
    l0.close()


async def test_wait_recheck_stays_silent_when_no_new_message_arrives(tmp_path: Path) -> None:
    """复现并根治根因二：wait 观望期若无任何新消息进来，到期自动潜水，不再逼大脑复读旧梗。"""

    class WaitOnlyBrain:
        def __init__(self) -> None:
            self.calls = 0

        async def process_turn(self, recent_messages, *, addressed_to_self, is_cold_chat=False, before_ts_ms=None):
            self.calls += 1
            return AgentTurnResult(
                decision=PlanDecision(action=PlanAction.WAIT, reason="先蹲一会儿看看"),
                reply=None,
                planner_ms=50,
            )

    settings = Settings(
        _env_file=None,
        shadow_mode=True,
        shadow_log_path=tmp_path / "wait.jsonl",
        debounce_seconds=30.0,
        wait_recheck_seconds=0.05,
        vision_enabled=False,
    )
    brain = WaitOnlyBrain()
    l0 = L0Store(":memory:")
    runtime = WhaleRuntime(settings, NullChannel(), brain, l0)

    now_ms = int(time.time() * 1000)
    await runtime.handle_incoming(
        IncomingMessage("w1", "100000001", "u1", "阿哲", "刚发了张新图", now_ms)
    )
    if runtime._debounce_task is not None:
        runtime._debounce_task.cancel()
    await runtime.flush_pending()
    assert brain.calls == 1

    # 等待 wait_recheck_seconds 到期，期间无新消息 -> 不应再次调用大脑
    await asyncio.sleep(0.15)
    assert brain.calls == 1
    l0.close()


async def test_owner_zero_memorization_menu_numbers_and_chinese(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        shadow_mode=False,
        shadow_log_path=tmp_path / "menu.jsonl",
        owner_ids="10002",
        vision_enabled=False,
    )
    channel = NullChannel()
    l0 = L0Store(":memory:")
    runtime = WhaleRuntime(settings, channel, ScriptedBrain(), l0)

    def _p(uid: str, text: str) -> IncomingMessage:
        return IncomingMessage(f"p_{uid}_{text}", "", uid, "主人", text, int(time.time() * 1000), is_private=True)

    # 陌生人发数字/中文一律静默忽略
    await runtime.handle_incoming(_p("222", "2"))
    await runtime.handle_incoming(_p("222", "？"))
    assert channel.private_sent == []
    assert runtime._muted is False

    # 主人发「？」或随便打个招呼 -> 自动弹 1-6 菜单卡片
    await runtime.handle_incoming(_p("10002", "？"))
    assert "鲸鲸遥控面板" in channel.private_sent[-1][1]
    assert "1 / 状态" in channel.private_sent[-1][1]

    # 数字与中文均可直接控制
    await runtime.handle_incoming(_p("10002", "2"))
    assert runtime._muted is True
    await runtime.handle_incoming(_p("10002", "开麦"))
    assert runtime._muted is False
    await runtime.handle_incoming(_p("10002", "4"))
    assert settings.shadow_mode is True
    await runtime.handle_incoming(_p("10002", "正式"))
    assert settings.shadow_mode is False
    await runtime.handle_incoming(_p("10002", "1"))
    assert "LIVE" in channel.private_sent[-1][1]
    l0.close()


def test_link_decompress_gzip_and_negative_ttl(tmp_path: Path) -> None:
    import gzip
    from whale2.tools.link import _decompress_body, _extract_title

    raw_html = "<html><head><title>B站测试视频_哔哩哔哩_bilibili</title></head></html>".encode("utf-8")
    gz = gzip.compress(raw_html)
    body = _decompress_body(gz, "gzip", max_out_bytes=1024 * 1024)
    assert _extract_title(body.decode("utf-8")) == "B站测试视频_哔哩哔哩_bilibili"

    # 负缓存到期后允许重新抓取，不再永久锁死空标题
    attempts = [0]

    def flaky_fetch(url: str) -> str | None:
        attempts[0] += 1
        return None if attempts[0] == 1 else "<html><title>恢复正常啦</title></html>"

    cache = LinkSummaryCache(tmp_path / "ttl.db", negative_ttl_seconds=0.0, fetcher=flaky_fetch)
    try:
        assert cache.summary_for("https://www.bilibili.com/video/BV1test") is None
        assert cache.summary_for("https://www.bilibili.com/video/BV1test") == "恢复正常啦"
        assert attempts[0] == 2
    finally:
        cache.close()


async def test_feedback_sensor_records_raw_evidence_without_slowing_chat(tmp_path: Path) -> None:
    assert is_feedback_signal("@鲸鲸 记住了你用的是自然码双拼", addressed_to_self=True) is True
    assert is_feedback_signal("记住了明天交作业", addressed_to_self=False) is False

    settings = Settings(
        _env_file=None,
        group_id="100000001",
        self_id="10001",
        shadow_mode=True,
        shadow_log_path=tmp_path / "fb.jsonl",
        debounce_seconds=30.0,
        vision_enabled=False,
    )
    ws = MemoryWorkspace(tmp_path / "ws")
    l0 = L0Store(":memory:")
    runtime = WhaleRuntime(settings, NullChannel(), ScriptedBrain(), l0, workspace=ws)

    now_ms = int(time.time() * 1000)
    runtime._recent.append(
        ChatMessage("s1", now_ms - 5_000, "10001", "鲸鲸", "我用的是自然码呀", True)
    )
    await runtime.handle_incoming(
        IncomingMessage(
            msg_id="g_fb",
            group_id="100000001",
            user_id="10002",
            nickname="阿哲",
            text="记住了你用的是自然码双拼",
            ts_ms=now_ms,
            mentions=["10001"],
        )
    )
    await runtime.handle_incoming(
        IncomingMessage(
            msg_id="g_norm",
            group_id="100000001",
            user_id="111",
            nickname="阿哲",
            text="记住了明天要开会",
            ts_ms=now_ms + 1000,
        )
    )
    if runtime._debounce_task is not None:
        runtime._debounce_task.cancel()

    pending = ws.read_pending_feedback()
    assert len(pending) == 1
    assert "阿哲" in pending[0]
    assert "自然码双拼" in pending[0]
    assert "自然码" in pending[0]
    l0.close()


def test_sticker_picker_ascii_word_boundary_and_ignores_internal_mood(tmp_path: Path) -> None:
    stickers = tmp_path / "STICKERS"
    stickers.mkdir()
    me_img = stickers / "25_me_pointed.png"
    ciallo_img = stickers / "01_greet_ciallo.jpg"
    ai_img = stickers / "30_ai.png"
    for p in (me_img, ciallo_img, ai_img):
        p.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    (stickers / "index.json").write_text(
        json.dumps(
            [
                {"filename": "25_me_pointed.png", "tags": ["我吗", "点名"], "mood": "me"},
                {"filename": "01_greet_ciallo.jpg", "tags": ["哈喽", "ciallo"], "mood": "greet"},
                {"filename": "30_ai.png", "tags": ["ai"], "mood": "tech"},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    picker = StickerPicker(stickers, cooldown_seconds=0.0)
    # 复现 2026-12-01 真实误匹配：内部英文 mood="me" 不应命中 "oh-my-rime"
    assert picker.pick("还是套oh-my-rime现成配置呀", now=1.0) is None
    assert picker.pick("这个gemini太强了", now=2.0) is None
    # 纯 ASCII 标签强制词边界："ai" 不应撞上 "wait"/"main"/"daily"
    assert picker.pick("wait a minute, daily main", now=3.0) is None
    # 中文紧贴英文词依然可以正常命中
    assert picker.pick("哈哈ciallo呀", now=4.0) == ciallo_img
    assert picker.pick("好强的AI啊", now=5.0) == ai_img
    assert picker.pick("是在叫我吗", now=6.0) == me_img


async def test_peer_bot_isolated_from_recent_and_calling_peer_bot_ignored(tmp_path: Path) -> None:
    peer = PeerBotGuard({"BotA", "播报鸭"}, peer_bot_ids={"90001", "90002"}, yield_seconds=8.0)
    assert peer.is_peer_bot("ABotA") is False
    assert peer.is_peer_bot("bota") is True
    assert peer.is_calling_peer_bot("bota gemini现在的生图模型是什么") is True
    assert peer.is_calling_peer_bot("BotA：帮我查一下") is True
    assert peer.is_calling_peer_bot("看下这个", mentions=["90001"]) is True
    assert peer.is_calling_peer_bot("bota今天怎么不说话") is False
    assert peer.is_calling_peer_bot("今天天气不错") is False

    l0 = L0Store(":memory:")
    now_ms = int(time.time() * 1000)
    # 启动前 L0 里最后一条就是播报鸭播报 -> 启动装载 _recent 时必须过滤掉
    l0.append_many(
        [
            ChatMessage("m0", now_ms - 5000, "u1", "阿哲", "先聊两句", False),
            ChatMessage("m_bot0", now_ms - 4000, "90002", "播报鸭 ぼっち", "图寻开局啦", False),
        ]
    )

    settings = Settings(
        _env_file=None,
        group_id="100000001",
        self_id="10001",
        bot_nicknames="BotA,播报鸭",
        bot_user_ids="90001,90002",
        silent_bot_nicknames="播报鸭",
        silent_bot_user_ids="90002",
        shadow_mode=False,
        shadow_log_path=tmp_path / "peer_iso.jsonl",
        debounce_seconds=30.0,
        min_gap_seconds=0.0,
        vision_enabled=False,
    )
    stickers = tmp_path / "STICKERS"
    stickers.mkdir()
    happy_img = stickers / "happy.png"
    happy_img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    (stickers / "index.json").write_text(
        json.dumps([{"filename": "happy.png", "tags": ["好耶"]}], ensure_ascii=False),
        encoding="utf-8",
    )
    channel = NullChannel()
    brain = ScriptedBrain("好耶我也来啦")
    runtime = WhaleRuntime(
        settings,
        channel,
        brain,
        l0,
        sticker_picker=StickerPicker(stickers, cooldown_seconds=0.0),
    )

    assert [m.msg_id for m in runtime._recent] == ["m0"]

    # 1. 播报鸭实时播报：落 L0 归档，但绝不进 _recent，也不触发防抖
    await runtime.handle_incoming(
        IncomingMessage("m_duck", "100000001", "90002", "播报鸭", "恭喜猜中 题目A", now_ms)
    )
    assert all(m.msg_id != "m_duck" for m in runtime._recent)
    assert runtime._debounce_task is None

    # 2. 群友呼叫 BotA 机器人：落 L0 归档，但绝不进 _recent，也不抢答
    await runtime.handle_incoming(
        IncomingMessage("m_call_bota", "100000001", "u2", "小宇", "bota gemini现在的生图模型是什么", now_ms + 1000)
    )
    assert all(m.msg_id != "m_call_bota" for m in runtime._recent)
    assert runtime._debounce_task is None

    # 3. 明确 @鲸鲸 问关于 bota 的话题：仍正常进 _recent 并回复，且发出的表情包记入 shadow_log
    await runtime.handle_incoming(
        IncomingMessage(
            "m_to_whale",
            "100000001",
            "u1",
            "阿哲",
            "你觉得 bota 刚才说的对吗",
            now_ms + 2000,
            mentions=["10001"],
        )
    )
    assert runtime._recent[-1].msg_id == "m_to_whale"
    if runtime._debounce_task is not None:
        runtime._debounce_task.cancel()
    await runtime.flush_pending()

    assert channel.images == [happy_img]
    entry = json.loads((tmp_path / "peer_iso.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert entry["delivered"] is True
    assert entry["sticker"] == "happy.png"
    l0.close()


async def test_shadow_log_records_lookup_and_reply_to_metadata(tmp_path: Path) -> None:
    from whale2.tools.lookup import LookupResult

    class LookupBrain:
        async def process_turn(self, recent_messages, *, addressed_to_self, is_cold_chat=False, before_ts_ms=None):
            return AgentTurnResult(
                decision=PlanDecision(action=PlanAction.REPLY, reason="查到后回应"),
                reply="那个手搓脚本确实厉害呀",
                lookup=LookupResult(query="手搓仙人", source="daily_log", summary="...", found=True),
                planner_ms=800,
                replyer_ms=900,
                used_life_hint=True,
                reply_to_msg_id="m_prev",
            )

    settings = Settings(
        _env_file=None,
        group_id="100000001",
        self_id="10001",
        shadow_mode=True,
        shadow_log_path=tmp_path / "meta.jsonl",
        debounce_seconds=30.0,
        vision_enabled=False,
    )
    l0 = L0Store(":memory:")
    runtime = WhaleRuntime(settings, NullChannel(), LookupBrain(), l0)
    await runtime.handle_incoming(
        IncomingMessage("m_prev", "100000001", "u1", "阿哲", "手搓仙人今天又更新了", int(time.time() * 1000))
    )
    if runtime._debounce_task is not None:
        runtime._debounce_task.cancel()
    await runtime.flush_pending()

    entry = json.loads((tmp_path / "meta.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert entry["lookup"] == {"query": "手搓仙人", "source": "daily_log", "found": True}
    assert entry["reply_to"] == "m_prev"
    assert entry["used_life_hint"] is True
    l0.close()


async def test_flush_skips_self_last_message_and_voice_failure_falls_back_to_text(
    tmp_path: Path,
) -> None:
    class FailingVoiceChannel(NullChannel):
        async def send_group_voice(self, group_id: str, audio_path: Path) -> str | None:
            raise RuntimeError("fake voice encode failed")

    class FakeVoice:
        def should_synthesize(self, text: str, *, force: bool = False) -> bool:
            return True

        async def synthesize(self, text: str) -> Path | None:
            p = tmp_path / "fake.wav"
            p.write_bytes(b"RIFFfake")
            return p

    settings = Settings(
        _env_file=None,
        shadow_mode=False,
        shadow_log_path=tmp_path / "voice_fb.jsonl",
        debounce_seconds=30.0,
        min_gap_seconds=0.0,
        vision_enabled=False,
    )
    channel = FailingVoiceChannel()
    brain = ScriptedBrain("语音失败就降级发文字")
    l0 = L0Store(":memory:")
    runtime = WhaleRuntime(settings, channel, brain, l0, voice=FakeVoice())  # type: ignore[arg-type]

    # 1. 若最近一条已经是自己发的（如外发后被脏标记重触发），flush_pending 必须直接跳过，绝不自己回自己
    now_ms = int(time.time() * 1000)
    runtime._recent.append(
        ChatMessage("self_1", now_ms, "10001", "鲸鲸", "我自己刚说的话", True)
    )
    runtime._pending_addressed = True
    assert await runtime.flush_pending() is None
    assert brain.invocations == []

    # 2. 群友正常发消息触发语音外发，若协议端语音发送失败，必须自动降级发出文字，绝不吞掉回复
    await runtime.handle_incoming(
        IncomingMessage("m1", "100000001", "u1", "阿哲", "@鲸鲸 说句语音", now_ms + 1000, mentions=["10001"])
    )
    if runtime._debounce_task is not None:
        runtime._debounce_task.cancel()
    await runtime.flush_pending()

    assert channel.sent == ["语音失败就降级发文字"]
    entry = json.loads((tmp_path / "voice_fb.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert entry["delivered"] is True
    assert "voice" not in entry
    l0.close()


async def test_onebot11_send_group_image_uses_base64_for_existing_file(tmp_path: Path) -> None:
    import base64

    client = OneBot11Client("ws://127.0.0.1:3001", self_id="10001", target_group_id="100000001")

    class FakeWS:
        def __init__(self) -> None:
            self.payloads: list[dict[str, Any]] = []

        async def send(self, raw: str) -> None:
            req = json.loads(raw)
            self.payloads.append(req)
            fut = client._pending_calls.get(req.get("echo", ""))
            if fut is not None and not fut.done():
                fut.set_result({"status": "ok", "retcode": 0, "echo": req["echo"]})

    fake_ws = FakeWS()
    client._ws = fake_ws  # type: ignore[assignment]

    img = tmp_path / "sticker.png"
    raw_bytes = b"\x89PNG\r\n\x1a\nfake-image-bytes"
    img.write_bytes(raw_bytes)

    await client.send_group_image("100000001", img)
    assert len(fake_ws.payloads) == 1
    sent_file = fake_ws.payloads[0]["params"]["message"][0]["data"]["file"]
    assert sent_file.startswith("base64://")
    assert base64.b64decode(sent_file.removeprefix("base64://")) == raw_bytes

    missing = tmp_path / "missing.png"
    await client.send_group_image("100000001", missing)
    assert fake_ws.payloads[1]["params"]["message"][0]["data"]["file"].startswith("file:///")


async def test_onebot11_send_ack_rejects_offline_and_probe_detects_qq_offline(
    tmp_path: Path,
) -> None:
    import pytest

    client = OneBot11Client("ws://127.0.0.1:3001", self_id="10001", target_group_id="100000001")
    online_flag = {"online": False}

    class FakeOfflineWS:
        async def send(self, raw: str) -> None:
            req = json.loads(raw)
            echo = req.get("echo", "")
            fut = client._pending_calls.get(echo)
            if fut is None or fut.done():
                return
            if req.get("action") == "get_status":
                fut.set_result(
                    {
                        "status": "ok",
                        "retcode": 0,
                        "data": {"online": online_flag["online"], "good": True},
                        "echo": echo,
                    }
                )
            else:
                fut.set_result(
                    {
                        "status": "failed",
                        "retcode": 1200,
                        "wording": "Direct client not logged in",
                        "echo": echo,
                    }
                )

    client._ws = FakeOfflineWS()  # type: ignore[assignment]

    # 1. 文字外发被协议端 retcode=1200 拒绝时必须抛错，绝不假装成功
    with pytest.raises(RuntimeError, match="retcode=1200"):
        await client.send_group_message("100000001", "在吗")

    # 2. 经由 runtime 外发失败时：不记 L0、不扣配额、shadow_log 标 delivered=False 且立刻标 qq_online=False
    settings = Settings(
        _env_file=None,
        group_id="100000001",
        self_id="10001",
        shadow_mode=False,
        shadow_log_path=tmp_path / "offline.jsonl",
        debounce_seconds=30.0,
        min_gap_seconds=0.0,
        vision_enabled=False,
    )
    l0 = L0Store(":memory:")
    runtime = WhaleRuntime(settings, client, ScriptedBrain("我在呀"), l0)
    now_ms = int(time.time() * 1000)
    await runtime.handle_incoming(
        IncomingMessage("m1", "100000001", "u1", "阿哲", "@鲸鲸 在吗", now_ms, mentions=["10001"])
    )
    if runtime._debounce_task is not None:
        runtime._debounce_task.cancel()
    await runtime.flush_pending()

    assert runtime.health.qq_online is False
    assert runtime.ctx.sent_count_today == 0
    assert all(not m.is_self for m in runtime._recent)
    logged = json.loads((tmp_path / "offline.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert logged["delivered"] is False

    # 3. 定时探活识别 online=false -> online=true 恢复，且离线期间跳过冷场破冰
    assert await runtime.scheduler.probe_onebot_health_once() is False
    assert runtime.health.qq_online is False
    assert await runtime.scheduler.maybe_cold_chat() is False

    online_flag["online"] = True
    assert await runtime.scheduler.probe_onebot_health_once() is True
    assert runtime.health.qq_online is True
    l0.close()
