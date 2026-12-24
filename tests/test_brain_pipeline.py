from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from whale2.brain.agent import WhaleAgent
from whale2.brain.planner import (
    PlanAction,
    Planner,
    format_partitioned_chat,
    split_context_window,
    summarize_self_activity,
)
from whale2.brain.replyer import Replyer, is_repetitive_reply, sanitize_reply
from whale2.brain.single_hop import SingleHopBrain
from whale2.brain.sleep import SleepConsolidator, _dedupe_notes
from whale2.legacy_db import ChatMessage, fetch_merged_window, open_legacy_readonly
from whale2.llm import LLMResponse
from whale2.memory.life import LifeController
from whale2.memory.store import L0Store
from whale2.memory.workspace import MemoryWorkspace
from whale2.tools.lookup import LookupService


class FakeLLM:
    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.calls: list[list[dict[str, str]]] = []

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
        self.calls.append(messages)
        content = self._responses.pop(0)
        return LLMResponse(content=content, latency_ms=12, model=model or "fake", usage={})


def test_sanitize_reply_strips_stage_brackets() -> None:
    assert sanitize_reply("（上课，偷偷回）这两只猫好可爱") == "这两只猫好可爱"
    assert sanitize_reply("鲸鲸：乐死我了") == "乐死我了"


def test_sleep_dedupe_notes_enforces_cap_and_removes_duplicates() -> None:
    raw = [
        "- 负责维护双拼方案输入法方案打包",
        "负责维护双拼方案输入法方案打包修复",
        "喜欢用 Gemini 修前端 bug",
        "条目3",
        "条目4",
        "条目5",
        "条目6",
        "条目7",
        "条目8",
        "条目9",
    ]
    out = _dedupe_notes(raw, max_items=8)
    assert len(out) == 8
    assert out[0] == "负责维护双拼方案输入法方案打包"
    assert all("打包修复" not in x for x in out)


async def test_single_hop_brain_returns_reply_in_one_call(tmp_path: Path) -> None:
    ws = MemoryWorkspace(tmp_path)
    (tmp_path / "SOUL.md").write_text("# 鲸鲸\n温柔软糯", encoding="utf-8")
    (tmp_path / "GROUP.md").write_text("# 群风格\n短句", encoding="utf-8")
    life = LifeController(tmp_path / "life_state.json")
    lookup = LookupService(ws, None, web_enabled=False)
    fake_llm = FakeLLM(
        [
            json.dumps(
                {
                    "action": "reply",
                    "reason": "接个轻松的梗",
                    "reply": "（悄悄回）这个听起来还挺可爱的呀",
                }
            )
        ]
    )
    brain = SingleHopBrain(fake_llm, ws, lookup, life, model="fast")
    res = await brain.process_turn(
        [ChatMessage("m1", 1000, "u1", "小明", "刚看到一只超圆的小猫", False)],
        addressed_to_self=False,
    )
    assert res.decision.action == PlanAction.REPLY
    assert res.reply == "这个听起来还挺可爱的呀"
    assert len(fake_llm.calls) == 1


async def test_agent_lookup_then_reply_without_asking_what_is_this(tmp_path: Path) -> None:
    ws = MemoryWorkspace(tmp_path)
    (tmp_path / "SOUL.md").write_text("# 鲸鲸\n南方女生，自然接话", encoding="utf-8")
    (tmp_path / "GROUP.md").write_text("# 群风格\n短句无标点", encoding="utf-8")
    ws.upsert_jargon("反重力", "Google 推出的 AI IDE 工具", source="人工种子")

    life = LifeController(tmp_path / "life_state.json")
    l0 = L0Store(":memory:")
    lookup = LookupService(ws, l0, web_enabled=False)

    fake_llm = FakeLLM(
        [
            # 第 1 次 Planner：决定先后台查「反重力」
            json.dumps(
                {
                    "action": "lookup",
                    "reason": "确认反重力指什么工具",
                    "lookup_query": "反重力",
                    "prefer_history": False,
                    "confidence": 0.9,
                }
            ),
            # 第 2 次 Planner：查到了，决定 reply
            json.dumps(
                {
                    "action": "reply",
                    "reason": "懂了可以接话",
                    "angle": "顺着吐槽反重力切模型方便",
                    "confidence": 0.88,
                }
            ),
            # Replyer 输出（刻意带一个剧本括号测兜底清洗）
            "（上课偷偷回）反重力切模型确实挺顺手的",
        ]
    )

    agent = WhaleAgent(
        Planner(fake_llm, ws, model="fast"),
        Replyer(fake_llm, ws, model="fast"),
        lookup,
        life,
    )
    msgs = [ChatMessage("m1", 1000, "u1", "老王", "今天用反重力重构老爽了", False)]
    res = await agent.process_turn(msgs, addressed_to_self=False)

    assert res.decision.action == PlanAction.REPLY
    assert res.lookup is not None and res.lookup.found is True
    assert res.lookup.source == "jargon"
    assert res.reply == "反重力切模型确实挺顺手的"
    assert res.used_life_hint is False
    # 确认 Replyer 的提示词里没有被硬塞入课表
    replyer_prompt = fake_llm.calls[-1][-1]["content"]
    assert "当前状态" not in replyer_prompt
    l0.close()


async def test_reply_to_index_maps_and_rejects_last_message(tmp_path: Path) -> None:
    ws = MemoryWorkspace(tmp_path)
    (tmp_path / "SOUL.md").write_text("# 鲸鲸\n温柔软糯", encoding="utf-8")
    (tmp_path / "GROUP.md").write_text("# 群风格\n短句", encoding="utf-8")
    life = LifeController(tmp_path / "life_state.json")
    l0 = L0Store(":memory:")
    lookup = LookupService(ws, l0, web_enabled=False)

    fake_llm = FakeLLM(
        [
            json.dumps(
                {
                    "action": "reply",
                    "reason": "接前面那句",
                    "angle": "回应爬山",
                    "reply_to_index": 2,
                }
            ),
            "那我也想去爬山了",
            json.dumps(
                {
                    "action": "reply",
                    "reason": "顺着最后聊",
                    "angle": "附和一句",
                    "reply_to_index": 3,
                }
            ),
            "哈哈确实",
        ]
    )
    agent = WhaleAgent(
        Planner(fake_llm, ws, model="fast"),
        Replyer(fake_llm, ws, model="fast"),
        lookup,
        life,
    )
    msgs = [
        ChatMessage("m1", 1000, "u1", "阿哲", "周末去爬山吗", False),
        ChatMessage("m2", 2000, "u2", "小明", "好啊好啊", False),
        ChatMessage("m3", 3000, "u3", "小红", "我也想去", False),
    ]

    first = await agent.process_turn(msgs, addressed_to_self=False)
    assert first.reply_to_msg_id == "m2"
    planner_prompt = fake_llm.calls[0][-1]["content"]
    assert "[#1]" in planner_prompt and "[#3]" in planner_prompt

    # 指向最后一条（顺着聊）时不允许带引用，避免每条都挂回复尾巴
    second = await agent.process_turn(msgs, addressed_to_self=False)
    assert second.reply_to_msg_id is None
    l0.close()


async def test_sleep_consolidator_updates_jargon_and_filters_recall_loop(tmp_path: Path) -> None:
    ws = MemoryWorkspace(tmp_path)
    life_path = tmp_path / "life_state.json"
    life_path.write_text(
        json.dumps(
            {
                "schedule_activity": "上课",
                "asleep": False,
                "busy_level": "normal",
                "ephemeral_events": [
                    {
                        "id": "e1",
                        "summary": "中午在三食堂吃鸡蛋饼烫到了上颚",
                        "created_at": "2026-11-21T12:15:00+08:00",
                        "expires_at": "2026-11-21T15:00:00+08:00",
                        "consumed": True,
                        "consumed_at": "2026-11-21T12:18:37+08:00",
                        "no_recall_loop": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    life = LifeController(life_path)
    fake_llm = FakeLLM(
        [
            json.dumps(
                {
                    "new_jargon": [{"term": "fm", "meaning": "群里常聊的某种音游/工具缩写"}],
                    "people_updates": [
                        {"user_id": "u42", "nickname": "阿哲", "notes": ["熬夜折腾本地代理"]}
                    ],
                }
            )
        ]
    )
    sleeper = SleepConsolidator(
        fake_llm, ws, life, model="sleep", peer_bot_names={"BotA", "播报鸭"}
    )
    report = await sleeper.consolidate(
        [
            ChatMessage("m1", 1000, "10001", "鲸鲸", "中午在三食堂吃鸡蛋饼烫到了上颚好痛", True),
            ChatMessage("m2", 2000, "u42", "阿哲", "今晚又在折腾 fm 和本地代理", False),
        ]
    )

    assert report.filtered_loop_messages == 1
    assert report.added_jargon == ["fm"]
    assert report.updated_people == ["u42"]
    assert "fm" in ws.load_jargon()
    assert "熬夜折腾本地代理" in ws.read_person("u42")
    # 确认烫嘴复读消息没有被送进睡眠模型，且已知群内机器人说明已注入上下文
    sleep_input = fake_llm.calls[0][-1]["content"]
    assert "鸡蛋饼" not in sleep_input
    assert "[群背景与已知机器人]" in sleep_input
    assert "BOTA" in sleep_input
    assert "播报鸭" in sleep_input


async def test_sleep_consolidator_absorbs_feedback_into_habits_and_clears_queue(
    tmp_path: Path,
) -> None:
    ws = MemoryWorkspace(tmp_path)
    soul_original = "# 鲸鲸\n南方女生"
    (tmp_path / "SOUL.md").write_text(soul_original, encoding="utf-8")
    (tmp_path / "GROUP.md").write_text("# 群风格\n短句", encoding="utf-8")
    ws.append_feedback(
        ts_label="2026-11-30 10:40",
        speaker="阿哲",
        self_reply="我这边自然码打起来挺顺的",
        feedback_text="@鲸鲸 记住了你用的是自然码双拼",
    )
    assert len(ws.read_pending_feedback()) == 1

    life = LifeController(tmp_path / "life_state.json")
    fake_llm = FakeLLM(
        [
            json.dumps(
                {
                    "new_jargon": [],
                    "people_updates": [],
                    "daily_highlights": [],
                    "habits_updates": ["被问用什么输入法 → 我用的是自然码双拼"],
                }
            )
        ]
    )
    sleeper = SleepConsolidator(
        fake_llm, ws, life, model="sleep", peer_bot_names={"BotA", "播报鸭"}
    )
    report = await sleeper.consolidate(
        [ChatMessage("m1", 1000, "u1", "阿哲", "@鲸鲸 记住了你用的是自然码双拼", False)],
        day_label="2026-11-30",
    )

    # 分级把关：睡眠自省只写入 HABITS_PENDING.md，绝不直写 HABITS.md 或改动 SOUL.md
    assert report.pending_habits == ["被问用什么输入法 → 我用的是自然码双拼"]
    assert report.updated_habits == []
    assert ws.load_habits() == []
    assert ws.read_pending_feedback() == []  # 吸收完成后清空待消化反馈
    assert (tmp_path / "SOUL.md").read_text(encoding="utf-8") == soul_original
    pending_items = ws.load_pending_habits()
    assert len(pending_items) == 1
    assert pending_items[0].habit_id == "h1"
    assert pending_items[0].rule == "被问用什么输入法 → 我用的是自然码双拼"
    assert pending_items[0].created_date == "2026-11-30"
    assert "自然码双拼" in pending_items[0].evidence

    # 未审批前：Planner 与 Replyer 都看不到待审规则
    before_llm = FakeLLM(
        [
            json.dumps({"action": "reply", "reason": "自然回应", "angle": "聊聊输入法"}),
            "平常打字顺手就行呀",
        ]
    )
    agent_before = WhaleAgent(
        Planner(before_llm, ws, model="fast"),
        Replyer(before_llm, ws, model="fast"),
        LookupService(ws, None, web_enabled=False),
        life,
    )
    await agent_before.process_turn(
        [ChatMessage("m2", 2000, "u1", "阿哲", "@鲸鲸 你平时怎么打字", False)],
        addressed_to_self=True,
    )
    assert "自然码双拼" not in before_llm.calls[0][-1]["content"]
    assert "自然码双拼" not in before_llm.calls[1][-1]["content"]

    # 人工采纳后：进入 HABITS.md、移出待审，随后自然注入 Planner 和 Replyer
    approved = ws.approve_pending_habit("h1")
    assert approved is not None
    assert ws.load_pending_habits() == []
    assert ws.load_habits() == ["被问用什么输入法 → 我用的是自然码双拼"]

    planner_llm = FakeLLM(
        [
            json.dumps({"action": "reply", "reason": "自然回应", "angle": "答输入法"}),
            "我用的是自然码双拼呀",
        ]
    )
    agent = WhaleAgent(
        Planner(planner_llm, ws, model="fast"),
        Replyer(planner_llm, ws, model="fast"),
        LookupService(ws, None, web_enabled=False),
        life,
        voice_enabled=True,
    )
    res = await agent.process_turn(
        [ChatMessage("m3", 3000, "u1", "阿哲", "@鲸鲸 你说句语音听一下", False)],
        addressed_to_self=True,
    )
    assert res.reply == "我用的是自然码双拼呀"
    assert "自然码双拼" in planner_llm.calls[0][-1]["content"]
    assert "自然码双拼" in planner_llm.calls[1][-1]["content"]
    assert "[语音条提示]" in planner_llm.calls[1][-1]["content"]


async def test_repeat_guard_blocks_proactive_wheel_spinning(tmp_path: Path) -> None:
    assert is_repetitive_reply(
        "万码奔腾这词太贴切啦",
        ["万码奔腾这词太有画面了 我还在原地找键位"],
        threshold=0.55,
    ) is True
    assert is_repetitive_reply(
        "今天天气居然热到穿短袖",
        ["万码奔腾这词太有画面了 我还在原地找键位"],
        threshold=0.55,
    ) is False

    ws = MemoryWorkspace(tmp_path)
    (tmp_path / "SOUL.md").write_text("# 鲸鲸", encoding="utf-8")
    (tmp_path / "GROUP.md").write_text("# 群", encoding="utf-8")
    life = LifeController(tmp_path / "life_state.json")
    fake_llm = FakeLLM(
        [
            json.dumps({"action": "reply", "reason": "接一句", "angle": "聊万码奔腾"}),
            "万码奔腾这词太贴切啦",
        ]
    )
    agent = WhaleAgent(
        Planner(fake_llm, ws, model="fast"),
        Replyer(fake_llm, ws, model="fast"),
        LookupService(ws, None, web_enabled=False),
        life,
    )
    now_ms = 1_796_000_000_000
    res = await agent.process_turn(
        [
            ChatMessage("s1", now_ms - 60_000, "10001", "鲸鲸", "万码奔腾这词太有画面了", True),
            ChatMessage("g1", now_ms, "u1", "阿哲", "1", False),
        ],
        addressed_to_self=False,
    )
    assert res.reply is None
    assert res.blocked_by_fuse == "repeat_guard"
    assert res.decision.action == PlanAction.IGNORE


def test_split_context_window_and_self_activity_prevents_old_topic_hijack() -> None:
    base = 1_796_000_000_000
    msgs = [
        ChatMessage("m1", base, "u1", "阿哲", "", False, media_summary="蓝猫在群主身上睡觉"),
        ChatMessage("m2", base + 60_000, "10001", "鲸鲸", "群主一觉醒来身上趴了一群", True),
        ChatMessage("m3", base + 300_000, "u2", "阿哲", "", False, media_summary="校花的贴身高手更至1.3万章"),
    ]
    bg, fresh = split_context_window(msgs, fresh_seconds=180)
    assert [idx for idx, _ in bg] == [1, 2]
    assert [idx for idx, _ in fresh] == [3]
    assert fresh[0][1].msg_id == "m3"

    rendered = format_partitioned_chat(msgs, numbered=True)
    bg_pos = rendered.index("[更早的群聊背景")
    fresh_pos = rendered.index("[刚才新冒出来的消息")
    assert bg_pos < rendered.index("[#1]") < rendered.index("[#2]") < fresh_pos < rendered.index("[#3]")

    activity = summarize_self_activity(msgs)
    assert "过去 10 分钟内你已发言 1 次" in activity
    assert "240 秒" in activity


def test_legacy_archive_readonly_and_merged_window(tmp_path: Path) -> None:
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
    for i in range(45):
        setup_con.execute(
            "INSERT INTO events VALUES (?, ?, '100000001', 'message', 'u1', '阿哲', ?, NULL, NULL)",
            (f"e{i}", 1_700_000_000_000 + i * 1000, f"群聊消息 {i}"),
        )
    for i in range(10):
        setup_con.execute(
            "INSERT INTO pending_sends VALUES (?, ?, ?, '100000001', 'sent', ?, NULL)",
            (f"p{i}", f"s{i}", 1_700_000_000_500 + i * 2000, f"鲸鲸回复 {i}"),
        )
    setup_con.commit()
    setup_con.close()

    con = open_legacy_readonly(archive)
    try:
        # 验证四层只读保护：任何写入尝试必抛 OperationalError
        with pytest.raises(sqlite3.OperationalError):
            con.execute("CREATE TABLE should_fail (x INT)")

        msgs = fetch_merged_window(
            con,
            group_id="100000001",
            self_id="10001",
            before_ts_ms=9_999_999_999_999,
            limit=50,
        )
        assert len(msgs) == 50
        # 必须按时间升序
        assert all(msgs[i].ts_ms <= msgs[i + 1].ts_ms for i in range(len(msgs) - 1))
        # 验证确实合并进了她自己的发送记录
        assert any(m.is_self for m in msgs)
    finally:
        con.close()


async def test_daily_digest_injected_into_brain_and_sleep_merges_same_day(tmp_path: Path) -> None:
    ws = MemoryWorkspace(tmp_path)
    (tmp_path / "SOUL.md").write_text("# 鲸鲸", encoding="utf-8")
    (tmp_path / "GROUP.md").write_text("# 群", encoding="utf-8")
    ws.daily_dir.mkdir(parents=True, exist_ok=True)
    (ws.daily_dir / "2026-12-01.md").write_text(
        "# 群聊大事记 · 2026-12-01\n\n- 早上群友一起折腾双拼辅助码\n",
        encoding="utf-8",
    )

    life = LifeController(tmp_path / "life_state.json")
    # 1. 同一天再跑一次睡眠整理时，必须增量合并而非覆盖早上的大事记
    sleep_llm = FakeLLM(
        [
            json.dumps(
                {
                    "new_jargon": [],
                    "people_updates": [],
                    "daily_highlights": ["晚上大家开始聊 DeepSeek 娘表情包"],
                }
            )
        ]
    )
    sleeper = SleepConsolidator(sleep_llm, ws, life, model="sleep")
    await sleeper.consolidate(
        [ChatMessage("m1", 1000, "u1", "阿哲", "这表情包真可爱", False)],
        day_label="2026-12-01",
    )
    daily_text = (ws.daily_dir / "2026-12-01.md").read_text(encoding="utf-8")
    assert "双拼辅助码" in daily_text
    assert "DeepSeek 娘表情包" in daily_text

    # 2. Planner 与 Replyer 都会注入精简近两日大事记，实现跨天记事闭环
    chat_llm = FakeLLM(
        [
            json.dumps({"action": "reply", "reason": "接昨天梗", "angle": "提一句昨晚表情包"}),
            "昨晚那套表情包确实好玩呀",
        ]
    )
    agent = WhaleAgent(
        Planner(chat_llm, ws, model="fast"),
        Replyer(chat_llm, ws, model="fast"),
        LookupService(ws, None, web_enabled=False),
        life,
    )
    res = await agent.process_turn(
        [ChatMessage("m2", 2000, "u1", "阿哲", "昨天那个表情包还有吗", False)],
        addressed_to_self=False,
    )
    assert res.reply == "昨晚那套表情包确实好玩呀"
    assert "[近两日群聊大事记" in chat_llm.calls[0][-1]["content"]
    assert "DeepSeek 娘表情包" in chat_llm.calls[0][-1]["content"]
    assert "[近两日群聊大事记" in chat_llm.calls[1][-1]["content"]


async def test_cold_chat_propagates_to_planner_replyer_burns_life_event_and_skips_quote(
    tmp_path: Path,
) -> None:
    ws = MemoryWorkspace(tmp_path)
    (tmp_path / "SOUL.md").write_text("# 鲸鲸", encoding="utf-8")
    (tmp_path / "GROUP.md").write_text("# 群", encoding="utf-8")
    life = LifeController(tmp_path / "life_state.json")
    now = datetime.now(tz=timezone(timedelta(hours=8)))
    life.refresh_daily_events(now, count=1)
    fresh = life.peek_fresh_ephemeral_event(is_cold_chat=True, now=now)
    assert fresh is not None

    # 1. 冷场时 Planner 若误返回 wait，必须自动降级为 ignore
    wait_llm = FakeLLM([json.dumps({"action": "wait", "reason": "再等等"})])
    agent_wait = WhaleAgent(
        Planner(wait_llm, ws, model="fast"),
        Replyer(wait_llm, ws, model="fast"),
        LookupService(ws, None, web_enabled=False),
        life,
    )
    res_wait = await agent_wait.process_turn(
        [ChatMessage("m1", 1000, "u1", "阿哲", "半小时前的旧消息", False)],
        addressed_to_self=False,
        is_cold_chat=True,
    )
    assert res_wait.decision.action == PlanAction.IGNORE
    assert "[冷场主动冒泡机会]" in wait_llm.calls[0][-1]["content"]

    # 2. 冷场起头成功：注入一次性小事并立刻烧毁，且绝不引用半小时前的旧消息
    reply_llm = FakeLLM(
        [
            json.dumps(
                {
                    "action": "reply",
                    "reason": "安静很久冒个泡",
                    "angle": "分享刚发生的小事",
                    "reply_to_index": 1,
                }
            ),
            "刚发生件好玩的小事跟你们说呀",
        ]
    )
    agent_ok = WhaleAgent(
        Planner(reply_llm, ws, model="fast"),
        Replyer(reply_llm, ws, model="fast"),
        LookupService(ws, None, web_enabled=False),
        life,
    )
    res_ok = await agent_ok.process_turn(
        [
            ChatMessage("m1", 1000, "u1", "阿哲", "半小时前的旧消息", False),
            ChatMessage("m2", 2000, "u2", "阿哲", "嗯嗯", False),
        ],
        addressed_to_self=False,
        is_cold_chat=True,
    )
    assert res_ok.reply == "刚发生件好玩的小事跟你们说呀"
    assert res_ok.used_life_hint is True
    assert res_ok.reply_to_msg_id is None
    assert fresh.summary in reply_llm.calls[1][-1]["content"]
    # 提过即焚：再次冷场不能再拿到同一条
    assert life.peek_fresh_ephemeral_event(is_cold_chat=True, now=now) is None


def test_extract_json_object_repairs_missing_key_quote_and_time_injection(tmp_path: Path) -> None:
    from whale2.brain.planner import format_cst_now
    from whale2.llm import extract_json_object

    # 复现 2026-12-02 真实日志中的畸形 JSON（中文逗号后漏左引号 / 夹杂星号）
    raw1 = '{"action":"ignore","reason":"小众站点话题插不上嘴，安静看戏",confidence":0.6,"angle":""}'
    raw2 = '{"action":"ignore","reason":"小晴自言自语，阿明的怨言无人接",*"angle":"","confidence":0.7}'
    assert extract_json_object(raw1)["action"] == "ignore"
    assert extract_json_object(raw1)["confidence"] == 0.6
    assert extract_json_object(raw2)["angle"] == ""

    cst_str = format_cst_now(datetime(2026, 12, 2, 12, 20, tzinfo=timezone(timedelta(hours=8))))
    assert "2026年12月02日" in cst_str
    assert "星期三" in cst_str


async def test_extract_json_repairs_real_dec03_to_06_sleep_and_planner_glitches(
    tmp_path: Path,
) -> None:
    from whale2.llm import extract_json_object

    # 1. 12-03/05 真实 Planner 新变体坏 JSON（多余引号逗号、布尔尾引号、漏键名、中文杂字）
    p1 = '{"action":"ignore","reason":"两图连发，无自然捧哏角度",", "angle":"","lookup_query":"","prefer_history":false","confidence":0.7}'
    p2 = '{"action":"ignore","reason":"纯整活图，潜水看戏",": "","lookup_query":"","prefer_history":false,"confidence":0.72}'
    p3 = '{"action":"ignore","reason":"斗图调侃，潜水看戏",":""}'
    p4 = '{"action":"ignore","reason":"群友互怼复读",情绪"angle":"","lookup_query":"","prefer_history":false,"confidence":0.8}'
    for raw in (p1, p2, p3, p4):
        parsed = extract_json_object(raw)
        assert parsed["action"] == "ignore"

    # 2. 12-03/05/06 真实睡眠整理长 JSON：数组行间漏逗号 + 字符串内裸换行 + 尾随逗号 + 截断闭合
    sleep_missing_comma = (
        '{\n'
        '  "new_jargon": [\n'
        '    {"term": "agy", "meaning": "反重力的简称"}\n'
        '    {"term": "国模", "meaning": "国产大模型的简称",\n'
        '  ],\n'
        '  "people_updates": [\n'
        '    {\n'
        '      "user_id": "u1",\n'
        '      "nickname": "阿哲",\n'
        '      "merged_notes": [\n'
        '        "喜欢折腾本地代理"\n'
        '        "最近在玩\n双拼输入法"\n'
        '      ]\n'
        '    }\n'
        '  ]\n'
    )
    sleep_obj = extract_json_object(sleep_missing_comma)
    assert [x["term"] for x in sleep_obj["new_jargon"]] == ["agy", "国模"]
    assert len(sleep_obj["people_updates"][0]["merged_notes"]) == 2
    assert "双拼输入法" in sleep_obj["people_updates"][0]["merged_notes"][1]

    # 3. Planner 容错：action 被模型误写成 "reply_to_index" 时自动纠正为 PlanAction.REPLY
    ws = MemoryWorkspace(tmp_path)
    fake_llm = FakeLLM(
        [
            json.dumps(
                {
                    "action": "reply_to_index",
                    "reason": "接好友号话题",
                    "angle": "表示先加好友再进房",
                    "confidence": 0.85,
                }
            )
        ]
    )
    decision, _ = await Planner(fake_llm, ws, model="fast").decide(
        [ChatMessage("m1", 1000, "u1", "阿哲", "好友号 12345 先加我", False)],
        addressed_to_self=False,
    )
    assert decision.action == PlanAction.REPLY
    assert "先加好友" in decision.angle


def test_extract_json_preserves_numeric_string_user_id_and_repairs_bare_literals() -> None:
    from whale2.llm import extract_json_object

    # 复现 2026-12-13 日志 batch 1/5/6/13：含 10 位纯数字 QQ 号，且后半段存在行间漏逗号/截断而触发修复器
    sleep_with_numeric_qq = (
        '{\n'
        '  "new_jargon": [\n'
        '    {\n'
        '      "term": "小狐狸",\n'
        '      "meaning": "安卓 Rime 前端 Foxy，可自定义主题和输入方案"\n'
        '    }\n'
        '  ],\n'
        '  "people_updates": [\n'
        '    {\n'
        '      "user_id": "2000100001",\n'
        '      "nickname": "小宇",\n'
        '      "merged_notes": [\n'
        '        "喜欢折腾输入法"\n'
        '        "常聊耳机性价比"\n'
        '      ]\n'
        '    },\n'
        '    {\n'
        '      "user_id": "2000100002",\n'
        '      "nickname": "老周",\n'
        '      "merged_notes": ["偶尔打趣群友", "true", "false", "null", "-12.5"]\n'
        '    }\n'
        '  ]\n'
    )
    parsed = extract_json_object(sleep_with_numeric_qq)
    assert parsed["new_jargon"][0]["term"] == "小狐狸"
    assert [p["user_id"] for p in parsed["people_updates"]] == ["2000100001", "2000100002"]
    assert parsed["people_updates"][0]["nickname"] == "小宇"
    assert parsed["people_updates"][0]["merged_notes"] == ["喜欢折腾输入法", "常聊耳机性价比"]
    assert parsed["people_updates"][1]["merged_notes"][1:] == ["true", "false", "null", "-12.5"]

    # 裸布尔/null/数字（含负数和数组元素）后面误粘孤立引号仍应修补成功
    bare_glitches = (
        '{"flag": false", "empty": null", "score": -12.5", '
        '"nums": [10", 20], "qq": "2000100001"}'
    )
    fixed = extract_json_object(bare_glitches)
    assert fixed == {
        "flag": False,
        "empty": None,
        "score": -12.5,
        "nums": [10, 20],
        "qq": "2000100001",
    }


async def test_sleep_consolidator_retries_once_on_parse_error_and_logs_diagnostics(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = MemoryWorkspace(tmp_path)
    life = LifeController(tmp_path / "life_state.json")

    class _RichFakeLLM:
        def __init__(self, responses: list[LLMResponse]) -> None:
            self._responses = list(responses)
            self.call_count = 0

        async def chat(self, messages, **kwargs) -> LLMResponse:
            self.call_count += 1
            return self._responses.pop(0)

    msgs = [ChatMessage("m1", 1000, "2000100001", "小宇", "小狐狸换皮肤真好用", False)]

    # 1) 首次遇到 30 字符截断残片，重试 1 次后恢复成功
    llm_recover = _RichFakeLLM(
        [
            LLMResponse(
                content='{\n  "new_jargon": [\n    {"term',
                latency_ms=800,
                model="sleep",
                usage={"completion_tokens": 4096},
                finish_reason="length",
            ),
            LLMResponse(
                content=json.dumps(
                    {
                        "new_jargon": [{"term": "小狐狸", "meaning": "安卓 Rime 前端 Foxy"}],
                        "people_updates": [
                            {
                                "user_id": "2000100001",
                                "nickname": "小宇",
                                "merged_notes": ["在折腾小狐狸输入法皮肤"],
                            }
                        ],
                        "daily_highlights": ["群友讨论小狐狸输入法主题"],
                    },
                    ensure_ascii=False,
                ),
                latency_ms=420,
                model="sleep",
                usage={"completion_tokens": 96},
                finish_reason="stop",
            ),
        ]
    )
    sleeper = SleepConsolidator(llm_recover, ws, life, model="sleep")
    report = await sleeper.consolidate(msgs, day_label="2026-12-13", batch_size=35)
    assert llm_recover.call_count == 2
    assert report.batches_run == 1
    assert report.failed_batches == 0
    assert report.latency_ms == 1220
    assert report.added_jargon == ["小狐狸"]
    assert report.updated_people == ["2000100001"]
    out_recover = capsys.readouterr().out
    assert "parse retry" in out_recover
    assert "len=30" in out_recover
    assert "finish='length'" in out_recover
    assert "comp_tokens=4096" in out_recover

    # 2) 连续两次均为极短截断残片，不无限重试，计入 failed_batches 并打印诊断信息
    llm_fail = _RichFakeLLM(
        [
            LLMResponse(
                content='{\n  "new_jargon": [],\n  "people_updates":',
                latency_ms=500,
                model="sleep",
                usage={"completion_tokens": 18},
                finish_reason="stop",
            ),
            LLMResponse(
                content='{\n  "new_jargon": [\n    {"term',
                latency_ms=600,
                model="sleep",
                usage={"completion_tokens": 12},
                finish_reason="stop",
            ),
        ]
    )
    sleeper_fail = SleepConsolidator(llm_fail, ws, life, model="sleep")
    report_fail = await sleeper_fail.consolidate(msgs, day_label="2026-12-13", batch_size=35)
    assert llm_fail.call_count == 2
    assert report_fail.batches_run == 1
    assert report_fail.failed_batches == 1
    out_fail = capsys.readouterr().out
    assert "parse retry" in out_fail
    assert "parse error" in out_fail
    assert "finish='stop'" in out_fail
    assert "comp_tokens=12" in out_fail


async def test_openai_compat_client_populates_finish_reason() -> None:
    import httpx
    from whale2.llm import OpenAICompatClient

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": '{"ok": true}'},
                        "finish_reason": "length",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 4096},
            },
        )

    client = OpenAICompatClient("http://127.0.0.1:3425/v1", "k", "m")
    await client.aclose()
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    try:
        resp = await client.chat([{"role": "user", "content": "hi"}], max_tokens=4096)
    finally:
        await client.aclose()
    assert resp.content == '{"ok": true}'
    assert resp.finish_reason == "length"
    assert resp.usage["completion_tokens"] == 4096


def test_extract_json_object_repairs_unescaped_quotes_and_truncated_key() -> None:
    from whale2.llm import extract_json_object

    # 1. 字符串内含未转义英文双引号 + 末尾截断在键名一半
    raw_a = (
        '{"action":"reply","reason":"同一话题拆台梗刚好能接",'
        '"angle":"接#25的梗：冷回"没打钱"正好打脸#23","vibe":"absurd","lookup_query":"","pr'
    )
    parsed_a = extract_json_object(raw_a)
    assert parsed_a["action"] == "reply"
    assert "没打钱" in parsed_a["angle"]
    assert parsed_a["vibe"] == "absurd"

    # 2. 直接被 @ 时截断在键名一半，仍应完整保留 action / reply_to_index
    raw_b = (
        '{"action":"reply","reason":"被@接梗","angle":"接对方那句\\"你也\\"","vibe":"playful",'
        '"reply_to_index":25,"loo'
    )
    parsed_b = extract_json_object(raw_b)
    assert parsed_b["action"] == "reply"
    assert parsed_b["reply_to_index"] == 25


async def test_planner_addressed_parse_failure_falls_back_to_reply(tmp_path: Path) -> None:
    ws = MemoryWorkspace(tmp_path)
    fake_llm = FakeLLM(["完全不是JSON的乱码", "同样不是JSON"])
    planner = Planner(fake_llm, ws, model="fast")
    msgs = [ChatMessage("m1", 1000, "u1", "阿哲", "@鲸鲸 你也来一个", False, addressed_to_self=True)]

    dec_addressed, _ = await planner.decide(msgs, addressed_to_self=True)
    assert dec_addressed.action == PlanAction.REPLY

    dec_unaddressed, _ = await planner.decide(
        [ChatMessage("m2", 2000, "u1", "阿哲", "随便聊聊", False)],
        addressed_to_self=False,
    )
    assert dec_unaddressed.action == PlanAction.IGNORE


async def test_sleep_consolidator_auto_splits_failed_large_batch(tmp_path: Path) -> None:
    ws = MemoryWorkspace(tmp_path)
    life = LifeController(tmp_path / "life_state.json")

    class _SizeSensitiveLLM:
        def __init__(self) -> None:
            self.seen_msg_counts: list[int] = []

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
            user_prompt = messages[-1]["content"]
            line_count = sum(1 for ln in user_prompt.splitlines() if ln.startswith("[u"))
            self.seen_msg_counts.append(line_count)
            if line_count > 12:
                raise RuntimeError("502 Bad Gateway on oversized batch")
            return LLMResponse(
                content=json.dumps(
                    {
                        "new_jargon": [],
                        "people_updates": [],
                        "daily_highlights": [f"整理了 {line_count} 条群聊"],
                        "habits_updates": [],
                        "style_examples": [],
                    },
                    ensure_ascii=False,
                ),
                latency_ms=20,
                model=model or "sleep",
                usage={"completion_tokens": 60},
                finish_reason="stop",
            )

    llm = _SizeSensitiveLLM()
    sleeper = SleepConsolidator(llm, ws, life, model="sleep", parse_retries=0)
    msgs = [
        ChatMessage(f"m{i}", 1_700_000_000_000 + i * 1000, f"u{i % 3}", f"群友{i % 3}", f"测试消息 {i}", False)
        for i in range(1, 25)
    ]
    report = await sleeper.consolidate(msgs, day_label="2026-12-22", batch_size=24, min_split_batch=10)
    assert report.failed_batches == 0
    assert report.processed_count == 24
    assert llm.seen_msg_counts == [24, 12, 12]


def test_sanitize_reply_and_too_chatty_vibe_downgrade() -> None:
    from whale2.brain.conversation import ChatVibe, resolve_effective_vibe, tone_hint
    from whale2.runtime.context import is_feedback_signal

    assert sanitize_reply("@UserA 你这存图品味太抽象了") == "你这存图品味太抽象了"
    assert sanitize_reply("我摊牌了——我就直说吧") == "我摊牌了，我就直说吧"
    # 剥离完整思考链、上游省略左标签的孤立 </think> 及未闭合尾段
    assert sanitize_reply("<think>内部草稿</think>正式短句") == "正式短句"
    assert (
        sanitize_reply("所以你现在是装忙还是真忙，在线等</think>所以哪张才是你现在的真实状态")
        == "所以哪张才是你现在的真实状态"
    )
    assert sanitize_reply("正常回复<think>未闭合思考尾段") == "正常回复"

    target = ChatMessage("m1", 2000, "u1", "阿哲", "@鲸鲸 话密了哦", False, addressed_to_self=True)
    vibe, directive = resolve_effective_vibe(ChatVibe.PLAYFUL, [target], target)
    assert vibe == ChatVibe.CASUAL
    assert "绝不顶嘴" in directive
    assert "收声" in tone_hint([target], target)

    # 打招呼、求和或要求翻篇时，绝不放行 playful 互损频道
    for text in ("@鲸鲸 Ciallo～(∠・ω< )⌒★", "@鲸鲸 我们和好吧", "@鲸鲸 这事翻篇吧，不提了"):
        msg = ChatMessage("m2", 3000, "u1", "阿哲", text, False, addressed_to_self=True)
        v2, _ = resolve_effective_vibe(ChatVibe.PLAYFUL, [msg], msg)
        assert v2 == ChatVibe.CASUAL

    assert is_feedback_signal("话密了哦", addressed_to_self=True) is True
    assert is_feedback_signal("你怎么成反驳型人格了", addressed_to_self=True) is True
    assert is_feedback_signal("这口癖真别说了", addressed_to_self=False, seconds_since_last_self=15.0) is True
    assert is_feedback_signal("幻觉好严重", addressed_to_self=False, seconds_since_last_self=20.0) is True
    assert is_feedback_signal("@鲸鲸 你真看图了吗", addressed_to_self=True) is True
    assert is_feedback_signal("哦鲸鲸傻了，广西哪有暖气", addressed_to_self=True) is True
    # 泛指群内其他复读机 bot 的吐槽不应误捕为对鲸鲸的负面反馈
    assert is_feedback_signal("每个都有复读功能", addressed_to_self=False, seconds_since_last_self=10.0) is False


async def test_planner_tolerates_vibe_in_action_and_null_prefer_history(tmp_path: Path) -> None:
    from whale2.brain.conversation import ChatVibe

    ws = MemoryWorkspace(tmp_path)
    ws.ensure_initialized()
    msg = ChatMessage("m1", 1000, "u1", "阿哲", "自我认知边界", False)

    # 1. 模型把 vibe 填进 action 且末尾截断 -> 应容错为 REPLY + ABSURD
    llm1 = FakeLLM(
        [
            '{"action":"absurd","reason":"抽象黑话连发","angle":"顺着自我认知边界一本正经接","vibe":"absurd","lookup_query":"","prefer'
        ]
    )
    dec1, _ = await Planner(llm1, ws, model="fast").decide([msg], addressed_to_self=False)
    assert dec1.action == PlanAction.REPLY
    assert dec1.vibe == ChatVibe.ABSURD

    # 2. 模型把 prefer_history 写成 null 且末尾截断 -> 应正常解析为 IGNORE 而非报解析失败
    llm2 = FakeLLM(
        [
            '{"action":"ignore","reason":"单人晒图没接话口","angle":"","vibe":"casual","lookup_query":"","prefer_history":null,"look'
        ]
    )
    dec2, _ = await Planner(llm2, ws, model="fast").decide([msg], addressed_to_self=False)
    assert dec2.action == PlanAction.IGNORE
    assert dec2.prefer_history is False
    assert "决策解析失败" not in dec2.reason


async def test_sleep_consolidator_filters_self_meta_banter_loop(tmp_path: Path) -> None:
    ws = MemoryWorkspace(tmp_path)
    ws.ensure_initialized()
    life = LifeController(tmp_path / "life_state.json")
    fake_llm = FakeLLM(
        [
            json.dumps(
                {
                    "new_jargon": [],
                    "people_updates": [
                        {
                            "user_id": "u1",
                            "nickname": "阿哲",
                            "rapport": "爱开涮鲸鲸，被回嘴照样顺着玩",
                            "merged_notes": [
                                "扬言炖了鲸鲸",
                                "吐槽鲸鲸是原生反驳型ai",
                                "喜欢折腾磁轴键盘和前端框架",
                            ],
                        }
                    ],
                    "daily_highlights": [
                        "群友起哄把鲸鲸拿去炖了",
                        "阿哲与鲸鲸和解现场，五毛旧账又被翻出来",
                        "阿哲分享了新的磁轴键盘试手感报告",
                    ],
                    "style_examples": [
                        {
                            "vibe": "playful",
                            "trigger": "鲸鲸你又开始回嘴",
                            "reply": "把鲸鲸回炉重造得了",
                        }
                    ],
                    "habits_updates": [],
                },
                ensure_ascii=False,
            )
        ]
    )
    sleeper = SleepConsolidator(fake_llm, ws, life, model="sleep")
    msgs = [
        ChatMessage("m1", 1000, "u1", "阿哲", "刚换了磁轴键盘，顺便把鲸鲸回炉重造得了", False),
    ]
    report = await sleeper.consolidate(msgs, day_label="2026-12-23")
    card = ws.read_person("u1")
    assert "喜欢折腾磁轴键盘和前端框架" in card
    assert "炖了鲸鲸" not in card
    assert "反驳型" not in card
    assert "开涮鲸鲸" not in card
    assert report.daily_highlights == ["阿哲分享了新的磁轴键盘试手感报告"]
    assert report.added_style_examples == 0
