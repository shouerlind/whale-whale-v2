from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from whale2.brain.agent import WhaleAgent
from whale2.brain.conversation import ChatVibe
from whale2.brain.examples import (
    StyleExample,
    load_style_examples,
    mine_examples_from_l0,
    select_style_examples,
    upsert_style_examples,
)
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
from whale2.tools.lookup import LookupService
from whale2.web.server import LocalWebConsole


class _StubLLM:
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
        self.calls.append({"messages": messages, "temperature": temperature})
        content = self._responses.pop(0) if self._responses else '{"action":"ignore","reason":"empty"}'
        return LLMResponse(content=content, model=model, usage={}, latency_ms=10)


def test_style_examples_roundtrip_filtering_and_strict_vibe_isolation(tmp_path: Path) -> None:
    ws = MemoryWorkspace(tmp_path / "ws")
    ws.ensure_initialized()

    added = upsert_style_examples(
        ws,
        [
            StyleExample(ChatVibe.ABSURD, "电脑太烫想塞冰箱", "放冷冻层顺便给显卡冻冰砖"),
            StyleExample(ChatVibe.ABSURD, "电脑太烫想塞冰箱", "放冷冻层顺便给显卡冻冰砖"),  # 重复
            StyleExample(ChatVibe.ABSURD, "今晚通宵打排位", "明天顶着黑眼圈说后悔"),
            StyleExample(ChatVibe.PLAYFUL, "我这把操作帅不帅", "帅是帅就是屏幕黑得快"),
            StyleExample(ChatVibe.CASUAL, "今天外面好热", "像蒸笼一样躺家最稳"),
            # 噪声项应被过滤：链接 / 仅图片占位 / 单字确认回复
            StyleExample(ChatVibe.ABSURD, "https://example.com", "确实离谱"),
            StyleExample(ChatVibe.ABSURD, "[图片]", "哈哈哈哈"),
            StyleExample(ChatVibe.CASUAL, "晚上吃啥", "收到"),
        ],
    )
    assert len(added) == 4

    loaded = load_style_examples(ws)
    assert len(loaded) == 4

    # 1. WARM 频道为空时绝不混入 absurd / playful / casual 范例
    warm_picked = select_style_examples(ws, vibe=ChatVibe.WARM, query_text="今天好累好想哭")
    assert warm_picked == []

    # 2. ABSURD 频道按关键词相关性把「电脑/冰箱」排第一
    absurd_picked = select_style_examples(ws, vibe=ChatVibe.ABSURD, query_text="我电脑风扇起飞太烫了")
    assert len(absurd_picked) == 2
    assert absurd_picked[0].reply == "放冷冻层顺便给显卡冻冰砖"

    # 3. HYPE 频道为空时温和回落到 CASUAL（最多 2 条）
    hype_picked = select_style_examples(ws, vibe=ChatVibe.HYPE, query_text="今天出金了")
    assert len(hype_picked) == 1 and hype_picked[0].vibe == ChatVibe.CASUAL


async def test_agent_and_single_hop_inject_matched_vibe_examples(tmp_path: Path) -> None:
    ws = MemoryWorkspace(tmp_path / "ws")
    ws.ensure_initialized()
    upsert_style_examples(
        ws,
        [
            StyleExample(ChatVibe.ABSURD, "手机掉水里了怎么办", "埋大米里等它晚上长出新手机"),
            StyleExample(ChatVibe.WARM, "最近加班好累撑不住", "先别硬扛了，今晚早点歇歇"),
        ],
    )
    l0 = L0Store(":memory:")
    life = LifeController(ws.root / "life_state.json")
    lookup = LookupService(ws, l0, web_enabled=False)
    try:
        # 1. 两跳：absurd 频道注入抽象范例，不注入 warm 范例
        llm = _StubLLM(
            [
                json.dumps(
                    {
                        "action": "reply",
                        "reason": "抽象接梗",
                        "angle": "顺着耳机掉水里接着编",
                        "vibe": "absurd",
                        "confidence": 0.9,
                    },
                    ensure_ascii=False,
                ),
                "放进米缸里明天应该能长出降噪版",
            ]
        )
        agent = WhaleAgent(Planner(llm, ws, model="m"), Replyer(llm, ws, model="m"), lookup, life)
        msgs = [ChatMessage("m1", 10_000, "u1", "阿哲", "耳机掉水里了还有救吗", False)]
        res = await agent.process_turn(msgs, addressed_to_self=False)
        assert res.reply == "放进米缸里明天应该能长出降噪版"
        replyer_prompt = llm.calls[1]["messages"][1]["content"]
        assert "埋大米里等它晚上长出新手机" in replyer_prompt
        assert "先别硬扛了" not in replyer_prompt

        # 2. 单跳：倾诉场景自动路由 warm 并注入 warm 范例，绝不混入 absurd 范例
        llm_sh = _StubLLM(
            [
                json.dumps(
                    {
                        "action": "reply",
                        "reason": "走心接住",
                        "vibe": "warm",
                        "reply": "这阵子确实太熬人了，先喘口气吧",
                    },
                    ensure_ascii=False,
                )
            ]
        )
        sh = SingleHopBrain(llm_sh, ws, lookup, life, model="m")
        msgs_warm = [ChatMessage("m2", 20_000, "u2", "小林", "最近真的好累撑不住了", False)]
        await sh.process_turn(msgs_warm, addressed_to_self=False)
        sh_prompt = llm_sh.calls[0]["messages"][1]["content"]
        assert "先别硬扛了" in sh_prompt
        assert "埋大米里" not in sh_prompt
    finally:
        l0.close()


async def test_sleep_consolidator_verifies_real_human_examples_and_rejects_hallucinations(tmp_path: Path) -> None:
    ws = MemoryWorkspace(tmp_path / "ws")
    ws.ensure_initialized()
    l0 = L0Store(":memory:")
    life = LifeController(ws.root / "life_state.json")
    try:
        llm = _StubLLM(
            [
                json.dumps(
                    {
                        "new_jargon": [],
                        "people_updates": [],
                        "daily_highlights": [],
                        "habits_updates": [],
                        "style_examples": [
                            {
                                "vibe": "absurd",
                                "trigger": "我感觉自己快进化了",
                                "reply": "记得把尾巴藏好别吓到物业",
                            },
                            {
                                "vibe": "playful",
                                "trigger": "瞎编的触发",
                                "reply": "这是一条模型自己编造的台词不在原话里",
                            },
                            {
                                "vibe": "casual",
                                "trigger": "鲸鲸在干嘛",
                                "reply": "鲸鲸自己说过的台词绝不能学回来",
                            },
                        ],
                    },
                    ensure_ascii=False,
                )
            ]
        )
        sleeper = SleepConsolidator(llm, ws, life, model="m", store=l0)
        batch = [
            ChatMessage("m1", 10_000, "u1", "阿哲", "我感觉自己快进化了", False),
            ChatMessage("m2", 12_000, "u2", "小林", "记得把尾巴藏好别吓到物业", False, reply_to="m1"),
            ChatMessage("m3", 15_000, "self", "鲸鲸", "鲸鲸自己说过的台词绝不能学回来", True),
        ]
        report = await sleeper.consolidate(batch, day_label="2026-12-21")
        assert report.added_style_examples == 1
        loaded = load_style_examples(ws)
        assert len(loaded) == 1
        assert loaded[0].vibe == ChatVibe.ABSURD
        assert loaded[0].reply == "记得把尾巴藏好别吓到物业"
    finally:
        l0.close()


def test_zero_llm_l0_miner_and_web_console_memory_integration(tmp_path: Path) -> None:
    db_path = tmp_path / "v2_l0.db"
    ws = MemoryWorkspace(tmp_path / "ws")
    ws.ensure_initialized()

    store = L0Store(db_path)
    try:
        store.append_many(
            [
                # 1. 引发爆笑的真人接梗对
                ChatMessage("m1", 10_000, "u1", "阿哲", "我准备今晚把所有bug一次修完", False),
                ChatMessage("m2", 18_000, "u2", "小林", "那你顺便帮我把明年年假也修了", False, reply_to="m1"),
                ChatMessage("m3", 25_000, "u3", "老王", "哈哈哈笑死我了绷不住", False),
                # 2. 走心安慰对
                ChatMessage("m4", 100_000, "u3", "老王", "最近加班真的好累撑不住了", False),
                ChatMessage("m5", 110_000, "u2", "小林", "太辛苦了先别硬扛，今晚早点睡缓一缓", False, reply_to="m4"),
                # 3. 机器人/自己的发言应被跳过
                ChatMessage("m6", 200_000, "bot9", "播报姬", "每日播报", False),
                ChatMessage("m7", 205_000, "self", "鲸鲸", "我自己的回复不入库", True),
            ]
        )
    finally:
        store.close()

    added = mine_examples_from_l0(
        db_path,
        ws,
        is_peer_fn=lambda m: m.user_id == "bot9",
    )
    vibes_found = {ex.vibe for ex in added}
    assert ChatVibe.ABSURD in vibes_found
    assert ChatVibe.WARM in vibes_found
    assert all("我自己的回复" not in ex.reply for ex in added)

    # 验证 STYLE_EXAMPLES.md 自动出现在管理台记忆书架且支持快照保存
    settings = Settings(
        _env_file=None,
        workspace_dir=ws.root,
        l0_db_path=db_path,
        snapshots_dir=tmp_path / "snaps",
        shadow_log_path=tmp_path / "shadow.jsonl",
        web_console_port=0,
    )
    l0 = L0Store(db_path)
    try:
        console = LocalWebConsole(GroupContext(settings, l0, workspace=ws), enabled=True)
        files = {item["path"]: item for item in console._list_memory_files()}
        assert "STYLE_EXAMPLES.md" in files
        assert files["STYLE_EXAMPLES.md"]["exists"] is True
        saved = console._save_memory_file(
            "STYLE_EXAMPLES.md",
            "# STYLE_EXAMPLES\n\n## absurd\n- 「测试」 -> 「接梗测试句」\n",
        )
        assert saved["ok"] is True and saved["snapshot_id"]
    finally:
        l0.close()
