from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import AsyncIterator

from whale2.brain.sleep import SleepConsolidator
from whale2.channel.onebot11 import IncomingMessage
from whale2.config import Settings
from whale2.legacy_db import ChatMessage
from whale2.llm import LLMResponse
from whale2.memory.life import LifeController
from whale2.memory.store import L0Store
from whale2.memory.workspace import MemoryWorkspace
from whale2.runtime.context import GroupContext, is_feedback_signal
from whale2.runtime.delivery import DeliveryPipeline
from whale2.runtime.owner_commands import OwnerCommandRouter
from whale2.runtime.scheduler import BackgroundScheduler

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


class _SpyChannel:
    def __init__(self) -> None:
        self.private_sent: list[tuple[str, str]] = []
        self.group_sent: list[tuple[str, str, str | None]] = []

    async def events(self) -> AsyncIterator[IncomingMessage]:
        if False:
            yield  # pragma: no cover

    async def send_group_message(
        self, group_id: str, text: str, reply_to: str | None = None
    ) -> str | None:
        self.group_sent.append((group_id, text, reply_to))
        return "gm1"

    async def send_private_message(self, user_id: str, text: str) -> str | None:
        self.private_sent.append((user_id, text))
        return f"pm{len(self.private_sent)}"

    async def send_group_image(self, group_id: str, image_path: Path) -> str | None:
        return "img1"

    async def send_group_voice(self, group_id: str, audio_path: Path) -> str | None:
        return "v1"

    async def close(self) -> None:
        pass


def test_workspace_pending_habits_approve_reject_manual_and_dedupe(tmp_path: Path) -> None:
    ws = MemoryWorkspace(tmp_path)
    ws.write_habits(["遇到群友聊日期 → 先核对北京时间再开口"])

    added = ws.add_pending_habits(
        [
            "遇到群友聊日期 -> 先核对北京时间再开口",  # 与已生效重复（箭头不同也应去重）
            "接话时 → 别整句照抄群友开头",
            "接话时 → 别整句照抄群友开头",  # 本批重复
            "有人吐槽复读 → 立刻换个角度简短接话",
        ],
        evidence="阿哲：别学我说话",
        created_date="2026-12-03",
    )
    assert [item.habit_id for item in added] == ["h1", "h2"]
    assert len(ws.load_pending_habits()) == 2
    # 未审批前 HABITS.md 保持不变
    assert ws.load_habits() == ["遇到群友聊日期 → 先核对北京时间再开口"]

    # 再次写入与待审重复的条目应被跳过
    again = ws.add_pending_habits(["接话时 → 别整句照抄群友开头"], created_date="2026-12-03")
    assert again == []

    # 驳回 h2：移出待审，不污染 HABITS.md
    rejected = ws.reject_pending_habit("H2")
    assert rejected is not None and rejected.habit_id == "h2"
    assert [item.habit_id for item in ws.load_pending_habits()] == ["h1"]
    assert "复读" not in ws.render_habits()

    # 采纳 h1：进入 HABITS.md 并从待审移除
    approved = ws.approve_pending_habit("h1")
    assert approved is not None and approved.rule == "接话时 → 别整句照抄群友开头"
    assert ws.load_pending_habits() == []
    assert ws.load_habits() == [
        "遇到群友聊日期 → 先核对北京时间再开口",
        "接话时 → 别整句照抄群友开头",
    ]
    assert ws.approve_pending_habit("h99") is None
    assert ws.reject_pending_habit("h99") is None

    # 手动记习惯：直接写入 HABITS.md，拒绝重复，并顺手清理同名待审项
    ws.add_pending_habits(["晚间聊天 → 语气温柔克制些"], created_date="2026-12-03")
    assert len(ws.load_pending_habits()) == 1
    assert ws.add_manual_habit("晚间聊天 → 语气温柔克制些") is True
    assert ws.add_manual_habit("晚间聊天 → 语气温柔克制些") is False
    assert ws.load_pending_habits() == []
    assert "晚间聊天 → 语气温柔克制些" in ws.load_habits()

    # 限额保护：超过 max_items 时保留最新条目
    for idx in range(15):
        ws.add_manual_habit(f"第{idx}条独立相处规则 → 保持自然短句{idx}", max_items=12)
    habits = ws.load_habits(max_items=12)
    assert len(habits) == 12
    assert "第14条独立相处规则 → 保持自然短句14" in habits


async def test_sleep_consolidator_skips_duplicate_active_and_pending_habits(tmp_path: Path) -> None:
    ws = MemoryWorkspace(tmp_path)
    ws.write_habits(["被问用什么输入法 → 我用的是自然码双拼"])
    ws.add_pending_habits(["接话时 → 别整句照抄群友开头"], created_date="2026-12-02")
    ws.append_feedback(
        ts_label="2026-12-03 10:00",
        speaker="阿哲",
        self_reply="今天周二呀",
        feedback_text="日期错了今天周四",
    )

    life = LifeController(tmp_path / "life_state.json")
    fake_llm = _FakeLLM(
        [
            json.dumps(
                {
                    "new_jargon": [],
                    "people_updates": [],
                    "daily_highlights": [],
                    "habits_updates": [
                        "被问用什么输入法 → 我用的是自然码双拼",  # 与已生效重复
                        "接话时 → 别整句照抄群友开头",  # 与已待审重复
                        "提到星期或日期 → 先核对当前北京时间",  # 真正的新建议
                    ],
                }
            )
        ]
    )
    sleeper = SleepConsolidator(fake_llm, ws, life, model="sleep")
    report = await sleeper.consolidate(
        [ChatMessage("m1", 1000, "u1", "阿哲", "日期错了今天周四", False)],
        day_label="2026-12-03",
    )
    assert report.pending_habits == ["提到星期或日期 → 先核对当前北京时间"]
    assert ws.load_habits() == ["被问用什么输入法 → 我用的是自然码双拼"]
    assert [item.rule for item in ws.load_pending_habits()] == [
        "接话时 → 别整句照抄群友开头",
        "提到星期或日期 → 先核对当前北京时间",
    ]
    # 提示词里同时把已生效和已待审习惯传给睡眠模型防重复
    prompt_text = fake_llm.calls[0][-1]["content"]
    assert "[已有生效相处习惯 HABITS.md" in prompt_text
    assert "[当前待审习惯 HABITS_PENDING.md" in prompt_text


def test_feedback_sensor_90s_quoted_and_followup_correction_without_false_positives(
    tmp_path: Path,
) -> None:
    # 1. 纯函数边界测试
    assert (
        is_feedback_signal(
            "不对，今天周四了",
            addressed_to_self=True,
            replied_to_self=True,
            seconds_since_last_self=20.0,
        )
        is True
    )
    assert (
        is_feedback_signal(
            "又开始复读了",
            addressed_to_self=False,
            seconds_since_last_self=45.0,
        )
        is True
    )
    assert (
        is_feedback_signal(
            "日期错了今天几号了",
            addressed_to_self=False,
            seconds_since_last_self=89.0,
        )
        is True
    )
    # 超过 90 秒不触发无 @ 纠偏
    assert (
        is_feedback_signal(
            "别老熬夜",
            addressed_to_self=False,
            seconds_since_last_self=95.0,
        )
        is False
    )
    # 指向其他群友不触发
    assert (
        is_feedback_signal(
            "别老鸽了",
            addressed_to_self=False,
            seconds_since_last_self=10.0,
            targeting_other=True,
        )
        is False
    )
    # 90 秒内普通闲聊 / 普通引用互动不误伤
    assert (
        is_feedback_signal(
            "哈哈哈哈确实",
            addressed_to_self=True,
            replied_to_self=True,
            seconds_since_last_self=10.0,
        )
        is False
    )
    assert (
        is_feedback_signal(
            "今天午饭吃什么呀",
            addressed_to_self=False,
            seconds_since_last_self=12.0,
        )
        is False
    )

    # 2. GroupContext 端到端捕获测试（0 LLM 调用）
    ws = MemoryWorkspace(tmp_path / "ws")
    l0 = L0Store(":memory:")
    settings = Settings(_env_file=None, shadow_log_path=tmp_path / "shadow.jsonl")
    ctx = GroupContext(settings, l0, workspace=ws)

    base_ms = 1_796_200_000_000
    ctx.recent.append(ChatMessage("u_other", base_ms - 40_000, "u2", "小明", "晚上开黑吗", False))
    ctx.recent.append(ChatMessage("s1", base_ms, "10001", "鲸鲸", "今天周二天气不错", True))

    cases = [
        # 应捕获：30 秒内引用鲸鲸发纠偏
        IncomingMessage("g1", "100000001", "u1", "阿哲", "不对，今天都周四了", base_ms + 30_000, reply_to="s1"),
        # 应捕获：60 秒内未 @ 但发出高置信度吐槽信号
        IncomingMessage("g2", "100000001", "u2", "小明", "答非所问啊喂", base_ms + 60_000),
        # 不应捕获：35 秒内普通闲聊
        IncomingMessage("g3", "100000001", "u3", "小红", "哈哈今天好冷", base_ms + 35_000),
        # 不应捕获：40 秒内引用鲸鲸但只是附和闲聊
        IncomingMessage("g4", "100000001", "u3", "小红", "确实挺舒服的", base_ms + 40_000, reply_to="s1"),
        # 不应捕获：50 秒内引用其他群友吐槽
        IncomingMessage("g5", "100000001", "u1", "阿哲", "别老鸽了", base_ms + 50_000, reply_to="u_other"),
        # 不应捕获：120 秒后未 @ 吐槽
        IncomingMessage("g6", "100000001", "u2", "小明", "别老熬夜了", base_ms + 120_000),
    ]
    for inc in cases:
        chat_msg, addressed = ctx.build_chat_message(inc, media_summary=None)
        ctx.recent.append(chat_msg)
        ctx.capture_feedback(inc, addressed=addressed)

    feedback_lines = ws.read_pending_feedback()
    assert len(feedback_lines) == 2
    assert "不对，今天都周四了" in feedback_lines[0]
    assert "今天周二天气不错" in feedback_lines[0]
    assert "答非所问啊喂" in feedback_lines[1]
    l0.close()


async def test_owner_private_habit_approval_manual_add_and_sleep_morning_notice(
    tmp_path: Path,
) -> None:
    ws = MemoryWorkspace(tmp_path / "ws")
    ws.add_pending_habits(
        [
            "提到星期日期 → 先看当前北京时间再说",
            "群友玩抽象梗 → 别傻乎乎追问这是什么",
        ],
        evidence="阿哲：日期错了",
        created_date="2026-12-03",
    )
    l0 = L0Store(":memory:")
    settings = Settings(
        _env_file=None,
        owner_ids="10002",
        shadow_log_path=tmp_path / "shadow.jsonl",
        snapshots_dir=tmp_path / "snaps",
    )
    ctx = GroupContext(settings, l0, workspace=ws)
    ch = _SpyChannel()

    @dataclass
    class _FakeReport:
        added_jargon: list[str] = field(default_factory=list)
        updated_people: list[str] = field(default_factory=list)
        pending_habits: list[str] = field(default_factory=list)
        batches_run: int = 1
        failed_batches: int = 0

    class _FakeSleeper:
        def __init__(self, pending: list[str]) -> None:
            self.pending = pending

        async def consolidate(self, messages, *, day_label: str, batch_size: int = 60):
            if self.pending:
                ws.add_pending_habits(self.pending, evidence="群友反馈", created_date=day_label)
            return _FakeReport(
                added_jargon=["新梗"],
                updated_people=["u1"],
                pending_habits=list(self.pending),
            )

    delivery = DeliveryPipeline(ctx, ch)
    scheduler: BackgroundScheduler
    router = OwnerCommandRouter(ctx, ch, run_manual_sleep=lambda: scheduler.run_manual_sleep())
    scheduler = BackgroundScheduler(
        ctx, None, delivery, router, sleeper=_FakeSleeper(["新建议习惯 → 保持短句"])  # type: ignore[arg-type]
    )

    def _pm(uid: str, txt: str) -> IncomingMessage:
        return IncomingMessage("p", "", uid, "主人", txt, int(time.time() * 1000), is_private=True)

    # 陌生人一律静默忽略
    assert await router.handle(_pm("12345", "待审")) is False
    assert await router.handle(_pm("12345", "采纳 h1")) is False
    assert await router.handle(_pm("12345", "记习惯 乱加规则")) is False
    assert ch.private_sent == []
    assert ws.load_habits() == []

    # 1. 查看待审
    assert await router.handle(_pm("10002", "7")) is True
    assert "[h1]" in ch.private_sent[-1][1]
    assert "[h2]" in ch.private_sent[-1][1]

    # 2. 按数字编号快捷采纳（1 -> h1）
    assert await router.handle(_pm("10002", "采纳 1")) is True
    assert "已采纳 [h1]" in ch.private_sent[-1][1]
    assert ws.load_habits() == ["提到星期日期 → 先看当前北京时间再说"]

    # 3. 驳回 h2
    assert await router.handle(_pm("10002", "驳回 h2")) is True
    assert "已驳回并移除 [h2]" in ch.private_sent[-1][1]
    assert ws.load_pending_habits() == []
    assert len(ws.load_habits()) == 1

    # 4. 手动直接记习惯（含空格）
    assert await router.handle(_pm("10002", "记习惯 以后别整句重复群友开头")) is True
    assert "已记住新习惯" in ch.private_sent[-1][1]
    assert "以后别整句重复群友开头" in ws.load_habits()

    # 5. 睡眠手动整理汇报新增待审习惯条数
    now_ms = int(time.time() * 1000)
    l0.append_many([ChatMessage("m1", now_ms + 500, "u1", "阿哲", "聊聊新梗", False)])
    assert await router.handle(_pm("10002", "整理")) is True
    assert "新增待审习惯 1 条" in ch.private_sent[-1][1]
    assert "待审" in ch.private_sent[-1][1]

    # 6. 后台睡眠补消化产出新待审习惯时，自动推送主人晨报摘要；无新待审时不打扰
    old_cursor_dt = datetime(2026, 12, 1, 4, 0, tzinfo=CST)
    old_cursor_ms = int(old_cursor_dt.timestamp() * 1000)
    l0.set_kv("last_sleep_ts_ms", str(old_cursor_ms))
    l0.append_many([ChatMessage("m2", old_cursor_ms + 60_000, "u1", "阿哲", "补消化消息", False)])
    scheduler.sleeper = _FakeSleeper(["补消化新建议 → 语气自然点"])  # type: ignore[assignment]
    before_notices = len(ch.private_sent)
    assert await scheduler.catch_up_sleep_if_needed(now=datetime(2026, 12, 2, 10, 0, tzinfo=CST)) is True
    assert len(ch.private_sent) == before_notices + 1
    assert "睡眠整理晨报" in ch.private_sent[-1][1]
    assert "新增待审习惯 1 条" in ch.private_sent[-1][1]

    # 无新待审习惯时不发晨报打扰
    l0.set_kv("last_sleep_ts_ms", str(old_cursor_ms))
    scheduler.sleeper = _FakeSleeper([])  # type: ignore[assignment]
    before_quiet = len(ch.private_sent)
    assert await scheduler.catch_up_sleep_if_needed(now=datetime(2026, 12, 2, 10, 0, tzinfo=CST)) is True
    assert len(ch.private_sent) == before_quiet
    l0.close()


async def test_option_b_direct_mention_correction_and_sleep_self_interaction_pending_habits(
    tmp_path: Path,
) -> None:
    # 1. 复现 2026-12-13 17:35 真实场景：直接 @鲸鲸 你瞎说（不带 QQ 引用）必须被热路径捕获
    assert (
        is_feedback_signal(
            "@鲸鲸 你瞎说",
            addressed_to_self=True,
            replied_to_self=False,
            seconds_since_last_self=15.0,
        )
        is True
    )
    assert (
        is_feedback_signal(
            "@鲸鲸 你平时都看啥",
            addressed_to_self=True,
            replied_to_self=False,
            seconds_since_last_self=15.0,
        )
        is False
    )

    # 2. FEEDBACK_LOG 为空时，睡眠整理看到含 [self] 互动的群聊可顺手提炼待审草稿（不直接写 HABITS.md）
    ws = MemoryWorkspace(tmp_path / "ws")
    life = LifeController(tmp_path / "life_state.json")
    llm = _FakeLLM(
        [
            json.dumps(
                {
                    "new_jargon": [],
                    "people_updates": [],
                    "daily_highlights": [],
                    "habits_updates": [
                        "被问自己用的语音/模型技术细节 → 不确定别瞎编，如实说不清楚",
                    ],
                },
                ensure_ascii=False,
            ),
            # 第二批不含 [self]，即使模型多嘴输出 habits_updates 也不应落盘
            json.dumps(
                {
                    "new_jargon": [],
                    "people_updates": [],
                    "daily_highlights": [],
                    "habits_updates": ["不该被写入的纯闲聊猜测 → 忽略"],
                },
                ensure_ascii=False,
            ),
        ]
    )
    sleeper = SleepConsolidator(llm, ws, life, model="sleep")
    report = await sleeper.consolidate(
        [
            ChatMessage("m1", 1000, "10001", "鲸鲸", "我随便用的豆包那个语音", True),
            ChatMessage("m2", 2000, "u1", "阿哲", "@鲸鲸 你瞎说", False),
            ChatMessage("m3", 3000, "u2", "小明", "晚上吃啥", False),
            ChatMessage("m4", 4000, "u3", "小红", "吃火锅吧", False),
        ],
        day_label="2026-12-13",
        batch_size=2,
    )
    assert report.pending_habits == ["被问自己用的语音/模型技术细节 → 不确定别瞎编，如实说不清楚"]
    assert ws.load_habits() == []
    pending = ws.load_pending_habits()
    assert len(pending) == 1
    assert "夜间群聊复盘" in pending[0].evidence
    assert "不该被写入" not in pending[0].rule
