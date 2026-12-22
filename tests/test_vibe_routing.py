from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from whale2.brain.agent import WhaleAgent
from whale2.brain.conversation import ChatVibe, parse_vibe, resolve_effective_vibe
from whale2.brain.planner import Planner
from whale2.brain.replyer import Replyer
from whale2.brain.single_hop import SingleHopBrain
from whale2.brain.sleep import SleepConsolidator
from whale2.config import Settings
from whale2.legacy_db import ChatMessage
from whale2.llm import LLMResponse
from whale2.memory.life import LifeController
from whale2.memory.store import L0Store
from whale2.memory.workspace import MemoryWorkspace
from whale2.runtime.context import GroupContext
from whale2.runtime.delivery import DeliveryReceipt, record_turn_decision
from whale2.tools.lookup import LookupService


class _RecordingLLM:
    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str,
        temperature: float = 0.7,
        max_tokens: int = 256,
        disable_thinking: bool = True,
        json_mode: bool = False,
    ) -> LLMResponse:
        self.calls.append(
            {
                "messages": messages,
                "model": model,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "json_mode": json_mode,
            }
        )
        content = self._responses.pop(0) if self._responses else '{"action":"ignore","reason":"empty"}'
        return LLMResponse(content=content, model=model, usage={}, latency_ms=12)


def _setup_workspace(tmp_path: Path) -> tuple[MemoryWorkspace, L0Store, LifeController, LookupService]:
    ws = MemoryWorkspace(tmp_path / "ws")
    ws.ensure_initialized()
    l0 = L0Store(":memory:")
    life = LifeController(ws.root / "life_state.json")
    lookup = LookupService(ws, l0, web_enabled=False)
    return ws, l0, life, lookup


def test_parse_vibe_supports_english_chinese_and_safe_fallback() -> None:
    assert parse_vibe("absurd") == ChatVibe.ABSURD
    assert parse_vibe("抽象") == ChatVibe.ABSURD
    assert parse_vibe("互损/回撩") == ChatVibe.PLAYFUL
    assert parse_vibe("走心") == ChatVibe.WARM
    assert parse_vibe("庆祝") == ChatVibe.HYPE
    assert parse_vibe("unknown-junk") == ChatVibe.CASUAL
    assert parse_vibe(None) == ChatVibe.CASUAL


async def test_agent_vibe_routing_respects_absurd_temp_and_person_no_roast_boundary(tmp_path: Path) -> None:
    ws, l0, life, lookup = _setup_workspace(tmp_path)
    try:
        # 1. 抽象频道：Planner 路由到 absurd -> Replyer 使用高发散温度 0.90 与抽象剧本
        ws.write_person("u1", "# 阿哲（u1）\n\n- 相处尺度：死党，能随便互损接抽象\n- 喜欢整活")
        llm1 = _RecordingLLM(
            [
                json.dumps(
                    {
                        "action": "reply",
                        "reason": "群友在抽象起哄",
                        "angle": "顺着把电脑搬进冰箱的荒唐前提接着编",
                        "vibe": "absurd",
                        "confidence": 0.9,
                    },
                    ensure_ascii=False,
                ),
                "记得放冷冻层，顺便给显卡冻块冰砖",
            ]
        )
        agent1 = WhaleAgent(
            Planner(llm1, ws, model="m"),
            Replyer(llm1, ws, model="m"),
            lookup,
            life,
        )
        msgs_absurd = [ChatMessage("m1", 10_000, "u1", "阿哲", "电脑太烫了我想把它塞冰箱里运行", False)]
        res1 = await agent1.process_turn(msgs_absurd, addressed_to_self=False)
        assert res1.reply == "记得放冷冻层，顺便给显卡冻块冰砖"
        assert res1.decision.vibe == ChatVibe.ABSURD
        assert "对象相处尺度" in llm1.calls[0]["messages"][1]["content"]
        assert "频道：抽象沙雕" in llm1.calls[1]["messages"][1]["content"]
        assert llm1.calls[1]["temperature"] == 0.90

        # 2. 禁损护栏：人物卡写明「偏好温和，别损」，即使 Planner 误选 playful 也会被安全降级为 casual
        ws.write_person("u2", "# 小林（u2）\n\n- 相处尺度：偏好温和，别损，容易当真\n- 爱喝奶茶")
        llm2 = _RecordingLLM(
            [
                json.dumps(
                    {
                        "action": "reply",
                        "reason": "想调侃一下",
                        "angle": "笑他又点全糖",
                        "vibe": "playful",
                        "confidence": 0.85,
                    },
                    ensure_ascii=False,
                ),
                "全糖喝着确实开心，今天点的哪家呀",
            ]
        )
        agent2 = WhaleAgent(
            Planner(llm2, ws, model="m"),
            Replyer(llm2, ws, model="m"),
            lookup,
            life,
        )
        msgs_gentle = [ChatMessage("m2", 20_000, "u2", "小林", "又没忍住点了杯全糖珍珠奶茶", False)]
        res2 = await agent2.process_turn(msgs_gentle, addressed_to_self=False)
        assert res2.decision.vibe == ChatVibe.CASUAL
        assert "收起互损" in llm2.calls[1]["messages"][1]["content"]
        assert llm2.calls[1]["temperature"] == 0.78
    finally:
        l0.close()


async def test_agent_warm_override_blocks_meme_examples_for_explicit_and_implicit_emo(tmp_path: Path) -> None:
    ws, l0, life, lookup = _setup_workspace(tmp_path)
    try:
        ws.upsert_jargon("牛马", "打工人自嘲", source="群内归纳，3 人使用")
        l0.append_many(
            [
                ChatMessage("old1", 1_000, "u9", "老王", "今天又是纯纯牛马一天", False),
                ChatMessage("old2", 2_000, "u8", "阿明", "哈哈哈牛马别停继续拉磨", False, reply_to="old1"),
            ]
        )

        # A. 隐性 emo（没触发硬正则，靠 Planner 识别 vibe="warm"）：温度降到 0.62 且不塞玩梗旧例
        llm_implicit = _RecordingLLM(
            [
                json.dumps(
                    {
                        "action": "reply",
                        "reason": "对方看似自嘲其实很疲惫",
                        "angle": "接住他凌晨还在改方案的辛苦",
                        "vibe": "warm",
                        "confidence": 0.9,
                    },
                    ensure_ascii=False,
                ),
                "两点还在改方案也太折腾了，先歇口气吧",
            ]
        )
        agent = WhaleAgent(
            Planner(llm_implicit, ws, model="m"),
            Replyer(llm_implicit, ws, model="m"),
            lookup,
            life,
        )
        msgs_implicit = [
            ChatMessage("m10", 50_000, "u1", "阿哲", "两点了还在改方案，纯纯牛马哈哈", False)
        ]
        res_imp = await agent.process_turn(msgs_implicit, addressed_to_self=False, before_ts_ms=49_000)
        assert res_imp.decision.vibe == ChatVibe.WARM
        assert llm_implicit.calls[1]["temperature"] == 0.62
        assert "群友过去怎么接这个梗" not in llm_implicit.calls[1]["messages"][1]["content"]

        # B. 显性倾诉硬底线：哪怕 Planner 错判成 absurd，代码层也强制改写为 warm
        llm_override = _RecordingLLM(
            [
                json.dumps(
                    {
                        "action": "reply",
                        "reason": "误判玩梗",
                        "angle": "开个玩笑",
                        "vibe": "absurd",
                        "confidence": 0.7,
                    },
                    ensure_ascii=False,
                ),
                "听着真的挺熬人的，要不要先吐吐槽",
            ]
        )
        agent2 = WhaleAgent(
            Planner(llm_override, ws, model="m"),
            Replyer(llm_override, ws, model="m"),
            lookup,
            life,
        )
        msgs_serious = [
            ChatMessage("m11", 60_000, "u1", "阿哲", "最近真的好累撑不住了", False),
            ChatMessage("m12", 70_000, "u1", "阿哲", "算了牛马罢了哈哈", False),
        ]
        res_over = await agent2.process_turn(msgs_serious, addressed_to_self=False, before_ts_ms=59_000)
        assert res_over.decision.vibe == ChatVibe.WARM
        assert llm_override.calls[1]["temperature"] == 0.62
        assert "频道：走心倾听" in llm_override.calls[1]["messages"][1]["content"]
    finally:
        l0.close()


async def test_single_hop_injects_boundary_and_records_vibe_in_shadow_log(tmp_path: Path) -> None:
    ws, l0, life, lookup = _setup_workspace(tmp_path)
    try:
        ws.write_person("u3", "# 小陈（u3）\n\n- 相处尺度：能互损回撩，提考研别开玩笑\n- 喜欢撸猫")
        llm = _RecordingLLM(
            [
                json.dumps(
                    {
                        "action": "reply",
                        "reason": "熟人递梗互损",
                        "vibe": "playful",
                        "reply": "你这话听着像刚被猫挠完来找我撒气",
                    },
                    ensure_ascii=False,
                )
            ]
        )
        brain = SingleHopBrain(llm, ws, lookup, life, model="m")
        msgs = [ChatMessage("m1", 10_000, "u3", "小陈", "@鲸鲸 快来损我两句清醒一下", False, addressed_to_self=True)]
        res = await brain.process_turn(msgs, addressed_to_self=True)
        assert res.decision.vibe == ChatVibe.PLAYFUL
        assert "相处尺度：能互损回撩" in llm.calls[0]["messages"][1]["content"]

        settings = Settings(_env_file=None, shadow_log_path=tmp_path / "shadow.jsonl")
        ctx = GroupContext(settings, l0, workspace=ws)
        entry = record_turn_decision(
            ctx,
            res,
            DeliveryReceipt(False),
            latest_input=msgs[-1].rendered,
            addressed=True,
        )
        assert entry["vibe"] == "playful"
    finally:
        l0.close()


async def test_sleep_consolidator_extracts_and_preserves_person_rapport(tmp_path: Path) -> None:
    ws, l0, life, _ = _setup_workspace(tmp_path)
    try:
        # 1. 首次夜间整理提炼出 rapport，置顶写入 `- 相处尺度：...`
        llm1 = _RecordingLLM(
            [
                json.dumps(
                    {
                        "new_jargon": [],
                        "people_updates": [
                            {
                                "user_id": "u1",
                                "nickname": "阿哲",
                                "rapport": "死党，能随便互损接抽象，聊加班别太阴阳",
                                "merged_notes": ["常熬夜打游戏", "喜欢机械键盘"],
                            }
                        ],
                        "daily_highlights": [],
                        "habits_updates": [],
                    },
                    ensure_ascii=False,
                )
            ]
        )
        sleeper1 = SleepConsolidator(llm1, ws, life, model="m", store=l0)
        batch1 = [ChatMessage("m1", 10_000, "u1", "阿哲", "随便损我没事，键盘刚换了青轴", False)]
        await sleeper1.consolidate(batch1, day_label="2026-12-21")
        assert ws.extract_person_boundary("u1") == "死党，能随便互损接抽象，聊加班别太阴阳"
        card1 = ws.read_person("u1").splitlines()
        assert card1[2].startswith("- 相处尺度：")

        # 2. 隔夜再次整理：模型未返回新 rapport，系统必须自动保留原有相处尺度不被冲掉！
        llm2 = _RecordingLLM(
            [
                json.dumps(
                    {
                        "new_jargon": [],
                        "people_updates": [
                            {
                                "user_id": "u1",
                                "nickname": "阿哲",
                                "rapport": "",
                                "merged_notes": ["常熬夜打游戏", "喜欢机械键盘", "新入了无线鼠标"],
                            }
                        ],
                        "daily_highlights": [],
                        "habits_updates": [],
                    },
                    ensure_ascii=False,
                )
            ]
        )
        sleeper2 = SleepConsolidator(llm2, ws, life, model="m", store=l0)
        batch2 = [ChatMessage("m2", 20_000, "u1", "阿哲", "今天新买了个无线鼠标", False)]
        await sleeper2.consolidate(batch2, day_label="2026-12-22")
        assert ws.extract_person_boundary("u1") == "死党，能随便互损接抽象，聊加班别太阴阳"
        assert "新入了无线鼠标" in ws.read_person("u1")

        # 3. 验证 resolve_effective_vibe 的边界降级直测
        vibe, directive = resolve_effective_vibe(
            ChatVibe.PLAYFUL,
            batch2,
            batch2[0],
            person_boundary="偏敏感，开不起玩笑",
        )
        assert vibe == ChatVibe.CASUAL
        assert "收起互损" in directive
    finally:
        l0.close()


async def test_vibe_cooldown_caps_consecutive_playful_turns(tmp_path: Path) -> None:
    ws, l0, life, lookup = _setup_workspace(tmp_path)
    try:
        playful_plan = json.dumps(
            {
                "action": "reply",
                "reason": "想调侃一句",
                "angle": "顺着打趣一下",
                "vibe": "playful",
                "confidence": 0.9,
            },
            ensure_ascii=False,
        )
        llm = _RecordingLLM(
            [
                playful_plan,
                "第一句轻微打趣",
                playful_plan,
                "第二句轻微打趣",
                playful_plan,
                "第三句收回来自然聊",
                playful_plan,
                "被明确邀请互损时才放行",
            ]
        )
        agent = WhaleAgent(
            Planner(llm, ws, model="m"),
            Replyer(llm, ws, model="m"),
            lookup,
            life,
        )
        # 连续两轮 playful 放行，第三轮即使 Planner 仍选 playful，也由 VibeCooldown 结构性降级为 casual
        r1 = await agent.process_turn(
            [ChatMessage("m1", 10_000, "u1", "阿哲", "今天键盘手感还不错", False)],
            addressed_to_self=False,
        )
        r2 = await agent.process_turn(
            [ChatMessage("m2", 20_000, "u1", "阿哲", "顺手又买了一套键帽", False)],
            addressed_to_self=False,
        )
        r3 = await agent.process_turn(
            [ChatMessage("m3", 30_000, "u1", "阿哲", "快递明天就能到啦", False)],
            addressed_to_self=False,
        )
        assert r1.decision.vibe == ChatVibe.PLAYFUL
        assert r2.decision.vibe == ChatVibe.PLAYFUL
        assert r3.decision.vibe == ChatVibe.CASUAL

        # 冷却期内，只有群友显式递话邀请互损才重新放行
        r4 = await agent.process_turn(
            [ChatMessage("m4", 40_000, "u1", "阿哲", "@鲸鲸 快来损我两句清醒一下", False, addressed_to_self=True)],
            addressed_to_self=True,
        )
        assert r4.decision.vibe == ChatVibe.PLAYFUL
    finally:
        l0.close()
