from __future__ import annotations

import json
import sqlite3

import httpx
import pytest

from whale2.brain.agent import AgentTurnResult, WhaleAgent
from whale2.brain.planner import PlanAction, PlanDecision, Planner
from whale2.brain.replyer import Replyer
from whale2.brain.single_hop import SingleHopBrain
from whale2.brain.sleep import SleepConsolidator
from whale2.channel.onebot11 import IncomingMessage, OneBot11Client
from whale2.config import Settings
from whale2.legacy_db import ChatMessage
from whale2.llm import LLMResponse
from whale2.memory.life import LifeController
from whale2.memory.store import L0Store
from whale2.memory.workspace import MemoryWorkspace
from whale2.runtime.context import GroupContext
from whale2.runtime.delivery import DeliveryPipeline
from whale2.runtime.scheduler import BackgroundScheduler
from whale2.tools.lookup import LookupService


class Script:
    def __init__(self, *answers: str | dict) -> None:
        self.answers = iter(answers)
        self.prompts: list[str] = []

    async def chat(self, messages, **kwargs):
        self.prompts.append(messages[-1]["content"])
        answer = next(self.answers)
        text = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
        return LLMResponse(text, 1, "fake", {})


@pytest.fixture
def store():
    db = L0Store(":memory:")
    yield db
    db.close()


def make_brain(single: bool, script: Script, ws: MemoryWorkspace, store: L0Store):
    lookup = LookupService(ws, store, web_enabled=False)
    life = LifeController(ws.root / "life.json")
    if single:
        return SingleHopBrain(script, ws, lookup, life, model="fake")
    return WhaleAgent(Planner(script, ws, model="fake"), Replyer(script, ws, model="fake"), lookup, life)


def test_upgrade_existing_l0_keeps_old_text_and_adds_reply_chain(tmp_path):
    path = tmp_path / "old.db"
    db = L0Store(path)
    db.append_many([ChatMessage("old", 1000, "a", "甲", "老梗", False)])
    db.close()
    con = sqlite3.connect(path)
    try:
        con.execute("DROP INDEX idx_l0_reply")
        con.execute("ALTER TABLE l0_messages DROP COLUMN reply_to")
    finally:
        con.close()
    migrated = L0Store(path)
    try:
        assert migrated.search("老梗")[0].reply_to is None
        migrated.append_many([ChatMessage("new", 1000, "b", "乙", "我接", False, reply_to="old")])
        assert migrated.replies_to("old")[0].msg_id == "new"
        assert [m.msg_id for m in migrated.recent_messages()] == ["old", "new"]
    finally:
        migrated.close()


@pytest.mark.parametrize("single", [False, True])
async def test_addressed_turn_uses_the_right_person_joke_and_boundaries(tmp_path, store, single):
    ws = MemoryWorkspace(tmp_path)
    ws.write_habits(["小甲翻车时可以互损，别喊外号"])
    ws.upsert_jargon("登基", "本群指排位反向上分", source="群内归纳")
    store.append_many([
        ChatMessage("a", 1000, "a", "小甲", "五连败，又登基了", False),
        ChatMessage("b", 2000, "b", "小乙", "龙椅给你焊死了", False, reply_to="a"),
        ChatMessage("c", 3000, "me", "鲸鲸", "我的旧台词登基", True),
    ])
    ctx = GroupContext(Settings(_env_file=None, self_id="me"), store)
    inputs = [
        IncomingMessage("d", "g", "a", "小甲", "又登基了，快损我两句", 9000, mentions=["me"]),
        IncomingMessage("e", "g", "b", "小乙", "你在干嘛", 9100, mentions=["other"]),
    ]
    window = [ctx.build_chat_message(inc, media_summary=None)[0] for inc in inputs]
    script = Script({"action": "reply", "reply": "给陛下匹配个太医"}, "给陛下匹配个太医")
    brain = make_brain(single, script, ws, store)
    turn = await brain.process_turn(window, addressed_to_self=True)
    assert not turn.used_life_hint
    assert turn.reply_to_msg_id == "d"
    assert len(script.prompts) == (1 if single else 2)
    assert all("别喊外号" in prompt and "当前状态" not in prompt for prompt in script.prompts)
    prompt = script.prompts[-1]
    assert "龙椅给你焊死了" in prompt and "我的旧台词" not in prompt
    assert "反向上分" in prompt


@pytest.mark.parametrize("single", [False, True])
async def test_respect_explicit_stop_without_calling_model(tmp_path, store, single):
    script = Script({"action": "reply", "reply": "偏要"}, "偏要")
    brain = make_brain(single, script, MemoryWorkspace(tmp_path), store)
    msg = ChatMessage("m", 1000, "a", "小甲", "@鲸鲸 别回了", False)
    result = await brain.process_turn([msg], addressed_to_self=True)
    assert result.decision.action == PlanAction.IGNORE and not script.prompts


@pytest.mark.parametrize("single", [False, True])
async def test_short_repeat_guard_catches_punctuation_changes(tmp_path, store, single):
    script = Script({"action": "reply", "reply": "绷不住。"}, "绷不住。")
    brain = make_brain(single, script, MemoryWorkspace(tmp_path), store)
    result = await brain.process_turn([
        ChatMessage("a", 1000, "me", "鲸鲸", "绷不住！", True),
        ChatMessage("b", 2000, "b", "小乙", "我又掉段了", False),
    ], addressed_to_self=False)
    assert result.reply is None and result.blocked_by_fuse == "repeat_guard"


async def test_local_group_usage_precedes_web_and_partial_hits_are_rejected(tmp_path, store):
    calls = []

    def web(request):
        calls.append(request)
        return httpx.Response(200, json={"extract": "公开百科解释"})

    store.append_many([
        ChatMessage("a", 1000, "a", "甲", "锅盖奖就是这局第一个阵亡的人", False),
        ChatMessage("b", 2000, "b", "乙", "锅盖奖又是我", False),
        ChatMessage("c", 3000, "c", "丙", "打碎锅盖", False),
        ChatMessage("d", 4000, "me", "鲸鲸", "锅盖奖编造释义", True),
    ])
    lookup = LookupService(MemoryWorkspace(tmp_path), store, http_transport=httpx.MockTransport(web))
    result = await lookup.lookup("锅盖奖")
    assert result.source == "l0_history" and not calls
    assert "第一个阵亡" in result.summary and "打碎" not in result.summary and "编造" not in result.summary
    miss = await lookup.lookup("锅盖星球", prefer_history=True)
    assert not miss.found and not calls


async def test_onebot_quote_survives_restart_and_shadow_cannot_send(tmp_path, store, monkeypatch):
    requests = []
    channel = OneBot11Client("ws://localhost", self_id="me")
    channel._ws = object()

    async def ack(action, params, **kwargs):
        requests.append(params)
        return {"retcode": 0, "status": "ok", "data": {"message_id": -42}, "echo": "request"}

    monkeypatch.setattr(channel, "call_action", ack)
    monkeypatch.setattr("whale2.runtime.delivery.calc_typing_delay_seconds", lambda *args, **kwargs: 0)
    cfg = Settings(_env_file=None, group_id="g", self_id="me", shadow_log_path=tmp_path / "log")
    ctx = GroupContext(cfg, store)
    delivery = DeliveryPipeline(ctx, channel)
    turn = AgentTurnResult(PlanDecision(action=PlanAction.REPLY), "我先投降", reply_to_msg_id="first")
    assert not (await delivery.deliver(turn, trigger_text="投不投")).delivered
    assert not requests
    cfg.shadow_mode = False
    assert (await delivery.deliver(turn, trigger_text="投不投")).delivered
    restored = GroupContext(cfg, store)
    assert restored.recent[-1].reply_to == "first"
    reply = IncomingMessage("follow", "g", "a", "甲", "这就怂了？", 1000, reply_to="-42")
    assert restored.is_addressed_to_self(reply)


async def test_sleep_keeps_group_evidence_and_rejects_absent_people(tmp_path):
    ws = MemoryWorkspace(tmp_path)
    ws.write_person("stranger", "原有记忆")
    script = Script({
        "new_jargon": [
            {"term": "登基", "meaning": "又掉了一段", "usage": "连败时互相道喜"},
            {"term": "飞升", "meaning": "模型乱编的"},
            {"term": "本机梗", "meaning": "只有自己说过"},
        ],
        "people_updates": [
            {"user_id": "stranger", "nickname": "错人", "merged_notes": ["错误印象"]},
            {"user_id": "a", "nickname": "张冠李戴", "merged_notes": ["爱和朋友打排位"]},
        ],
    })
    sleeper = SleepConsolidator(script, ws, LifeController(tmp_path / "life.json"), model="fake")
    await sleeper.consolidate([
        ChatMessage("1", 1000, "a", "甲", "又登基了", False),
        ChatMessage("2", 1000, "b", "乙", "恭喜登基", False, reply_to="1"),
        ChatMessage("3", 1000, "me", "我", "本机梗", True),
    ])
    assert "接#1" in script.prompts[0]
    assert list(ws.load_jargon()) == ["登基"] and "连败时互相道喜" in ws.load_jargon()["登基"]
    assert ws.read_person("stranger") == "原有记忆" and ws.read_person("a").startswith("# 甲")


async def test_single_speaker_jargon_waits_for_corroboration_across_days(tmp_path, store):
    ws = MemoryWorkspace(tmp_path)
    output = {"new_jargon": [{"term": "登基", "meaning": "掉段", "usage": "反向道喜"}]}
    script = Script(output, output)
    sleeper = SleepConsolidator(script, ws, LifeController(tmp_path / "life.json"), model="fake", store=store)
    first = ChatMessage("first", 1000, "a", "甲", "排位又登基了", False)
    store.append_many([first])
    await sleeper.consolidate([first])
    assert "待印证" in ws.load_jargon()["登基"] and not ws.match_jargon_in_text("登基")
    await sleeper.consolidate([ChatMessage("second", 86_401_000, "b", "乙", "恭喜登基", False)])
    assert "反向道喜" in ws.match_jargon_in_text("登基")[0]
    assert len(ws.list_jargon_terms()) == 1


async def test_sleep_resumes_after_partial_failure_with_same_timestamp(tmp_path, store):
    ws = MemoryWorkspace(tmp_path)
    store.set_kv("last_sleep_ts_ms", "0")
    store.append_many(ChatMessage(str(i), 1000, "a", "甲", f"消息{i}", False) for i in range(37))
    script = Script({"new_jargon": []}, "坏 JSON", {"new_jargon": []})
    sleeper = SleepConsolidator(script, ws, LifeController(tmp_path / "life.json"), model="fake", parse_retries=0)
    cfg = Settings(_env_file=None, snapshots_dir=tmp_path / "snaps", shadow_log_path=tmp_path / "log")

    def scheduler():
        ctx = GroupContext(cfg, store, workspace=ws)
        return BackgroundScheduler(ctx, None, None, None, sleeper=sleeper)

    assert "失败" in await scheduler().run_manual_sleep()
    assert "完成：2 条群聊" in await scheduler().run_manual_sleep()
    assert "消息35" in script.prompts[-1] and "消息34" not in script.prompts[-1]
    assert "无需整理" in await scheduler().run_manual_sleep()


def test_feedback_arriving_during_sleep_survives(tmp_path):
    ws = MemoryWorkspace(tmp_path)
    ws.append_feedback(ts_label="早", speaker="甲", feedback_text="别复读")
    batch = ws.read_pending_feedback()
    ws.append_feedback(ts_label="晚", speaker="乙", feedback_text="别总追问")
    ws.consume_feedback(batch)
    assert len(ws.read_pending_feedback()) == 1 and "别总追问" in ws.read_pending_feedback()[0]


async def test_personal_recall_uses_speaker_and_ignores_current_wave(tmp_path, store):
    ws = MemoryWorkspace(tmp_path)
    window = [ChatMessage("ask", 601000, "a", "甲", "@鲸鲸 我上次说的键盘是什么轴", False)]
    store.append_many([
        ChatMessage("first", 1000, "a", "甲", "我键盘装的是茶轴", False),
        ChatMessage("second", 2000, "b", "乙", "我键盘是青轴", False),
        *window,
    ])
    script = Script({"action": "lookup", "lookup_query": "键盘", "lookup_speaker_index": 1}, "你之前说的茶轴呀")
    turn = await make_brain(False, script, ws, store).process_turn(window, addressed_to_self=True)
    assert len(script.prompts) == 2 and turn.reply == "你之前说的茶轴呀"
    assert "茶轴" in turn.lookup.summary and "青轴" not in turn.lookup.summary and "上次" not in turn.lookup.summary


@pytest.mark.parametrize("single", [False, True])
async def test_no_model_call_for_ack_burst_but_addressed_question_gets_context(tmp_path, store, single):
    script = Script({"action": "reply", "reply": "今天先歇会吧"}, "今天先歇会吧")
    ws = MemoryWorkspace(tmp_path)
    ws.daily_dir.mkdir()
    (ws.daily_dir / "2026-01-01.md").write_text("- 无关的游戏趣闻", encoding="utf-8")
    brain = make_brain(single, script, ws, store)
    batch = [ChatMessage(str(i), 1000, str(i), "群友", "收到", False) for i in range(4)]
    assert not (await brain.process_turn(batch, addressed_to_self=False)).reply
    assert not script.prompts
    batch.append(ChatMessage("x", 2000, "a", "甲", "@鲸鲸 别开玩笑了，我真的好累", False))
    await brain.process_turn(batch, addressed_to_self=True)
    assert "停梗" in script.prompts[-1] and "当场聊天节奏" in script.prompts[-1]
    assert all("无关的游戏趣闻" not in p for p in script.prompts)
