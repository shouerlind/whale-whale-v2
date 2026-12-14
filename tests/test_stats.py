from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from whale2.eval.stats import compute_stats, render_stats_report
from whale2.legacy_db import ChatMessage
from whale2.memory.store import L0Store

CST = timezone(timedelta(hours=8))


def _write_log(path: Path, rows: list[dict]) -> None:
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows),
        encoding="utf-8",
    )


def test_stats_missing_files_do_not_crash(tmp_path: Path) -> None:
    stats = compute_stats(
        tmp_path / "nope.jsonl",
        tmp_path / "nope.db",
        tmp_path / "ws",
        days=7,
    )
    assert stats["total"] == 0
    assert stats["planner_p50"] == 0
    assert stats["l0_total"] == 0

    report = render_stats_report(stats)
    assert "决策总数   0 次" in report
    assert "L0 原话 0 条" in report
    assert "最近实际发出的回复：无" in report


def test_stats_counts_ratios_and_percentiles(tmp_path: Path) -> None:
    now = datetime(2026, 11, 29, 12, 0, tzinfo=CST)
    rows = [
        {
            "ts": (now - timedelta(hours=1)).isoformat(),
            "shadow_mode": True,
            "addressed": True,
            "action": "reply",
            "reply": "哈哈哈好呀",
            "stale_dropped": False,
            "planner_ms": 100,
            "replyer_ms": 100,
        },
        {
            "ts": (now - timedelta(hours=2)).isoformat(),
            "shadow_mode": False,
            "addressed": True,
            "action": "reply",
            "reply": "这个确实不错",
            "stale_dropped": False,
            "planner_ms": 200,
            "replyer_ms": 200,
        },
        {
            "ts": (now - timedelta(hours=3)).isoformat(),
            "shadow_mode": True,
            "addressed": False,
            "action": "wait",
            "reply": None,
            "stale_dropped": False,
            "planner_ms": 300,
            "replyer_ms": 0,
        },
        {
            "ts": (now - timedelta(minutes=30)).isoformat(),
            "shadow_mode": False,
            "muted": True,
            "addressed": False,
            "action": "reply",
            "reply": "静音期间不该算实际发出",
            "stale_dropped": False,
            "planner_ms": 200,
            "replyer_ms": 200,
        },
        {
            "ts": (now - timedelta(hours=4)).isoformat(),
            "shadow_mode": False,
            "addressed": False,
            "action": "ignore",
            "blocked_by": "min_gap",
        },
        # 时间窗之外，必须被过滤
        {
            "ts": (now - timedelta(days=3)).isoformat(),
            "shadow_mode": False,
            "addressed": True,
            "action": "reply",
            "reply": "太旧了不该统计",
            "planner_ms": 9999,
            "replyer_ms": 9999,
        },
        # 坏时间戳，必须被跳过而不是崩溃
        {"ts": "not-a-time", "action": "reply"},
    ]
    log = tmp_path / "shadow.jsonl"
    _write_log(log, rows)

    stats = compute_stats(log, tmp_path / "nope.db", tmp_path / "ws", days=1, now=now)

    assert stats["total"] == 5
    assert stats["actions"] == {"reply": 3, "wait": 1, "ignore": 1}
    assert stats["action_ratios"]["reply"] == 0.6
    assert stats["action_ratios"]["wait"] == 0.2
    assert stats["action_ratios"]["ignore"] == 0.2
    assert stats["stale_dropped"] == 0
    assert stats["blocked"] == {
        "min_gap": 1,
        "hourly_limit": 0,
        "period_limit": 0,
        "daily_limit": 0,
    }
    assert stats["shadow_true"] == 2
    assert stats["shadow_false"] == 3
    assert stats["addressed_total"] == 2
    assert stats["addressed_replied"] == 2
    assert stats["addressed_reply_rate"] == 1.0

    # planner [100, 200, 200, 300] -> p50=200, p90=270
    # 回复总耗时仅统计 action=="reply"（[200, 400, 400]，不被 wait 的 300 污染）-> p50=400, p90=400
    assert stats["planner_p50"] == 200
    assert stats["planner_p90"] == 270
    assert stats["reply_total_p50"] == 400
    assert stats["reply_total_p90"] == 400

    # 只有 shadow_mode=False 且未静音、未被拦截、reply 非空且未过期丢弃，才算"实际发出"
    assert len(stats["recent_replies"]) == 1
    assert stats["recent_replies"][0]["text"] == "这个确实不错"


def test_stats_recent_replies_sorted_by_exact_datetime(tmp_path: Path) -> None:
    now = datetime(2027, 1, 1, 0, 5, tzinfo=CST)
    rows = [
        {
            "ts": datetime(2026, 12, 31, 23, 59, 50, tzinfo=CST).isoformat(),
            "shadow_mode": False,
            "action": "reply",
            "reply": "跨年前一句",
        },
        {
            "ts": datetime(2027, 1, 1, 0, 1, 10, tzinfo=CST).isoformat(),
            "shadow_mode": False,
            "action": "reply",
            "reply": "新年第一句",
        },
        {
            "ts": datetime(2027, 1, 1, 0, 1, 40, tzinfo=CST).isoformat(),
            "shadow_mode": False,
            "action": "reply",
            "reply": "同分钟更晚一句",
        },
    ]
    log = tmp_path / "year.jsonl"
    _write_log(log, rows)
    stats = compute_stats(log, tmp_path / "nope.db", tmp_path / "ws", days=1, now=now)
    assert [r["text"] for r in stats["recent_replies"]] == [
        "同分钟更晚一句",
        "新年第一句",
        "跨年前一句",
    ]


def test_stats_reads_workspace_and_l0(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "PEOPLE").mkdir(parents=True)
    (ws / "JARGON.md").write_text(
        "# JARGON\n- **赛博梗**：谐音梗\n- **反重力**：AI IDE 工具\n",
        encoding="utf-8",
    )
    (ws / "PEOPLE" / "u1.md").write_text("# 甲", encoding="utf-8")
    (ws / "PEOPLE" / "u2.md").write_text("# 乙", encoding="utf-8")

    l0_path = tmp_path / "l0.db"
    store = L0Store(l0_path)
    try:
        store.append_many([ChatMessage("m1", 1000, "u1", "小明", "你好呀", False)])
    finally:
        store.close()

    stats = compute_stats(tmp_path / "nope.jsonl", l0_path, ws, days=1)
    assert stats["jargon_count"] == 2
    assert stats["people_count"] == 2
    assert stats["l0_total"] == 1


def test_stats_tracks_lookup_media_quote_cold_and_workspace_counts(tmp_path: Path) -> None:
    now = datetime(2026, 12, 1, 20, 0, tzinfo=CST)
    ws = tmp_path / "ws"
    (ws / "DAILY").mkdir(parents=True)
    (ws / "DAILY" / "2026-12-01.md").write_text("- 今天聊了表情包\n", encoding="utf-8")
    (ws / "DAILY" / "2026-11-30.md").write_text("- 昨天折腾输入法\n", encoding="utf-8")
    (ws / "HABITS.md").write_text("# HABITS\n- 被问输入法 → 自然码双拼\n", encoding="utf-8")

    rows = [
        {
            "ts": (now - timedelta(minutes=20)).isoformat(),
            "shadow_mode": False,
            "delivered": True,
            "addressed": True,
            "action": "reply",
            "reply": "昨晚那个手搓脚本确实厉害呀",
            "reply_to": "m_101",
            "sticker": "08_excited_stars.png",
            "lookup": {"query": "手搓仙人", "source": "daily_log", "found": True},
            "planner_ms": 1500,
            "replyer_ms": 1800,
        },
        {
            "ts": (now - timedelta(minutes=10)).isoformat(),
            "shadow_mode": False,
            "delivered": True,
            "cold_chat": True,
            "addressed": False,
            "action": "reply",
            "reply": "大家晚饭吃了啥呀",
            "voice": "tts_1.wav",
            "planner_ms": 1200,
            "replyer_ms": 1400,
        },
        {
            "ts": (now - timedelta(minutes=5)).isoformat(),
            "shadow_mode": False,
            "delivered": False,
            "addressed": False,
            "action": "ignore",
            "blocked_by": "repeat_guard",
            "lookup": {"query": "生僻词", "source": "none", "found": False},
            "planner_ms": 1000,
            "replyer_ms": 900,
        },
    ]
    log = tmp_path / "rich.jsonl"
    _write_log(log, rows)

    stats = compute_stats(log, tmp_path / "nope.db", ws, days=1, now=now)
    assert stats["delivered_count"] == 2
    assert stats["lookup_total"] == 2
    assert stats["lookup_hits"] == 1
    assert stats["lookup_sources"] == {"daily_log": 1, "none": 1}
    assert stats["sticker_count"] == 1
    assert stats["voice_count"] == 1
    assert stats["quote_reply_count"] == 1
    assert stats["cold_chat_total"] == 1
    assert stats["cold_chat_replied"] == 1
    assert stats["repeat_guard_count"] == 1
    assert stats["daily_count"] == 2
    assert stats["habits_count"] == 1

    report = render_stats_report(stats)
    assert "后台查梗   2 次（命中 1 次" in report
    assert "精准引用 1 | 表情 1 | 语音 1 | 冷场 1/1" in report
    assert "大事记 2 天 | 习惯 1 条" in report
