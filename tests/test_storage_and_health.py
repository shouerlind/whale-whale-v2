from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import AsyncIterator

import pytest

from whale2.brain.agent import AgentTurnResult
from whale2.brain.planner import PlanAction, PlanDecision
from whale2.channel.onebot11 import IncomingMessage
from whale2.config import Settings
from whale2.eval.stats import compute_stats
from whale2.legacy_db import ChatMessage
from whale2.memory.store import L0Store
from whale2.memory.workspace import MemoryWorkspace
from whale2.runtime.health import HealthMonitor
from whale2.runtime.runner import WhaleRuntime
from whale2.runtime.storage import (
    DailyShadowLogWriter,
    WorkspaceSnapshotManager,
    cleanup_old_tts_files,
)
from whale2.tools.checkin import BreezeCheckinResult

CST = timezone(timedelta(hours=8))


def test_daily_shadow_log_rotation_cleanup_and_stats_compat(tmp_path: Path) -> None:
    base_log = tmp_path / "shadow_log.jsonl"
    archive_dir = tmp_path / "logs"
    archive_dir.mkdir(parents=True, exist_ok=True)
    # 预置超过 30 天的旧归档，轮转时应自动清理
    expired_log = archive_dir / "shadow-2026-10-15.jsonl"
    expired_log.write_text('{"ts":"2026-10-15T10:00:00+08:00","action":"ignore"}\n', encoding="utf-8")

    writer = DailyShadowLogWriter(base_log, archive_dir=archive_dir, keep_days=30)
    writer.append(
        {
            "ts": "2026-12-01T22:00:00+08:00",
            "shadow_mode": False,
            "action": "reply",
            "reply": "昨晚的回复",
            "planner_ms": 1000,
            "replyer_ms": 1200,
        }
    )
    assert base_log.exists()
    assert not (archive_dir / "shadow-2026-12-01.jsonl").exists()

    # 跨天写入第 2 天记录：昨日文件自动归档，过期 40+ 天归档被清理
    writer.append(
        {
            "ts": "2026-12-02T09:30:00+08:00",
            "shadow_mode": False,
            "action": "ignore",
            "reason": "今天先潜水",
            "planner_ms": 800,
            "replyer_ms": 0,
        }
    )
    assert (archive_dir / "shadow-2026-12-01.jsonl").is_file()
    assert not expired_log.exists()
    assert len(base_log.read_text(encoding="utf-8").splitlines()) == 1

    # stats.py 跨历史分片与当前活跃日志无缝合并统计
    ws = tmp_path / "ws"
    ws.mkdir()
    stats = compute_stats(
        base_log,
        tmp_path / "missing.db",
        ws,
        days=7,
        now=datetime(2026, 12, 2, 12, 0, tzinfo=CST),
    )
    assert stats["total"] == 2
    assert stats["actions"]["reply"] == 1  # type: ignore[index]
    assert stats["actions"]["ignore"] == 1  # type: ignore[index]


def test_cleanup_old_tts_files_respects_keep_days(tmp_path: Path) -> None:
    tts_dir = tmp_path / "tts"
    tts_dir.mkdir()
    now = 1_800_000_000.0
    old_wav = tts_dir / "voice_old.wav"
    old_mp3 = tts_dir / "voice_old.mp3"
    fresh_wav = tts_dir / "voice_fresh.wav"
    unrelated = tts_dir / "readme.txt"
    for p in (old_wav, old_mp3, fresh_wav, unrelated):
        p.write_bytes(b"data")

    old_mtime = now - 9 * 86400.0
    fresh_mtime = now - 2 * 86400.0
    os.utime(old_wav, (old_mtime, old_mtime))
    os.utime(old_mp3, (old_mtime, old_mtime))
    os.utime(unrelated, (old_mtime, old_mtime))
    os.utime(fresh_wav, (fresh_mtime, fresh_mtime))

    removed = cleanup_old_tts_files(tts_dir, keep_days=7, now=now)
    assert removed == 2
    assert not old_wav.exists()
    assert not old_mp3.exists()
    assert fresh_wav.exists()
    assert unrelated.exists()


def test_workspace_snapshot_create_prune_diff_and_restore(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    (ws / "PEOPLE").mkdir(parents=True)
    (ws / "DAILY").mkdir(parents=True)
    (ws / "SOUL.md").write_text("# SOUL\n原始人设\n", encoding="utf-8")
    (ws / "JARGON.md").write_text("# JARGON\n- **csn**：鸽子\n", encoding="utf-8")
    (ws / "PEOPLE" / "1001.md").write_text("# 群友A\n- 喜欢写代码\n", encoding="utf-8")
    (ws / "DAILY" / "2026-12-01.md").write_text("# 大事记\n- 昨晚聊得很开心\n", encoding="utf-8")

    snaps = WorkspaceSnapshotManager(ws, tmp_path / "snapshots", max_snapshots=3)
    base_time = datetime(2026, 12, 2, 3, 30, 0, tzinfo=CST)
    s1 = snaps.create_snapshot(reason="定时整理", now=base_time)
    assert "JARGON.md" in s1.files
    assert "PEOPLE/1001.md" in s1.files

    # 模拟整理后：改坏 JARGON、新增 PEOPLE/2002、删掉 DAILY/2026-12-01
    (ws / "JARGON.md").write_text("# JARGON\n- **csn**：写歪的释义\n", encoding="utf-8")
    (ws / "PEOPLE" / "2002.md").write_text("# 陌生人\n- 误写入\n", encoding="utf-8")
    (ws / "DAILY" / "2026-12-01.md").unlink()

    diffs = {d.rel_path: d for d in snaps.diff_snapshot(s1.snapshot_id)}
    assert diffs["JARGON.md"].status == "modified"
    assert "写歪的释义" in diffs["JARGON.md"].diff_text
    assert diffs["PEOPLE/2002.md"].status == "added"
    assert diffs["DAILY/2026-12-01.md"].status == "deleted"

    # 非法路径穿越必须被拦截，且不得产生多余 pre-restore 快照
    with pytest.raises(ValueError):
        snaps.restore_snapshot(s1.snapshot_id, rel_path="../.env")
    assert len(snaps.list_snapshots()) == 1

    # 单文件回滚只恢复 JARGON.md，且自动留 pre-restore 快照
    changed = snaps.restore_snapshot(
        s1.snapshot_id,
        rel_path="JARGON.md",
        now=base_time + timedelta(seconds=30),
    )
    assert changed == ["JARGON.md"]
    assert "鸽子" in (ws / "JARGON.md").read_text(encoding="utf-8")
    assert (ws / "PEOPLE" / "2002.md").exists()

    # 整批回滚恢复全部状态（含移除多出的受管文件、恢复缺失文件）
    snaps.restore_snapshot(s1.snapshot_id, backup_before_restore=False)
    assert not (ws / "PEOPLE" / "2002.md").exists()
    assert (ws / "DAILY" / "2026-12-01.md").is_file()

    # 超过 max_snapshots=3 时自动淘汰最旧快照
    for idx in range(1, 5):
        snaps.create_snapshot(
            reason=f"extra-{idx}",
            now=base_time + timedelta(minutes=idx),
        )
    all_snaps = snaps.list_snapshots()
    assert len(all_snaps) == 3
    assert all_snaps[0].reason == "extra-4"


def test_health_monitor_thresholds_cooldown_and_reset() -> None:
    clock = [1000.0]
    mon = HealthMonitor(
        llm_failure_threshold=3,
        onebot_disconnect_alert_seconds=300.0,
        alert_cooldown_seconds=3600.0,
        clock=lambda: clock[0],
    )

    assert mon.record_llm_failure("timeout-1") is None
    assert mon.record_llm_failure("timeout-2") is None
    alert1 = mon.record_llm_failure("timeout-3")
    assert alert1 is not None and "连续失败 3 次" in alert1
    # 冷却期内不重复告警
    assert mon.record_llm_failure("timeout-4") is None
    # 恢复后计数清零
    mon.record_llm_success()
    assert mon.llm_consecutive_failures == 0
    clock[0] += 3700.0
    assert mon.record_llm_failure("err-1") is None
    assert mon.record_llm_failure("err-2") is None
    assert mon.record_llm_failure("err-3") is not None

    # OneBot 断连超过 300 秒才告警，重连后重置
    assert mon.record_onebot_disconnected("ws closed") is None
    clock[0] += 120.0
    assert mon.record_onebot_disconnected("still down") is None
    clock[0] += 240.0
    ob_alert = mon.record_onebot_disconnected("still down")
    assert ob_alert is not None and "LLBot" in ob_alert
    mon.record_onebot_connected()
    assert mon.onebot_connected is True

    # 睡眠失败与 Cookie 过期均受冷却保护
    assert mon.record_sleep_result(ok=False, detail="upstream timeout") is not None
    assert mon.record_sleep_result(ok=False, detail="upstream timeout") is None
    assert mon.record_checkin_result(error_kind="network", detail="502") is None
    assert mon.record_checkin_result(error_kind="cookie_expired", detail="401") is not None
    assert mon.record_checkin_result(error_kind="cookie_expired", detail="401") is None
    assert mon.summary()["last_checkin_ok"] is False


async def test_runtime_auto_snapshots_before_sleep_and_alerts_owner_on_failures(
    tmp_path: Path,
) -> None:
    class _SpyChannel:
        def __init__(self) -> None:
            self.private_sent: list[tuple[str, str]] = []

        async def events(self) -> AsyncIterator[IncomingMessage]:
            if False:
                yield  # pragma: no cover

        async def send_group_message(self, group_id: str, text: str, reply_to: str | None = None):
            return "m1"

        async def send_private_message(self, user_id: str, text: str):
            self.private_sent.append((user_id, text))
            return "pm1"

        async def send_group_image(self, group_id: str, image_path: Path):
            return "img1"

        async def send_group_voice(self, group_id: str, audio_path: Path):
            return "v1"

        async def close(self) -> None:
            pass

    class _FlakyBrain:
        async def process_turn(
            self,
            window: list[ChatMessage],
            *,
            addressed_to_self: bool,
            is_cold_chat: bool = False,
            before_ts_ms: int | None = None,
        ) -> AgentTurnResult:
            raise RuntimeError("magpie 502 bad gateway")

    @dataclass
    class _FakeReport:
        added_jargon: list[str]
        updated_people: list[str]
        batches_run: int = 1
        failed_batches: int = 0

    class _FakeSleeper:
        async def consolidate(self, messages, *, day_label: str, batch_size: int = 60):
            return _FakeReport(added_jargon=[], updated_people=[])

    class _ExpiredCheckin:
        async def run_once(self) -> BreezeCheckinResult:
            return BreezeCheckinResult(
                configured=True,
                checked=True,
                claimed=False,
                message="Cookie 已失效(401)",
                error_kind="cookie_expired",
            )

    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir()
    (ws_dir / "SOUL.md").write_text("# SOUL\n测试\n", encoding="utf-8")
    workspace = MemoryWorkspace(ws_dir)
    l0 = L0Store(":memory:")
    now_ms = int(time.time() * 1000)
    l0.append_many([ChatMessage("m_old", now_ms + 100, "u1", "阿哲", "今天聊什么", False)])

    settings = Settings(
        _env_file=None,
        shadow_mode=True,
        owner_ids="10002",
        shadow_log_path=tmp_path / "shadow.jsonl",
        snapshots_dir=tmp_path / "snapshots",
        llm_failure_alert_threshold=2,
        alert_cooldown_seconds=3600.0,
        vision_enabled=False,
    )
    channel = _SpyChannel()
    rt = WhaleRuntime(
        settings,
        channel,  # type: ignore[arg-type]
        _FlakyBrain(),
        l0,
        sleeper=_FakeSleeper(),  # type: ignore[arg-type]
        checkin=_ExpiredCheckin(),  # type: ignore[arg-type]
        workspace=workspace,
    )
    # 1. 睡眠整理前自动备份记忆快照
    count, report, status = await rt._consolidate_from_l0(trigger="手动测试")
    assert count == 1 and report is not None and status == "ok"
    assert rt.snapshots is not None
    assert len(rt.snapshots.list_snapshots()) == 1

    # 2. LLM 连续异常达阈值后触发私聊告警，冷却期内不刷屏
    rt._recent.append(ChatMessage("m_in", now_ms + 200, "u1", "阿哲", "在吗", False))
    for _ in range(3):
        with pytest.raises(RuntimeError):
            await rt.flush_pending()
    llm_alerts = [text for uid, text in channel.private_sent if uid == "10002" and "magpie" in text]
    assert len(llm_alerts) == 1

    # 3. BreezeBlue Cookie 过期私聊告警且冷却去重
    await rt._run_checkin_once()
    await rt._run_checkin_once()
    cookie_alerts = [
        text for uid, text in channel.private_sent if uid == "10002" and "Cookie" in text
    ]
    assert len(cookie_alerts) == 1
    l0.close()


async def test_health_probe_recheck_absorbs_transient_offline_flap(tmp_path: Path) -> None:
    class _FlappingChannel:
        is_connected = True

        def __init__(self) -> None:
            self.calls = 0

        async def events(self) -> AsyncIterator[IncomingMessage]:
            if False:
                yield  # pragma: no cover

        async def get_online_status(self, *, timeout: float = 4.0) -> tuple[bool | None, str | None]:
            self.calls += 1
            if self.calls == 1:
                return False, "QQ 已离线（OneBot get_status online=false）"
            return True, None

        async def send_group_message(self, group_id: str, text: str, reply_to: str | None = None):
            return "m1"

        async def send_private_message(self, user_id: str, text: str):
            return "pm1"

        async def send_group_image(self, group_id: str, image_path: Path):
            return "img1"

        async def send_group_voice(self, group_id: str, audio_path: Path):
            return "v1"

        async def close(self) -> None:
            pass

    class _NoopBrain:
        async def process_turn(self, window, *, addressed_to_self, is_cold_chat=False, before_ts_ms=None):
            return AgentTurnResult(decision=PlanDecision(action=PlanAction.IGNORE, reason="ok"))

    l0 = L0Store(":memory:")
    settings = Settings(
        _env_file=None,
        shadow_mode=True,
        shadow_log_path=tmp_path / "shadow.jsonl",
        vision_enabled=False,
    )
    ch = _FlappingChannel()
    rt = WhaleRuntime(settings, ch, _NoopBrain(), l0)  # type: ignore[arg-type]
    rt.health.record_qq_online_status(online=True)

    result = await rt.scheduler.probe_onebot_health_once(recheck_delay=0.01)
    assert result is True
    assert ch.calls == 2
    assert rt.health.qq_online is True
    assert rt.health.qq_offline_since is None
    l0.close()
