from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from whale2.brain.agent import WhaleAgent, _is_quotable_msg_id
from whale2.brain.planner import PlanAction, Planner
from whale2.brain.replyer import Replyer, strip_echoed_prefix
from whale2.config import Settings
from whale2.legacy_db import ChatMessage
from whale2.llm import LLMResponse
from whale2.memory.life import LifeController
from whale2.memory.workspace import MemoryWorkspace
from whale2.runtime.scheduler import PROACTIVE_CHECK_SECONDS, should_start_cold_chat
from whale2.tools.lookup import LookupService

CST = timezone(timedelta(hours=8))


class _FakeLLM:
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
        return LLMResponse(
            content=self._responses.pop(0),
            latency_ms=10,
            model=model or "fake",
            usage={},
        )


def test_calibrated_cold_chat_defaults_and_daily_event_window(tmp_path: Path) -> None:
    # 1. 真数据校准后的默认冷场参数：20 分钟静默 + 5 分钟轮询
    settings = Settings(_env_file=None)
    assert settings.proactive_silence_minutes == 20
    assert settings.proactive_max_per_day == 2
    assert PROACTIVE_CHECK_SECONDS == 300.0

    daytime = datetime(2026, 12, 3, 15, 0, tzinfo=CST)
    assert (
        should_start_cold_chat(
            daytime,
            last_message_at=daytime - timedelta(minutes=19),
            last_proactive_at=None,
            proactive_count_today=0,
        )
        is False
    )
    assert (
        should_start_cold_chat(
            daytime,
            last_message_at=daytime - timedelta(minutes=20),
            last_proactive_at=None,
            proactive_count_today=0,
        )
        is True
    )

    # 2. 深夜 23:23 生成生活小事时自动顺延至次日 23:30（避免 7 分钟作废），并清理旧过期未消费条目
    state_path = tmp_path / "life_state.json"
    state_path.write_text(
        json.dumps(
            {
                "schedule_activity": "自由活动",
                "asleep": False,
                "busy_level": "normal",
                "ephemeral_events": [
                    {
                        "id": "daily_2026-12-01_1",
                        "summary": "过期未消费的旧小事",
                        "created_at": "2026-12-01T10:00:00+08:00",
                        "expires_at": "2026-12-01T23:30:00+08:00",
                        "consumed": False,
                        "no_recall_loop": True,
                    },
                    {
                        "id": "daily_2026-12-01_2",
                        "summary": "昨天已经提过并烧毁的小事",
                        "created_at": "2026-12-01T10:00:00+08:00",
                        "expires_at": "2026-12-01T23:30:00+08:00",
                        "consumed": True,
                        "consumed_at": "2026-12-01T14:00:00+08:00",
                        "no_recall_loop": True,
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    life = LifeController(state_path)
    late_night = datetime(2026, 12, 2, 23, 23, tzinfo=CST)
    created = life.refresh_daily_events(late_night, count=2)
    assert len(created) == 2
    assert all(ev.id.startswith("daily_2026-12-03_") for ev in created)
    assert all(ev.expires_at == datetime(2026, 12, 3, 23, 30, tzinfo=CST) for ev in created)

    # 过期未消费的旧条目已清除，但近 7 天已消费条目仍保留供防回环过滤
    ids = {ev.id for ev in life.state.ephemeral_events}
    assert "daily_2026-12-01_1" not in ids
    assert "daily_2026-12-01_2" in ids
    assert life.is_recall_loop_text("昨天已经提过并烧毁的小事") is True

    # 次日白天再次调用幂等，且可以直接取出新鲜事件
    next_day = datetime(2026, 12, 3, 10, 30, tzinfo=CST)
    assert life.refresh_daily_events(next_day, count=2) == []
    fresh = life.peek_fresh_ephemeral_event(is_cold_chat=True, now=next_day)
    assert fresh is not None and fresh.id.startswith("daily_2026-12-03_")


async def test_cold_chat_passes_life_hint_to_planner_and_burns_only_on_reply(
    tmp_path: Path,
) -> None:
    ws = MemoryWorkspace(tmp_path)
    (tmp_path / "SOUL.md").write_text("# 鲸鲸\n温柔自然", encoding="utf-8")
    (tmp_path / "GROUP.md").write_text("# 群风格\n短句", encoding="utf-8")
    life = LifeController(tmp_path / "life_state.json")
    now = datetime.now(tz=CST)
    created = life.refresh_daily_events(now, count=1)
    assert len(created) == 1
    fresh_summary = created[0].summary

    # 1. Planner 选 ignore 时，小事已展示给 Planner 参考，但绝不能被误烧毁
    ignore_llm = _FakeLLM([json.dumps({"action": "ignore", "reason": "刚吵完不插话"})])
    agent_ign = WhaleAgent(
        Planner(ignore_llm, ws, model="fast"),
        Replyer(ignore_llm, ws, model="fast"),
        LookupService(ws, None, web_enabled=False),
        life,
    )
    res_ign = await agent_ign.process_turn(
        [ChatMessage("m1", 1000, "u1", "阿哲", "[表情]", False)],
        addressed_to_self=False,
        is_cold_chat=True,
    )
    assert res_ign.decision.action == PlanAction.IGNORE
    assert fresh_summary in ignore_llm.calls[0][-1]["content"]
    assert life.peek_fresh_ephemeral_event(is_cold_chat=True, now=now) is not None

    # 2. Planner 选 reply 且 Replyer 产出有效回复 -> 立刻提过即焚
    reply_llm = _FakeLLM(
        [
            json.dumps({"action": "reply", "reason": "冷场顺口分享轻日常", "angle": "聊刚发生的小事"}),
            "刚才路过楼下看到件好玩的小事诶",
        ]
    )
    agent_ok = WhaleAgent(
        Planner(reply_llm, ws, model="fast"),
        Replyer(reply_llm, ws, model="fast"),
        LookupService(ws, None, web_enabled=False),
        life,
    )
    res_ok = await agent_ok.process_turn(
        [ChatMessage("m1", 1000, "u1", "阿哲", "半小时前的旧消息每天准点全红", False)],
        addressed_to_self=False,
        is_cold_chat=True,
    )
    assert res_ok.reply == "刚才路过楼下看到件好玩的小事诶"
    assert res_ok.used_life_hint is True
    assert res_ok.reply_to_msg_id is None
    assert fresh_summary in reply_llm.calls[0][-1]["content"]
    assert fresh_summary in reply_llm.calls[1][-1]["content"]
    # 冷场时 Replyer 不再被塞入半小时前的陈旧群聊，物理阻断冷场复读旧消息
    assert "半小时前的旧消息每天准点全红" not in reply_llm.calls[1][-1]["content"]
    assert life.peek_fresh_ephemeral_event(is_cold_chat=True, now=now) is None


async def test_normal_chat_strictly_isolates_schedule_and_ephemeral_events(tmp_path: Path) -> None:
    ws = MemoryWorkspace(tmp_path)
    (tmp_path / "SOUL.md").write_text("# 鲸鲸\n温柔自然", encoding="utf-8")
    (tmp_path / "GROUP.md").write_text("# 群风格\n短句", encoding="utf-8")
    life = LifeController(tmp_path / "life_state.json")
    daytime = datetime(2026, 12, 3, 15, 0, tzinfo=CST)
    life.sync_schedule(daytime)
    assert life.state.schedule_activity == "上课或自习"
    created = life.refresh_daily_events(daytime, count=1)
    assert len(created) == 1
    fresh_summary = created[0].summary

    fake_llm = _FakeLLM(
        [
            json.dumps({"action": "reply", "reason": "正常接话", "angle": "夸一下新键盘"}),
            "这轴体听着就挺顺手的呀",
        ]
    )
    agent = WhaleAgent(
        Planner(fake_llm, ws, model="fast"),
        Replyer(fake_llm, ws, model="fast"),
        LookupService(ws, None, web_enabled=False),
        life,
    )
    res = await agent.process_turn(
        [ChatMessage("m1", 1000, "u1", "阿哲", "@鲸鲸 新买的键盘到了", False)],
        addressed_to_self=True,
        is_cold_chat=False,
    )
    assert res.reply == "这轴体听着就挺顺手的呀"
    assert res.used_life_hint is False
    # 物理隔离：Planner 和 Replyer 均绝不能看到课表和未消费生活小事
    for call_msgs in fake_llm.calls:
        user_prompt = call_msgs[-1]["content"]
        assert "上课或自习" not in user_prompt
        assert fresh_summary not in user_prompt
    # 未消费小事仍完好留在冷场池里
    assert life.peek_fresh_ephemeral_event(is_cold_chat=True, now=daytime) is not None


async def test_multitopic_negative_msg_id_quote_and_echo_prefix_strip(tmp_path: Path) -> None:
    # 1. 合法 OneBot 11 负数 signed int32 消息 ID 必须放行，仅拦截空串和内部合成前缀
    assert _is_quotable_msg_id("-1598456982") is True
    assert _is_quotable_msg_id("1851863577") is True
    assert _is_quotable_msg_id("self_1796215413677") is False
    assert _is_quotable_msg_id("legacy_12345") is False
    assert _is_quotable_msg_id("") is False

    # 2. 保守去照抄开头：剥离整句照抄（>=6字），不误伤短词提及
    assert (
        strip_echoed_prefix(
            "你们现实中不会是小萌妹吧。。。我现实里就一普通人啦",
            ["你们现实中不会是小萌妹吧。。。"],
        )
        == "我现实里就一普通人啦"
    )
    assert strip_echoed_prefix("手搓仙人这个称号你受之无愧呀", ["手搓仙人"]) == "手搓仙人这个称号你受之无愧呀"
    assert (
        strip_echoed_prefix("32连杀 这死斗视角看得我手心冒汗了", ["32连杀"])
        == "32连杀 这死斗视角看得我手心冒汗了"
    )

    # 3. 多话题交错窗口：精准引用非最后一条的负数 msg_id，并把目标透传给 Replyer 对齐内容
    ws = MemoryWorkspace(tmp_path)
    (tmp_path / "SOUL.md").write_text("# 鲸鲸\n温柔自然", encoding="utf-8")
    (tmp_path / "GROUP.md").write_text("# 群风格\n短句", encoding="utf-8")
    life = LifeController(tmp_path / "life_state.json")

    now_ms = 1_796_215_400_000
    msgs = [
        ChatMessage("-1598456982", now_ms - 30_000, "u1", "小晴", "英伟达也是一年一更新太卷了", False),
        ChatMessage("1872155135", now_ms - 15_000, "u2", "阿明", "学霸绩点4.26太离谱了", False),
        ChatMessage("-15116418", now_ms, "u3", "小九", "小红车创意工坊好多壁纸中招", False),
    ]
    fake_llm = _FakeLLM(
        [
            json.dumps(
                {
                    "action": "reply",
                    "reason": "接小晴的显卡更新话题",
                    "angle": "吐槽显卡还没回本就换代",
                    "reply_to_index": 1,
                }
            ),
            "英伟达也是一年一更新太卷了 这卡还没回本又要换代啦",
        ]
    )
    agent = WhaleAgent(
        Planner(fake_llm, ws, model="fast"),
        Replyer(fake_llm, ws, model="fast"),
        LookupService(ws, None, web_enabled=False),
        life,
    )
    res = await agent.process_turn(msgs, addressed_to_self=False, is_cold_chat=False)
    assert res.reply_to_msg_id == "-1598456982"
    # Replyer 收到明确引用目标提示，避免回复与引用楼层错位
    replyer_prompt = fake_llm.calls[1][-1]["content"]
    assert "[本次精准引用目标]" in replyer_prompt
    assert "英伟达也是一年一更新太卷了" in replyer_prompt
    # 整句照抄群友开头被轻量清洗掉
    assert res.reply == "这卡还没回本又要换代啦"
