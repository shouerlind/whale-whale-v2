from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from whale2.legacy_db import ChatMessage
from whale2.eval.import_legacy import count_legacy_rows, import_legacy_to_l0
from whale2.memory.life import EphemeralEvent, LifeController, LifeState
from whale2.memory.store import L0Store, tokenize_for_fts
from whale2.memory.workspace import MemoryWorkspace
from whale2.runtime.runner import should_start_cold_chat

CST = timezone(timedelta(hours=8))


def test_tokenize_for_fts_mixed_cjk_and_ascii() -> None:
    toks = tokenize_for_fts("反重力 Antigravity 刚烫到上颚")
    assert "antigravity" in toks
    assert "反重" in toks
    assert "重力" in toks
    assert "烫到" in toks


def test_l0_store_fts_recalls_verbatim_history() -> None:
    store = L0Store(":memory:")
    try:
        store.append_many(
            [
                ChatMessage("m1", 1000, "u1", "小明", "上次说的共同观影方案叫 syncplay", False),
                ChatMessage("m2", 2000, "u2", "小红", "晚上吃什么好呢", False),
                ChatMessage("m3", 3000, "u1", "小明", "syncplay 延迟挺低的", False),
            ]
        )
        hits = store.search("共同观影方案", limit=3)
        assert hits
        assert hits[0].msg_id == "m1"
        assert "syncplay" in hits[0].text
    finally:
        store.close()


def test_l0_runtime_kv_and_messages_since_ordered() -> None:
    store = L0Store(":memory:")
    try:
        assert store.get_kv("last_sleep_ts_ms") is None
        store.set_kv("last_sleep_ts_ms", "1500")
        store.set_kv("last_sleep_ts_ms", "2000")
        assert store.get_kv("last_sleep_ts_ms") == "2000"

        store.append_many(
            [
                ChatMessage("m1", 1000, "u0", "旧人", "旧消息", False),
                ChatMessage("m2", 2000, "u1", "阿哲", "边界消息", False),
                ChatMessage("m3", 3000, "u1", "阿哲", "新消息一", False),
                ChatMessage("m4", 3000, "u2", "小明", "新消息二", False),
                ChatMessage("m5", 4000, "u1", "阿哲", "新消息三", False),
            ]
        )
        first = store.messages_since(2000, limit=2)
        assert [m.msg_id for m in first] == ["m3", "m4"]
        assert all(m.ts_ms > 2000 for m in first)

        rest = store.messages_since(3000, limit=10)
        assert [m.msg_id for m in rest] == ["m5"]
        assert store.messages_since(5000, limit=10) == []
    finally:
        store.close()


def test_workspace_jargon_and_active_people(tmp_path: Path) -> None:
    ws = MemoryWorkspace(tmp_path)
    assert ws.upsert_jargon("赛博梗", "群友口癖谐音梗", source="群内归纳") is True
    assert ws.upsert_jargon("赛博梗", "重复写入应忽略", source="群内归纳") is False

    hits = ws.match_jargon_in_text("哈哈哈哈今天又是赛博梗的一天")
    assert len(hits) == 1
    assert "赛博梗" in hits[0]

    ws.write_person("u100", "# 穗心\n- 喜欢发猫猫图")
    rendered = ws.render_active_people(["u100", "u999"])
    assert "穗心" in rendered
    assert "u999" not in rendered


def test_life_controller_strict_isolation_and_one_mention_burn(tmp_path: Path) -> None:
    now = datetime(2026, 11, 21, 12, 30, tzinfo=CST)
    state_path = tmp_path / "life_state.json"
    init = LifeState(
        schedule_activity="上数字媒体设计课",
        asleep=False,
        ephemeral_events=[
            EphemeralEvent(
                id="evt_hot_food",
                summary="中午在三食堂吃鸡蛋饼烫到了上颚",
                created_at=now - timedelta(minutes=15),
                expires_at=now + timedelta(hours=2),
                consumed=False,
            )
        ],
    )
    state_path.write_text(init.model_dump_json(), encoding="utf-8")

    ctrl = LifeController(state_path)

    # 1. 日常聊别的话题：无论是否被 @，绝不主动暴露课表
    assert ctrl.pull_context_if_asked("这俩猫好像挺可爱", addressed_to_self=False) is None
    assert ctrl.pull_context_if_asked("鲸鲸你看这俩猫", addressed_to_self=True) is None

    # 2. 只有明确被问「在干嘛/上课吗」时，才按需返回当前活动
    hint = ctrl.pull_context_if_asked("鲸鲸你在干嘛呢", addressed_to_self=True)
    assert hint is not None and "数字媒体设计课" in hint

    # 3. 一次性生活事件：普通热聊不释放，冷场只释放一次，标记消费后立刻烧毁并拦住回环
    assert ctrl.peek_fresh_ephemeral_event(is_cold_chat=False, now=now) is None
    ev = ctrl.peek_fresh_ephemeral_event(is_cold_chat=True, now=now)
    assert ev is not None and ev.id == "evt_hot_food"

    assert ctrl.mark_consumed("evt_hot_food", now=now) is True
    assert ctrl.peek_fresh_ephemeral_event(is_cold_chat=True, now=now) is None
    assert ctrl.is_recall_loop_text("中午在三食堂吃鸡蛋饼烫到了上颚，晚上又烫") is True


def test_sync_schedule_sleep_and_daytime(tmp_path: Path) -> None:
    ctrl = LifeController(tmp_path / "life_state.json")

    state = ctrl.sync_schedule(datetime(2026, 11, 29, 2, 0, tzinfo=CST))
    assert state.asleep is True
    assert state.busy_level == "sleeping"
    assert state.schedule_activity == "睡觉"
    assert ctrl.should_block_for_sleep(is_direct_mention=False) is True
    assert ctrl.should_block_for_sleep(is_direct_mention=True) is False

    # 07:30 准点算起床，睡眠保险丝解除
    assert ctrl.sync_schedule(datetime(2026, 11, 29, 7, 30, tzinfo=CST)).asleep is False

    state = ctrl.sync_schedule(datetime(2026, 11, 29, 14, 0, tzinfo=CST))
    assert state.asleep is False
    assert state.busy_level == "busy"
    assert state.schedule_activity == "上课或自习"


def test_sync_schedule_custom_json_and_bad_json_fallback(tmp_path: Path) -> None:
    state_path = tmp_path / "life_state.json"
    (tmp_path / "schedule.json").write_text(
        json.dumps(
            {
                "blocks": [
                    {
                        "start": "23:00",
                        "end": "06:00",
                        "activity": "通宵赶作业",
                        "busy_level": "busy",
                    },
                    {"start": "06:00", "end": "23:00", "activity": "自由活动"},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    ctrl = LifeController(state_path)
    assert (
        ctrl.sync_schedule(datetime(2026, 11, 29, 0, 10, tzinfo=CST)).schedule_activity
        == "通宵赶作业"
    )
    assert (
        ctrl.sync_schedule(datetime(2026, 11, 29, 6, 0, tzinfo=CST)).schedule_activity
        == "自由活动"
    )

    # 坏 JSON 不能炸，静默退回内置大学生作息
    (tmp_path / "schedule.json").write_text("{not json", encoding="utf-8")
    broken = LifeController(state_path)
    assert broken.sync_schedule(datetime(2026, 11, 29, 2, 0, tzinfo=CST)).asleep is True

    # 非法时间格式（如 99:99）同样静默退回内置作息，绝不抛 ValueError
    (tmp_path / "schedule.json").write_text(
        json.dumps([{"start": "99:99", "end": "06:00", "activity": "坏块"}]),
        encoding="utf-8",
    )
    bad_time = LifeController(state_path)
    assert bad_time.sync_schedule(datetime(2026, 11, 29, 2, 0, tzinfo=CST)).asleep is True


def test_sync_schedule_never_leaks_into_normal_chat(tmp_path: Path) -> None:
    ctrl = LifeController(tmp_path / "life_state.json")
    ctrl.sync_schedule(datetime(2026, 11, 29, 14, 0, tzinfo=CST))
    assert ctrl.state.schedule_activity == "上课或自习"

    # 普通闲聊不论是否被 @，都拿不到课表
    assert ctrl.pull_context_if_asked("这俩猫好像挺可爱", addressed_to_self=False) is None
    assert ctrl.pull_context_if_asked("鲸鲸你看这个表情包", addressed_to_self=True) is None

    # 只有明确问近况才按需放行一行
    hint = ctrl.pull_context_if_asked("鲸鲸你在干嘛呢", addressed_to_self=True)
    assert hint is not None and "上课或自习" in hint


def test_cold_chat_gate_blocks_night_quiet_short_and_daily_cap() -> None:
    now = datetime(2026, 11, 29, 15, 0, tzinfo=CST)
    quiet_last = now - timedelta(minutes=40)

    # 满足全部条件：安静 40 分钟、距上次起头 120 分钟、今日 1 次
    assert (
        should_start_cold_chat(
            now,
            last_message_at=quiet_last,
            last_proactive_at=now - timedelta(minutes=120),
            proactive_count_today=1,
        )
        is True
    )

    # 深夜 00:10 一律闭麦
    night = datetime(2026, 11, 29, 0, 10, tzinfo=CST)
    assert (
        should_start_cold_chat(
            night,
            last_message_at=night - timedelta(hours=2),
            last_proactive_at=None,
            proactive_count_today=0,
        )
        is False
    )

    # 23:00 之后也不再冒泡
    late = datetime(2026, 11, 29, 23, 10, tzinfo=CST)
    assert (
        should_start_cold_chat(
            late,
            last_message_at=late - timedelta(hours=2),
            last_proactive_at=None,
            proactive_count_today=0,
        )
        is False
    )

    # 没安静够 25 分钟
    assert (
        should_start_cold_chat(
            now,
            last_message_at=now - timedelta(minutes=10),
            last_proactive_at=None,
            proactive_count_today=0,
        )
        is False
    )

    # 距上次主动起头不足 90 分钟
    assert (
        should_start_cold_chat(
            now,
            last_message_at=quiet_last,
            last_proactive_at=now - timedelta(minutes=30),
            proactive_count_today=1,
        )
        is False
    )

    # 今日已经冒泡 2 次，达到上限
    assert (
        should_start_cold_chat(
            now,
            last_message_at=quiet_last,
            last_proactive_at=now - timedelta(minutes=120),
            proactive_count_today=2,
        )
        is False
    )


def test_import_legacy_idempotent_and_searchable(tmp_path: Path) -> None:
    import sqlite3

    archive = tmp_path / "legacy_archive.db"
    setup_con = sqlite3.connect(archive)
    setup_con.executescript(
        """
        CREATE TABLE events (
            id TEXT, ts INTEGER, group_id TEXT, type TEXT,
            user_id TEXT, nickname TEXT, text TEXT, reply_to TEXT, media_summary TEXT
        );
        CREATE TABLE pending_sends (
            id TEXT, sent_message_id TEXT, finished_at INTEGER, group_id TEXT,
            status TEXT, text TEXT, quote_id TEXT
        );
        """
    )
    setup_con.execute(
        "INSERT INTO events VALUES ('e1', 1700000001000, '100000001', 'message', 'u1', '阿哲', '今晚一起共同观影吧', NULL, NULL)"
    )
    setup_con.execute(
        "INSERT INTO events VALUES ('e2', 1700000002000, '100000001', 'message', 'u2', '小明', '好呀我也来', NULL, NULL)"
    )
    setup_con.execute(
        "INSERT INTO pending_sends VALUES ('p1', 's1', 1700000003000, '100000001', 'sent', '算我一个呀', NULL)"
    )
    setup_con.commit()
    setup_con.close()

    before_stat = archive.stat()
    assert count_legacy_rows(archive, "100000001") == 3

    l0_path = tmp_path / "l0.db"
    first_added = import_legacy_to_l0(archive, l0_path, "100000001", "10001")
    assert first_added == 3

    store = L0Store(l0_path)
    try:
        assert store.count() == 3
        hits = store.search("共同观影", limit=3)
        assert hits
        assert "共同观影" in hits[0].text
    finally:
        store.close()

    # 重复导入必须完全幂等：新增 0 条，总行数不变
    second_added = import_legacy_to_l0(archive, l0_path, "100000001", "10001")
    assert second_added == 0

    store = L0Store(l0_path)
    try:
        assert store.count() == 3
    finally:
        store.close()

    # 冻结库全程零写入
    after_stat = archive.stat()
    assert (after_stat.st_size, after_stat.st_mtime_ns) == (
        before_stat.st_size,
        before_stat.st_mtime_ns,
    )


def test_workspace_daily_digest_search_and_jargon_ascii_boundary(tmp_path: Path) -> None:
    ws = MemoryWorkspace(tmp_path)
    ws.upsert_jargon("WorkBuddy / wb", "群里常用的大模型接口代理工具", source="人工")
    ws.upsert_jargon("豆包鹤", "输入法自动记词梗", source="群内归纳")

    # ASCII 短词条强制词边界："wb" 不应误撞 "newbie" 或 "website"
    assert ws.match_jargon_in_text("newbie looking at website") == []
    assert len(ws.match_jargon_in_text("今天刚切了 wb 代理真快")) == 1
    assert len(ws.match_jargon_in_text("笑死又是豆包鹤")) == 1

    # 超过 40 条词条时 list_jargon_terms 仍保留完整规范词条（不在 40 条处截断）
    for i in range(45):
        ws.upsert_jargon(f"黑话{i:02d}", f"测试释义{i}", source="群内归纳")
    terms = ws.list_jargon_terms(max_terms=150)
    assert len(terms) == 47
    assert "黑话44" in terms

    # DAILY 渲染与检索：按日期倒序只取最近 N 天，忽略非日期文件名
    ws.daily_dir.mkdir(parents=True, exist_ok=True)
    (ws.daily_dir / "notes.md").write_text("- 不应被当作日期大事记\n", encoding="utf-8")
    (ws.daily_dir / "2026-11-29.md").write_text("- 旧事：大家聊爬山\n", encoding="utf-8")
    (ws.daily_dir / "2026-11-30.md").write_text("- 阿明 手搓了输入法增强脚本\n- 群友连刷简单是好女孩\n", encoding="utf-8")
    (ws.daily_dir / "2026-12-01.md").write_text("- 鲸鲸发了 DeepSeek 娘表情包被夸\n", encoding="utf-8")

    digest = ws.render_recent_daily(days=2, max_items_per_day=5)
    assert "【2026-12-01】" in digest
    assert "【2026-11-30】" in digest
    assert "2026-11-29" not in digest
    assert "不应被当作" not in digest

    hits = ws.search_daily("手搓输入法")
    assert hits and "[2026-11-30]" in hits[0] and "阿明" in hits[0]

    # 话题隐式召回：即使没说「昨天/上次」，撞上近 3 天高相关主题也能召回；纯 @鲸鲸 或无关闲聊绝不误触发
    assert "DeepSeek 娘表情包" in ws.turn_daily("最近 DeepSeek 又出新图了", cold=False)
    assert ws.turn_daily("@鲸鲸", cold=False) == ""
    assert ws.turn_daily("今天午饭真好吃呀", cold=False) == ""

    # 人物卡聚焦渲染：主角完整卡置顶，同场其他人压成简卡
    ws.write_person("u_focus", "# 阿明（u_focus）\n\n- 相处尺度：能互损\n- 手搓输入法达人\n- 喜欢磁轴键盘\n")
    ws.write_person("u_other", "# 小白（u_other）\n\n- 相处尺度：温和\n- 爱玩炉石\n- 喜欢喝奶茶\n- 养了一只橘猫\n- 周末爬山\n")
    focused = ws.render_people_for_turn("u_focus", ["u_focus", "u_other"])
    assert "当前搭话对象印象" in focused and "手搓输入法达人" in focused
    assert "同场其他群友简卡" in focused and "爱玩炉石" in focused and "周末爬山" not in focused
    brief = ws.render_person_brief("u_focus", max_notes=2, include_boundary=False)
    assert "手搓输入法达人" in brief and "相处尺度" not in brief


def test_refresh_daily_events_idempotent_prunes_old_and_respects_isolation(tmp_path: Path) -> None:
    state_path = tmp_path / "life_state.json"
    state_path.write_text(
        json.dumps(
            {
                "schedule_activity": "自由活动",
                "asleep": False,
                "busy_level": "normal",
                "ephemeral_events": [
                    {
                        "id": "evt_ancient",
                        "summary": "十天前的鸡蛋饼烫嘴",
                        "created_at": "2026-11-20T12:00:00+08:00",
                        "expires_at": "2026-11-20T15:00:00+08:00",
                        "consumed": True,
                        "consumed_at": "2026-11-20T12:10:00+08:00",
                        "no_recall_loop": True,
                    },
                    {
                        "id": "evt_recent_consumed",
                        "summary": "两天前喝奶茶踩雷",
                        "created_at": "2026-11-29T15:00:00+08:00",
                        "expires_at": "2026-11-29T23:30:00+08:00",
                        "consumed": True,
                        "consumed_at": "2026-11-29T16:00:00+08:00",
                        "no_recall_loop": True,
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    ctrl = LifeController(state_path)
    today = datetime(2026, 12, 1, 10, 0, tzinfo=CST)

    created = ctrl.refresh_daily_events(today, count=2)
    assert len(created) == 2
    assert all(ev.id.startswith("daily_2026-12-01_") for ev in created)
    # 超过 7 天的已过期旧事件自动清理，近 7 天已消费事件保留用于防回环
    ids = {ev.id for ev in ctrl.state.ephemeral_events}
    assert "evt_ancient" not in ids
    assert "evt_recent_consumed" in ids
    assert ctrl.is_recall_loop_text("两天前喝奶茶踩雷好难喝") is True

    # 当天重复调用必须幂等，不再堆砌新条目
    assert ctrl.refresh_daily_events(today + timedelta(hours=3), count=2) == []

    # 普通聊天物理隔离不变；冷场才按需释放，提过即焚
    assert ctrl.peek_fresh_ephemeral_event(is_cold_chat=False, now=today) is None
    first = ctrl.peek_fresh_ephemeral_event(is_cold_chat=True, now=today)
    assert first is not None
    assert ctrl.mark_consumed(first.id, now=today) is True
    assert ctrl.is_recall_loop_text(first.summary) is True
    second = ctrl.peek_fresh_ephemeral_event(is_cold_chat=True, now=today)
    assert second is not None and second.id != first.id


def test_pull_gated_people_and_daily_recall_with_self_cooldown(tmp_path: Path) -> None:
    ws = MemoryWorkspace(tmp_path)
    ws.ensure_initialized()
    ws.write_person(
        "u1",
        "\n".join(
            [
                "# 阿哲（u1）",
                "",
                "- 相处尺度：平时温和聊",
                "- 喜欢折腾磁轴键盘和键帽",
                "- 周末经常去爬山拍风景",
            ]
        ),
    )
    ws.daily_dir.mkdir(parents=True, exist_ok=True)
    (ws.daily_dir / "2026-12-23.md").write_text(
        "# 群聊大事记 · 2026-12-23\n\n"
        "- 阿哲安利了一把新出的磁轴键盘，群里围观手感评测\n"
        "- 大家讨论了周末去海边看日出的路线\n",
        encoding="utf-8",
    )

    # 1. 无关打招呼：人物卡按需拉取必须返回空，绝不强行推送旧卡条目
    assert ws.recall_people_for_turn("u1", ["u1"], query_text="@鲸鲸 Ciallo～") == ""
    assert ws.recall_person_notes("u1", query_text="@鲸鲸 我们和好吧") == []

    # 2. 话题命中时只拉出相关条目
    recalled = ws.recall_people_for_turn("u1", ["u1"], query_text="这把磁轴键盘声音好脆")
    assert "磁轴键盘" in recalled
    assert "爬山" not in recalled
    daily_hit = ws.turn_daily("这把磁轴键盘声音好脆", cold=False)
    assert "磁轴键盘" in daily_hit

    # 3. 机器人自己刚提过的同话题条目，自动进入冷却不再反复念叨
    self_recent = ["你之前安利的那把磁轴键盘手感怎么样"]
    assert ws.recall_people_for_turn(
        "u1",
        ["u1"],
        query_text="磁轴键盘到货啦",
        recent_self_texts=self_recent,
    ) == ""
    cooled_daily = ws.turn_daily("磁轴键盘到货啦", cold=False, recent_self_texts=self_recent)
    assert "磁轴键盘" not in cooled_daily

