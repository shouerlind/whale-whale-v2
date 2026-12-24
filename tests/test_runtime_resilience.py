from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import AsyncIterator

import pytest

from whale2.brain.agent import AgentTurnResult
from whale2.brain.planner import PlanAction, PlanDecision
from whale2.channel.onebot11 import IncomingMessage
from whale2.config import Settings
from whale2.legacy_db import ChatMessage
from whale2.memory.store import L0Store
from whale2.runtime.guards import RateFuse
from whale2.runtime.lock import (
    InstanceLockError,
    ProcessIdentity,
    SingleInstanceLock,
    is_pid_alive,
)
from whale2.runtime.runner import (
    DAILY_COUNTERS_KEY,
    RATE_FUSE_STATE_KEY,
    WhaleRuntime,
)
from whale2.tools.voice import BreezeVoiceSynthesizer

CST = timezone(timedelta(hours=8))


class _DummyChannel:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.closed = False

    async def events(self) -> AsyncIterator[IncomingMessage]:
        if False:
            yield  # pragma: no cover

    async def send_group_message(
        self, group_id: str, text: str, reply_to: str | None = None
    ) -> str | None:
        self.sent.append(text)
        return f"m_{len(self.sent)}"

    async def send_private_message(self, user_id: str, text: str) -> str | None:
        return "pm_1"

    async def send_group_image(self, group_id: str, image_path: Path) -> str | None:
        return "img_1"

    async def send_group_voice(self, group_id: str, audio_path: Path) -> str | None:
        return "voice_1"

    async def close(self) -> None:
        self.closed = True


class _FixedBrain:
    def __init__(self, reply: str = "收到啦") -> None:
        self.reply = reply

    async def process_turn(
        self,
        window: list[ChatMessage],
        *,
        addressed_to_self: bool,
        is_cold_chat: bool = False,
        before_ts_ms: int | None = None,
    ) -> AgentTurnResult:
        return AgentTurnResult(
            decision=PlanDecision(action=PlanAction.REPLY, reason="ok", confidence=0.9),
            reply=self.reply,
            planner_ms=5,
            replyer_ms=5,
        )


def test_single_instance_lock_blocks_live_pid_and_reclaims_stale_pid(tmp_path: Path) -> None:
    assert is_pid_alive(os.getpid()) is True
    assert is_pid_alive(0) is False
    assert is_pid_alive(-1) is False

    lock_file = tmp_path / "whale2.pid"
    first = SingleInstanceLock(lock_file, pid=11111, is_alive_fn=lambda pid: pid == 11111)
    first.acquire()
    assert first.acquired is True
    assert lock_file.exists()

    # 活体进程仍在运行时，第二个实例必须被拒绝，且不得覆盖原锁文件
    second = SingleInstanceLock(lock_file, pid=22222, is_alive_fn=lambda pid: pid == 11111)
    with pytest.raises(InstanceLockError, match="11111"):
        second.acquire()
    assert json.loads(lock_file.read_text(encoding="utf-8"))["pid"] == 11111

    # 模拟 11111 已崩溃退出（死锁残留），第三个实例应自动安全接管
    third = SingleInstanceLock(lock_file, pid=33333, is_alive_fn=lambda pid: pid == 33333)
    third.acquire()
    assert json.loads(lock_file.read_text(encoding="utf-8"))["pid"] == 33333

    # 原失效句柄 release() 绝不能误删新持锁者的锁文件
    first.release()
    assert lock_file.exists()
    assert json.loads(lock_file.read_text(encoding="utf-8"))["pid"] == 33333

    # 持有者正常释放后可重新抢锁，且 release() 幂等
    third.release()
    third.release()
    assert not lock_file.exists()
    third.acquire()
    assert lock_file.exists()
    third.release()


def test_single_instance_lock_reclaims_recycled_windows_pid(tmp_path: Path) -> None:
    """复现 Windows PID 复用：旧锁残留 PID 被浏览器进程复用时，应自动识别并安全接管。"""
    lock_file = tmp_path / "whale2.pid"
    # 1. 旧版锁文件只记录了 pid 和 started_at，但该 PID 已被 msedge.exe 复用
    lock_file.write_text(
        json.dumps({"pid": 27356, "started_at": "2026-12-19T14:40:55+08:00"}),
        encoding="utf-8",
    )

    def _inspect_edge(pid: int) -> ProcessIdentity:
        if pid == 27356:
            return ProcessIdentity(alive=True, create_time_100ns=134100000000000000, image_name="msedge.exe")
        return ProcessIdentity(alive=True, create_time_100ns=134100009990000000, image_name="pythonw.exe")

    lock = SingleInstanceLock(lock_file, pid=31860, inspect_fn=_inspect_edge)
    lock.acquire()
    saved = json.loads(lock_file.read_text(encoding="utf-8"))
    assert saved["pid"] == 31860
    assert saved["image_name"] == "pythonw.exe"
    assert saved["create_time_100ns"] == 134100009990000000

    # 2. 同名 pythonw.exe 但内核创建时间已变（PID 被新 pythonw 复用），同样应安全接管
    def _inspect_reused_python(pid: int) -> ProcessIdentity:
        if pid == 31860:
            return ProcessIdentity(alive=True, create_time_100ns=134100019990000000, image_name="pythonw.exe")
        return ProcessIdentity(alive=True, create_time_100ns=134100029990000000, image_name="pythonw.exe")

    next_lock = SingleInstanceLock(lock_file, pid=40001, inspect_fn=_inspect_reused_python)
    next_lock.acquire()
    assert json.loads(lock_file.read_text(encoding="utf-8"))["pid"] == 40001

    # 3. PID、映像名与内核创建时间完全一致时，说明真是活体鲸鲸，必须坚决拦截双开
    dup_lock = SingleInstanceLock(lock_file, pid=40002, inspect_fn=_inspect_reused_python)
    with pytest.raises(InstanceLockError, match="40001"):
        dup_lock.acquire()

    # 损坏的空锁文件也能被自动接管
    lock_file.write_text("not-valid-pid", encoding="utf-8")
    with SingleInstanceLock(lock_file, pid=44444, is_alive_fn=lambda _: True) as ctx_lock:
        assert ctx_lock.acquired is True
        assert json.loads(lock_file.read_text(encoding="utf-8"))["pid"] == 44444
    assert not lock_file.exists()


def test_rate_fuse_and_voice_state_roundtrip_and_expiry() -> None:
    now = 1_800_000_000.0
    fuse1 = RateFuse(max_per_hour=2, max_per_day=10, min_gap_seconds=60.0)
    fuse1.record_sent(now - 30.0, is_proactive=True)
    fuse1.record_sent(now - 10.0, is_proactive=True)
    snapshot = fuse1.export_state(now=now)
    # 掺入超期时间戳和脏数据，恢复时应自动过滤
    snapshot["sent_ts"] = [now - 90000.0, "bad", *snapshot["sent_ts"]]  # type: ignore[index]

    fuse2 = RateFuse(max_per_hour=2, max_per_day=10, min_gap_seconds=60.0)
    fuse2.load_state(snapshot, now=now)
    assert fuse2.check_reason(now) == "min_gap"
    assert fuse2.check_reason(now + 100.0) == "hourly_limit"

    voice1 = BreezeVoiceSynthesizer(
        enabled=True,
        api_key="fake-key",
        voice_id="voc_1",
        max_per_day=1,
    )
    voice1._sent_ts.append(now - 120.0)
    v_snap = voice1.export_state(now=now)

    voice2 = BreezeVoiceSynthesizer(
        enabled=True,
        api_key="fake-key",
        voice_id="voc_1",
        max_per_day=1,
    )
    voice2.load_state(v_snap, now=now)
    assert voice2.should_synthesize("早上好呀各位", force=True, now=now) is False
    # 超过 24 小时自动释放额度
    assert voice2.should_synthesize("早上好呀各位", force=True, now=now + 86500.0) is True


async def test_runtime_persists_quotas_across_restart_and_resets_next_day(tmp_path: Path) -> None:
    db_path = tmp_path / "v2_l0.db"
    settings = Settings(
        _env_file=None,
        shadow_mode=False,
        l0_db_path=db_path,
        shadow_log_path=tmp_path / "shadow.jsonl",
        min_gap_seconds=120.0,
        max_replies_per_hour=5,
        max_replies_per_day=20,
        vision_enabled=False,
    )
    voice1 = BreezeVoiceSynthesizer(
        enabled=True,
        api_key="fake-key",
        voice_id="voc_1",
        max_per_day=1,
        probability=0.0,
    )
    now_ts = time.time()
    voice1._sent_ts.append(now_ts - 60.0)

    l0_1 = L0Store(db_path)
    rt1 = WhaleRuntime(settings, _DummyChannel(), _FixedBrain(), l0_1, voice=voice1)
    rt1.rate_fuse.record_sent(now_ts - 15.0, is_proactive=True)
    rt1._roll_sent_day()
    rt1._sent_count_today = 3
    now_dt = datetime.now(tz=CST)
    rt1._proactive_day = now_dt.date()
    rt1._proactive_count_today = 1
    rt1._last_proactive_at = now_dt - timedelta(minutes=10)
    rt1._checkin_done_day = now_dt.date()
    rt1._persist_runtime_state(now_dt)
    await rt1.aclose()
    l0_1.close()

    # 模拟进程重启：用同一 SQLite 文件新建实例
    l0_2 = L0Store(db_path)
    voice2 = BreezeVoiceSynthesizer(
        enabled=True,
        api_key="fake-key",
        voice_id="voc_1",
        max_per_day=1,
        probability=0.0,
    )
    rt2 = WhaleRuntime(settings, _DummyChannel(), _FixedBrain(), l0_2, voice=voice2)
    try:
        assert rt2.rate_fuse.check_reason(now_ts) == "min_gap"
        assert rt2._sent_count_today == 3
        assert rt2._proactive_count_today == 1
        assert rt2._last_proactive_at is not None
        assert rt2._checkin_done_day == now_dt.date()
        assert voice2.should_synthesize("今天好困呀", force=True, now=now_ts) is False

        # 模拟跨自然日重启：今日计数与签到标记应自动归零
        rt3 = WhaleRuntime(settings, _DummyChannel(), _FixedBrain(), l0_2)
        rt3._sent_count_today = 0
        rt3._proactive_count_today = 0
        rt3._checkin_done_day = None
        rt3._restore_runtime_state(now=now_dt + timedelta(days=1))
        assert rt3._sent_count_today == 0
        assert rt3._proactive_count_today == 0
        assert rt3._checkin_done_day is None
    finally:
        await rt2.aclose()
        l0_2.close()


async def test_runtime_graceful_aclose_cancels_tasks_checkpoints_wal_and_releases_lock(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "wal_test.db"
    lock_path = tmp_path / "whale2.pid"
    lock = SingleInstanceLock(lock_path, pid=55555, is_alive_fn=lambda pid: pid == 55555)
    lock.acquire()
    assert lock_path.exists()

    l0 = L0Store(db_path)
    l0.append_many([ChatMessage("m1", int(time.time() * 1000), "u1", "阿哲", "测试 WAL", False)])
    channel = _DummyChannel()
    settings = Settings(
        _env_file=None,
        shadow_mode=True,
        l0_db_path=db_path,
        shadow_log_path=tmp_path / "shadow.jsonl",
        pid_lock_path=lock_path,
        vision_enabled=False,
    )
    rt = WhaleRuntime(settings, channel, _FixedBrain(), l0, instance_lock=lock)

    bg_task = asyncio.create_task(asyncio.sleep(3600))
    debounce_task = asyncio.create_task(asyncio.sleep(3600))
    rt._bg_tasks.append(bg_task)
    rt._debounce_task = debounce_task

    checkpoint_calls: list[str] = []
    orig_checkpoint = l0.checkpoint

    def _spy_checkpoint(mode: str = "TRUNCATE"):
        checkpoint_calls.append(mode)
        return orig_checkpoint(mode)

    l0.checkpoint = _spy_checkpoint  # type: ignore[method-assign]

    await rt.aclose()
    # 幂等二次调用也必须安全
    await rt.aclose()

    assert bg_task.cancelled()
    assert debounce_task.cancelled()
    assert channel.closed is True
    assert not lock_path.exists()
    assert len(checkpoint_calls) >= 1
    assert l0.get_kv(RATE_FUSE_STATE_KEY) is not None
    assert l0.get_kv(DAILY_COUNTERS_KEY) is not None
    l0.close()


async def test_delivery_pipeline_retries_transient_not_connected_and_succeeds(tmp_path: Path) -> None:
    from whale2.brain.agent import AgentTurnResult
    from whale2.brain.planner import PlanAction, PlanDecision
    from whale2.runtime.context import GroupContext
    from whale2.runtime.delivery import DeliveryPipeline

    class _FlakyChannel(_DummyChannel):
        def __init__(self, fail_times: int, err_msg: str) -> None:
            super().__init__()
            self.fail_times = fail_times
            self.err_msg = err_msg
            self.attempts = 0
            self.sent_texts: list[str] = []

        async def send_group_message(self, group_id: str, text: str, reply_to: str | None = None) -> str:
            self.attempts += 1
            if self.attempts <= self.fail_times:
                raise RuntimeError(self.err_msg)
            self.sent_texts.append(text)
            return f"msg_{self.attempts}"

    l0 = L0Store(":memory:")
    try:
        settings = Settings(
            _env_file=None,
            shadow_mode=False,
            target_group_id="10001",
            workspace_dir=tmp_path / "ws",
            shadow_log_path=tmp_path / "shadow.jsonl",
            vision_enabled=False,
        )
        ctx = GroupContext(settings, l0)
        turn = AgentTurnResult(
            decision=PlanDecision(action=PlanAction.REPLY, reason="正常接话"),
            reply="重连完再发一遍",
            planner_ms=5000,
            replyer_ms=2000,
        )

        # 1. LLBot 周期重连导致首次报 retcode=1200: Not connected / QQ session changed -> 重试成功且不误标掉线
        for transient_err in (
            "协议端拒绝文字发送(retcode=1200): Not connected",
            "协议端拒绝文字发送(retcode=1200): QQ session changed before the command could be sent",
        ):
            ch_ok = _FlakyChannel(fail_times=1, err_msg=transient_err)
            pipe_ok = DeliveryPipeline(ctx, ch_ok, transient_retry_delays=(0.01, 0.01))
            receipt = await pipe_ok.deliver(turn, trigger_text="测试", is_proactive=True)
            assert receipt.delivered is True
            assert ch_ok.attempts == 2
            assert ch_ok.sent_texts == ["重连完再发一遍"]
            assert ctx.health.qq_online is True

        # 2. 真正的 Not logged in 不做无意义重试，直接上抛并标记 QQ 离线
        ch_logout = _FlakyChannel(fail_times=5, err_msg="协议端拒绝文字发送(retcode=1200): Not logged in")
        pipe_logout = DeliveryPipeline(ctx, ch_logout, transient_retry_delays=(0.01, 0.01))
        raised = False
        try:
            await pipe_logout.deliver(turn, trigger_text="测试", is_proactive=True)
        except RuntimeError:
            raised = True
        assert raised is True
        assert ch_logout.attempts == 1
        assert ctx.health.qq_online is False
    finally:
        l0.close()


async def test_flush_skips_self_tail_before_fuse_block_and_logs_send_fail(tmp_path: Path, capsys) -> None:
    from whale2.brain.agent import AgentTurnResult
    from whale2.brain.planner import PlanAction, PlanDecision
    from whale2.runtime.delivery import DeliveryReceipt, record_turn_decision

    l0 = L0Store(":memory:")
    try:
        shadow_path = tmp_path / "shadow.jsonl"
        settings = Settings(
            _env_file=None,
            shadow_mode=False,
            target_group_id="10001",
            workspace_dir=tmp_path / "ws",
            shadow_log_path=shadow_path,
            min_gap_seconds=60.0,
            vision_enabled=False,
        )
        rt = WhaleRuntime(settings, _DummyChannel(), _FixedBrain(), l0)
        now_ms = int(time.time() * 1000)
        # 模拟刚发完言处于 min_gap 冷却且窗口末尾是机器人自己刚发的消息
        rt.rate_fuse.record_sent(time.time(), is_proactive=True)
        rt.ctx.recent.append(ChatMessage("s1", now_ms, "bot", "鲸鲸", "刚发的回复", True))

        res = await rt.flush_pending()
        assert res is None
        assert not shadow_path.exists()

        # 正式模式外发失败时，控制台应显式标记 [SEND_FAIL] 而非 [REPLY]
        turn = AgentTurnResult(
            decision=PlanDecision(action=PlanAction.REPLY, reason="正常接话"),
            reply="这条没发出去",
            planner_ms=100,
            replyer_ms=200,
        )
        record_turn_decision(
            rt.ctx,
            turn,
            DeliveryReceipt(False),
            latest_input="[10:45:23] 群友: 测试",
            addressed=True,
        )
        captured = capsys.readouterr().out
        assert "[LIVE][SEND_FAIL]" in captured
        await rt.aclose()
    finally:
        l0.close()
