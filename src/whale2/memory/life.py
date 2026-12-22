from __future__ import annotations

import json
import random
import re
from datetime import datetime, time as clock_time, timezone, timedelta
from pathlib import Path
from pydantic import BaseModel, Field, model_validator

CST = timezone(timedelta(hours=8))

# 轻日常一次性小事素材池：克制、自然、接地气，仅在每日刷新时抽 2 条作为冷场可选话头，
# 严格遵守「提过即焚 + 防回环」，普通聊天绝不默认注入。
DAILY_LIFE_SNIPPET_POOL: tuple[str, ...] = (
    "刚想点杯三分糖奶茶手滑点成了无糖，喝第一口直接清醒了",
    "楼下那只橘猫今天居然肯让我多摸了两下，平时高冷得很",
    "本来打算早点整理桌面，结果把耳机线理了十分钟越理越乱",
    "下午下楼拿快递顺手带了包小饼干，拆开两分钟就见底了",
    "刚刷到一首很老的歌单，莫名循环了三四遍",
    "挑了半天晚饭吃什么，最后还是点回了最常吃的那家拌粉",
    "今天窗外云层厚得像棉被，感觉随时要变天",
    "刚打开备忘录想记个事，点进去瞬间忘了刚才要写什么",
    "泡了杯水果茶结果放凉了才想起来喝，味道倒还挺清爽",
    "路过便利店被新品小蛋糕香味勾住了，忍了三秒还是买了一个",
    "手机相册翻到去年存的沙雕图，自己一个人笑出声",
    "刚把电脑桌面图标归置整齐，顺眼得有点舍不得新建文件",
    "本来只打算小眯十分钟，结果差点睡到分不清早上还是晚上",
    "耳机充着电忘了拔，拿起来发现终于满格了好有安全感",
    "今天风吹得挺舒服的，散完步回来感觉整个人松快不少",
    "买了个新鼠标垫刚铺上，滑得差点把窗口甩飞出去",
)

# 只有群友明确问到鲸鲸近况时，才按需解锁当前活动（Pull 而非 Push）
_ASK_ABOUT_SELF_RE = re.compile(
    r"(在干嘛|在做啥|在忙啥|干啥呢|忙什么|上课吗|在上课|下课没|吃了吗|吃了啥|睡了吗|醒了吗|在干什么)"
)


class EphemeralEvent(BaseModel):
    """一次性生活小事（例如吃饭烫到嘴），严格遵守提过即焚，绝不循环复读。"""

    id: str
    summary: str
    created_at: datetime
    expires_at: datetime
    consumed: bool = False
    consumed_at: datetime | None = None
    no_recall_loop: bool = True


# 文件缺失时的内置大学生作息兜底：仅用于推进 asleep / busy_level / activity，
# 绝不进入 Replyer 提示词。跨夜块用 start > end 表示。
DEFAULT_SCHEDULE_BLOCKS: tuple[dict[str, object], ...] = (
    {"start": "00:30", "end": "07:30", "activity": "睡觉", "busy_level": "sleeping", "asleep": True},
    {"start": "07:30", "end": "08:10", "activity": "起床洗漱吃早饭", "busy_level": "normal"},
    {"start": "08:10", "end": "11:40", "activity": "在上课", "busy_level": "busy"},
    {"start": "11:40", "end": "14:00", "activity": "午饭午休", "busy_level": "normal"},
    {"start": "14:00", "end": "17:30", "activity": "上课或自习", "busy_level": "busy"},
    {"start": "17:30", "end": "19:00", "activity": "晚饭散步", "busy_level": "normal"},
    {"start": "19:00", "end": "22:30", "activity": "自习或打游戏", "busy_level": "normal"},
    {"start": "22:30", "end": "00:30", "activity": "宿舍闲聊刷手机", "busy_level": "normal"},
)


def _hhmm_to_minute(value: str) -> int:
    hh, mm = value.strip().split(":")
    hour, minute = int(hh), int(mm)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"非法作息时间: {value!r}")
    return hour * 60 + minute


class ScheduleBlock(BaseModel):
    """一段作息块；days 为 None 表示每天，0=周一 … 6=周日。"""

    start: str
    end: str
    activity: str = "自由活动"
    busy_level: str = "normal"
    asleep: bool = False
    days: list[int] | None = None

    @model_validator(mode="after")
    def _validate_times(self) -> ScheduleBlock:
        _hhmm_to_minute(self.start)
        _hhmm_to_minute(self.end)
        return self

    def covers(self, minute_of_day: int, weekday: int) -> bool:
        if self.days is not None and weekday not in self.days:
            return False
        start = _hhmm_to_minute(self.start)
        end = _hhmm_to_minute(self.end)
        if start == end:
            return True
        if start < end:
            return start <= minute_of_day < end
        # 跨夜块，例如 22:30–00:30
        return minute_of_day >= start or minute_of_day < end


class LifeState(BaseModel):
    schedule_activity: str = "自由活动"
    asleep: bool = False
    busy_level: str = "normal"  # normal | busy | sleeping
    ephemeral_events: list[EphemeralEvent] = Field(default_factory=list)


class LifeController:
    """
    日程与生活状态物理隔离控制器：
    1. 日程默认只控制外部作息/忙碌节律，绝不默认塞进 Replyer 提示词；
    2. 仅当群友明确问起鲸鲸在干嘛/上课/吃饭时，临时递出一行只读活动；
    3. 一次性生活小事仅在冷场主动起头、未过期、未消费时释放 1 次，随后立刻烧毁。
    """

    def __init__(self, state_path: Path, schedule_path: Path | None = None) -> None:
        self.state_path = state_path
        self.schedule_path = schedule_path or (state_path.parent / "schedule.json")
        self._schedule_cache: tuple[float, list[ScheduleBlock]] | None = None
        self.state = self._load()

    def _load(self) -> LifeState:
        if not self.state_path.exists():
            return LifeState()
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        return LifeState.model_validate(data)

    def save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(
            self.state.model_dump_json(indent=2),
            encoding="utf-8",
        )

    def _load_schedule_blocks(self) -> list[ScheduleBlock]:
        """读 workspace/schedule.json（按 mtime 缓存）；缺失或损坏时退回内置作息。"""
        fallback = [ScheduleBlock.model_validate(b) for b in DEFAULT_SCHEDULE_BLOCKS]
        path = self.schedule_path
        if not path.exists():
            return fallback
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return fallback
        if self._schedule_cache is not None and self._schedule_cache[0] == mtime:
            return self._schedule_cache[1]
        blocks: list[ScheduleBlock] = []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            raw_blocks = data.get("blocks") if isinstance(data, dict) else data
            for item in raw_blocks or []:
                blocks.append(ScheduleBlock.model_validate(item))
        except Exception:
            blocks = []
        if not blocks:
            blocks = fallback
        self._schedule_cache = (mtime, blocks)
        return blocks

    def sync_schedule(self, now: datetime | None = None) -> LifeState:
        """
        按真实时钟把状态推进到当前作息块（纯时间计算，无外部调用）。

        只更新 asleep / busy_level / schedule_activity 三个字段；这些字段默认绝不注入
        Replyer 提示词，唯一出口是 pull_context_if_asked() 的按需读取。
        """
        cur = now or datetime.now(tz=CST)
        cur = cur.replace(tzinfo=CST) if cur.tzinfo is None else cur.astimezone(CST)

        minute_of_day = cur.hour * 60 + cur.minute
        weekday = cur.weekday()
        block = next(
            (b for b in self._load_schedule_blocks() if b.covers(minute_of_day, weekday)),
            None,
        )
        if block is None:
            return self.state

        changed = (
            self.state.asleep != block.asleep
            or self.state.busy_level != block.busy_level
            or self.state.schedule_activity != block.activity
        )
        self.state.asleep = block.asleep
        self.state.busy_level = block.busy_level
        self.state.schedule_activity = block.activity
        if changed:
            self.save()
        return self.state

    def should_block_for_sleep(self, *, is_direct_mention: bool = False) -> bool:
        """作息静音保险丝：睡眠状态下不参与闲聊。"""
        if not self.state.asleep:
            return False
        return not is_direct_mention

    def pull_context_if_asked(
        self,
        latest_trigger_text: str,
        *,
        addressed_to_self: bool,
    ) -> str | None:
        """仅当群友直接问到鲸鲸在干嘛时才按需返回当前活动；其他时候一律返回 None。"""
        if not addressed_to_self:
            return None
        if not _ASK_ABOUT_SELF_RE.search(latest_trigger_text or ""):
            return None
        return f"（仅因对方直接问起近况提供，勿主动展开）当前状态：{self.state.schedule_activity}"

    def peek_fresh_ephemeral_event(
        self,
        *,
        is_cold_chat: bool,
        now: datetime | None = None,
    ) -> EphemeralEvent | None:
        """只在冷场起头时检查有没有未消费、未过期的一次性生活小事（优先按最新生成日期匹配）。"""
        if not is_cold_chat:
            return None
        cur = now or datetime.now(tz=CST)
        cur = cur.replace(tzinfo=CST) if cur.tzinfo is None else cur.astimezone(CST)
        for ev in self.state.ephemeral_events:
            exp = ev.expires_at.replace(tzinfo=CST) if ev.expires_at.tzinfo is None else ev.expires_at.astimezone(CST)
            if not ev.consumed and exp > cur:
                return ev
        return None

    def refresh_daily_events(
        self,
        now: datetime | None = None,
        *,
        count: int = 2,
    ) -> list[EphemeralEvent]:
        """
        每日轻量刷新 1–2 条新鲜一次性生活小事（纯本地零模型开销、按自然日幂等）：
        - 清理所有已过期且未消费的旧条目，避免过期素材长期堆积占用去重池；
        - 保留近 7 天已消费条目供 is_recall_loop_text 防回环过滤；
        - 若在 23:00 之后生成（当日冷场窗口已结束），有效期自动落到次日 23:30，
          避免深夜刚生成几分钟就过期作废；
        - 若目标日已生成过则直接返回 []，绝不重复堆砌。
        """
        cur = now or datetime.now(tz=CST)
        cur = cur.replace(tzinfo=CST) if cur.tzinfo is None else cur.astimezone(CST)
        target_date = cur.date() + timedelta(days=1) if cur.time() >= clock_time(23, 0) else cur.date()
        day_key = target_date.strftime("%Y-%m-%d")
        prefix = f"daily_{day_key}_"

        # 清理已过期且未消费的废条目，以及 7 天前的旧已消费条目（保留近 7 天已消费用于防回环）
        prune_before = cur - timedelta(days=7)
        kept: list[EphemeralEvent] = []
        for ev in self.state.ephemeral_events:
            exp = ev.expires_at.replace(tzinfo=CST) if ev.expires_at.tzinfo is None else ev.expires_at.astimezone(CST)
            if ev.consumed:
                ref_dt = ev.consumed_at or exp
                ref_dt = ref_dt.replace(tzinfo=CST) if ref_dt.tzinfo is None else ref_dt.astimezone(CST)
                if ref_dt >= prune_before:
                    kept.append(ev)
            elif exp > cur:
                kept.append(ev)
        pruned = len(kept) != len(self.state.ephemeral_events)
        self.state.ephemeral_events = kept

        if any(ev.id.startswith(prefix) for ev in self.state.ephemeral_events):
            if pruned:
                self.save()
            return []

        recent_summaries = {ev.summary for ev in self.state.ephemeral_events}
        candidates = [s for s in DAILY_LIFE_SNIPPET_POOL if s not in recent_summaries]
        if not candidates:
            candidates = list(DAILY_LIFE_SNIPPET_POOL)
        pick_n = max(0, min(count, len(candidates)))
        chosen = random.sample(candidates, k=pick_n)

        expires_at = datetime.combine(target_date, clock_time(23, 30), tzinfo=CST)

        created: list[EphemeralEvent] = []
        for idx, summary in enumerate(chosen, start=1):
            ev = EphemeralEvent(
                id=f"{prefix}{idx}",
                summary=summary,
                created_at=cur,
                expires_at=expires_at,
                consumed=False,
                no_recall_loop=True,
            )
            self.state.ephemeral_events.append(ev)
            created.append(ev)

        if created or pruned:
            self.save()
        return created

    def mark_consumed(self, event_id: str, now: datetime | None = None) -> bool:
        """提过一次立刻烧毁，并打防回环标记，永不再重提。"""
        cur = now or datetime.now(tz=CST)
        for ev in self.state.ephemeral_events:
            if ev.id == event_id:
                ev.consumed = True
                ev.consumed_at = cur
                ev.no_recall_loop = True
                self.save()
                return True
        return False

    def is_recall_loop_text(self, text: str) -> bool:
        """给睡眠期离线固结用的防污染过滤器：拦截已消费一次性小事被再次沉淀成长期记忆。"""
        if not text:
            return False
        for ev in self.state.ephemeral_events:
            if ev.consumed and ev.no_recall_loop:
                # 取核心片段检查是否属于同一件已消耗的琐事
                snippet = ev.summary.strip()
                if snippet and len(snippet) >= 4 and snippet[:6] in text:
                    return True
        return False
