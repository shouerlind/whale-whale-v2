from __future__ import annotations

import json
import time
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
from whale2.runtime.runner import WhaleRuntime
from whale2.runtime.telemetry import DecisionEventRing
from whale2.tools.voice import BreezeVoiceSynthesizer

CST = timezone(timedelta(hours=8))


def test_decision_event_ring_eviction_filtering_and_json_roundtrip() -> None:
    ring = DecisionEventRing(maxlen=4)
    ring.record({"ts": "2026-12-02T10:00:00+08:00", "action": "ignore", "reason": "最早一条"})
    ring.record(
        {
            "ts": "2026-12-02T10:01:00+08:00",
            "action": "reply",
            "reply": "丝之歌今天真发了？",
            "reason": "接话题",
            "latest_input": "阿哲: 丝之歌",
            "lookup": {"query": "丝之歌", "source": "web", "found": True},
        }
    )
    ring.record(
        {
            "ts": "2026-12-02T10:02:00+08:00",
            "action": "ignore",
            "reason": "决策解析失败，默认沉默",
            "latest_input": "小明: 哈哈",
        }
    )
    ring.record(
        {
            "ts": "2026-12-02T10:03:00+08:00",
            "action": "reply",
            "cold_chat": True,
            "reply": "刚路过便利店买了块小蛋糕",
            "reason": "冷场破冰",
        }
    )
    ring.record(
        {
            "ts": "2026-12-02T10:04:00+08:00",
            "action": "wait",
            "reason": "等群友说完",
            "latest_input": "阿哲: 等一下",
        }
    )

    # 容量上限 4：最早一条被淘汰，倒序最新在前
    assert ring.count() == 4
    latest = ring.query(limit=10)
    assert [e["action"] for e in latest] == ["wait", "reply", "ignore", "reply"]
    assert all("seq" in e for e in latest)

    # 按动作、查梗、冷场、仅错误与关键词多维筛选
    assert len(ring.query(action="lookup")) == 1
    assert len(ring.query(action="cold")) == 1
    assert len(ring.query(only_errors=True)) == 1
    assert len(ring.query(query="丝之歌")) == 1
    assert len(ring.query(action="reply", query="小蛋糕")) == 1

    # 可安全 JSON 序列化，且修改返回值不污染环内原始数据
    latest[0]["reason"] = "tampered"
    assert ring.query(limit=1)[0]["reason"] == "等群友说完"
    assert isinstance(json.dumps(latest, ensure_ascii=False), str)


async def test_status_snapshot_fields_and_owner_status_consistency(tmp_path: Path) -> None:
    class _SpyChannel:
        def __init__(self) -> None:
            self.private_sent: list[tuple[str, str]] = []
            self.group_sent: list[str] = []

        async def events(self) -> AsyncIterator[IncomingMessage]:
            if False:
                yield  # pragma: no cover

        async def send_group_message(self, group_id: str, text: str, reply_to: str | None = None):
            self.group_sent.append(text)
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

    class _SimpleBrain:
        async def process_turn(
            self,
            window: list[ChatMessage],
            *,
            addressed_to_self: bool,
            is_cold_chat: bool = False,
            before_ts_ms: int | None = None,
        ) -> AgentTurnResult:
            return AgentTurnResult(
                decision=PlanDecision(action=PlanAction.REPLY, reason="自然接话", confidence=0.9),
                reply="我也觉得",
                planner_ms=10,
                replyer_ms=20,
            )

    ws_dir = tmp_path / "workspace"
    ws = MemoryWorkspace(ws_dir)
    ws.upsert_jargon("csn", "群内鸽子暗号")
    ws.write_person("u1", "# 阿哲\n- 喜欢打游戏")
    ws.daily_dir.mkdir(parents=True, exist_ok=True)
    (ws.daily_dir / "2026-12-01.md").write_text("# 2026-12-01\n- 聊新游戏\n", encoding="utf-8")
    (ws_dir / "HABITS.md").write_text("# HABITS\n- 不要照抄群友开头\n", encoding="utf-8")
    (ws_dir / "HABITS_PENDING.md").write_text(
        "# 待审习惯\n- [h1] 少问这是什么\n- [h2] 晚间更柔和\n", encoding="utf-8"
    )

    l0 = L0Store(":memory:")
    voice = BreezeVoiceSynthesizer(
        enabled=True, api_key="k", voice_id="v", max_per_day=3, probability=0.0
    )
    now_dt = datetime.now(tz=CST)
    voice._sent_ts.append(now_dt.timestamp() - 30.0)

    settings = Settings(
        _env_file=None,
        group_id="100000001",
        self_id="10001",
        shadow_mode=True,
        owner_ids="10002",
        shadow_log_path=tmp_path / "shadow.jsonl",
        max_replies_per_hour=8,
        max_replies_per_day=70,
        vision_enabled=False,
    )
    ch = _SpyChannel()
    rt = WhaleRuntime(settings, ch, _SimpleBrain(), l0, workspace=ws, voice=voice)  # type: ignore[arg-type]
    rt.health.record_llm_success()
    rt.health.record_sleep_result(ok=True, detail="ok")

    await rt.handle_incoming(
        IncomingMessage("m1", "100000001", "u1", "阿哲", "今天天气真好", int(time.time() * 1000))
    )
    if rt._debounce_task is not None:
        rt._debounce_task.cancel()
    await rt.flush_pending()

    snap = rt.get_status_snapshot(now=now_dt + timedelta(seconds=15))
    payload = snap.to_dict()
    assert json.loads(json.dumps(payload, ensure_ascii=False))["group_id"] == "100000001"
    assert snap.uptime_seconds >= 0
    assert snap.shadow_mode is True
    assert snap.quotas["voice_day_used"] == 1
    assert snap.quotas["voice_day_limit"] == 3
    assert snap.memory["jargon_count"] == 1
    assert snap.memory["people_count"] == 1
    assert snap.memory["daily_count"] == 1
    assert snap.memory["habits_count"] == 1
    assert snap.memory["pending_habits_count"] == 2
    assert snap.memory["l0_count"] == 1
    assert snap.recent_decisions_count == 1
    assert rt.decision_ring.query(action="reply")[0]["reply"] == "我也觉得"

    # 主人私聊「状态」指令与快照数据源完全一致
    await rt.handle_incoming(
        IncomingMessage("p1", "", "10002", "阿哲", "状态", int(time.time() * 1000), is_private=True)
    )
    status_reply = ch.private_sent[-1][1]
    assert "SHADOW" in status_reply
    assert "记忆台黑话：1 条" in status_reply
    assert "群友卡：1 张" in status_reply
    assert "相处习惯：1 条（待审 2 条）" in status_reply
    assert "健康：模型正常" in status_reply
    l0.close()
