from __future__ import annotations

import asyncio
import json
import re
import time
from collections import deque
from datetime import date, datetime, timedelta, timezone

from whale2.channel.onebot11 import IncomingMessage
from whale2.config import Settings
from whale2.legacy_db import ChatMessage
from whale2.memory.life import LifeController
from whale2.memory.store import L0Store
from whale2.memory.workspace import MemoryWorkspace
from whale2.runtime.group_profile import load_group_profile
from whale2.runtime.guards import PeerBotGuard, RateFuse
from whale2.runtime.health import HealthMonitor
from whale2.runtime.storage import DailyShadowLogWriter, WorkspaceSnapshotManager
from whale2.runtime.telemetry import DecisionEventRing
from whale2.tools.voice import BreezeVoiceSynthesizer

CST = timezone(timedelta(hours=8))
_JARGON_LINE_RE = re.compile(r"^\s*-\s+\*\*.+?\*\*\s*[：:]")
_DAILY_FILE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")
FEEDBACK_FOLLOWUP_WINDOW_SECONDS = 90.0

# 反馈传感器（借鉴 Horon「记录与自省分离」，热路径 0 额外 LLM 调用）：
# 1. 直接找鲸鲸（@ / 叫名字 / 引用回复鲸鲸）时的教导/纠偏/吐槽信号
_FEEDBACK_SIGNAL_RE = re.compile(
    r"(记住|别说|不要说|不准|以后|你用的是|你不是用|错啦|错了|记错了|说错了|搞错了|"
    r"日期错|几号了|星期几|周几了|错误记忆|还是那么爱|少说|别老|别总|别每次|"
    r"别学我|学我说话|照抄|复读|答非所问|牛头不对马嘴|串台|听不懂|太长了|太官方|像ai|像人机|"
    r"话(?:太)?密|话(?:太)?多|刷屏了|反驳型|杠精|负优化|禁词|禁用|口癖|又开始|"
    r"幻觉|真看图了吗|没看图|看没看图|瞎猜|傻了|"
    r"不对|不是这样|不是这个|没这回事|乱说|瞎说|胡说|瞎编|胡编|搞混了|看错了|发错了|回错了|别乱说|别瞎说|别胡说|别编了|说反了)",
    re.IGNORECASE,
)
# 2. 鲸鲸刚发言 90 秒内被群友引用回复时的简短纠偏信号（有明确引用指向，防误报）
_QUOTED_CORRECTION_RE = re.compile(
    r"(不对|不是这样|不是这个|没这回事|乱说|瞎说|胡说|搞混了|看错了|发错了|回错了|别乱说|说反了|话密|话多|反驳型|幻觉|没看图|真看图了吗)"
)
# 3. 鲸鲸刚发言 90 秒内未 @ 时的紧邻纠偏/吐槽强信号（保守白名单，不误伤普通闲聊）
_FOLLOWUP_CORRECTION_RE = re.compile(
    r"(复读|日期错|几号了|星期几了|周几了|别学我|学我说话|照抄|答非所问|牛头不对马嘴|"
    r"别老|别总|别每次|别说了|不要说了|记错了|说错了|错误记忆|串台了|像人机|人机感|又开始了|"
    r"话(?:太)?密|话(?:太)?多|反驳型|负优化|禁用表|口癖|幻觉(?:好|太)?严重|没看图|真看图了吗)"
)
# 泛指群内多个复读机 bot 的吐槽（非直接找鲸鲸时跳过，防误捕为对鲸鲸的负面反馈）
_GROUP_BOT_META_NOISE_RE = re.compile(r"(每个都有.*复读|都有复读功能|这\s*bot\s*也太多)", re.IGNORECASE)

# 持久化 KV 键（存储在 L0 SQLite 的 runtime_kv）
SLEEP_CURSOR_KEY = "last_sleep_ts_ms"
RATE_FUSE_STATE_KEY = "rate_fuse_state"
VOICE_QUOTA_STATE_KEY = "voice_quota_state"
DAILY_COUNTERS_KEY = "runtime_daily_state"


def is_feedback_signal(
    text: str,
    *,
    addressed_to_self: bool,
    replied_to_self: bool = False,
    seconds_since_last_self: float | None = None,
    targeting_other: bool = False,
) -> bool:
    """
    轻量本地反馈判定（0 LLM 调用）：
    - 直接找鲸鲸（@ / 叫名字 / 引用鲸鲸）且命中教导/纠偏/吐槽词；
    - 鲸鲸刚发言 90 秒内，群友引用回复鲸鲸并带简短纠偏词；
    - 鲸鲸刚发言 90 秒内且未指向他人，群友发出保守高置信度纠偏/吐槽信号（如复读/日期错了/别学我/答非所问/别老）。
    """
    body = (text or "").strip()
    if not body:
        return False
    in_window = (
        seconds_since_last_self is not None
        and 0.0 <= seconds_since_last_self <= FEEDBACK_FOLLOWUP_WINDOW_SECONDS
    )
    if addressed_to_self:
        if _FEEDBACK_SIGNAL_RE.search(body):
            return True
        if replied_to_self and in_window and _QUOTED_CORRECTION_RE.search(body):
            return True
        return False
    if targeting_other or _GROUP_BOT_META_NOISE_RE.search(body):
        return False
    return in_window and bool(_FOLLOWUP_CORRECTION_RE.search(body))


def to_cst(moment: datetime) -> datetime:
    return moment.replace(tzinfo=CST) if moment.tzinfo is None else moment.astimezone(CST)


class GroupContext:
    """
    单群运行上下文载体：
    集中持有该群的身份配置、记忆台、L0 存储、节流保险丝、健康状态与运行期缓冲，
    消除各子模块间散落的硬编码字段，同时为未来二期多群扩展预留干净接缝。
    """

    def __init__(
        self,
        settings: Settings,
        l0_store: L0Store,
        *,
        workspace: MemoryWorkspace | None = None,
        life: LifeController | None = None,
        voice: BreezeVoiceSynthesizer | None = None,
        health: HealthMonitor | None = None,
        snapshots: WorkspaceSnapshotManager | None = None,
    ) -> None:
        self.settings = settings
        self.group_id = settings.group_id
        self.group_alias: str = str(load_group_profile(settings.workspace_dir).get("alias") or "").strip()
        self.self_id = settings.self_id
        self.self_name = settings.self_name
        self.l0_store = l0_store
        self.workspace = workspace
        self.life = life
        self.voice = voice

        self.rate_fuse = RateFuse(
            max_per_hour=settings.max_replies_per_hour,
            max_per_day=settings.max_replies_per_day,
            min_gap_seconds=settings.min_gap_seconds,
        )
        self.peer_guard = PeerBotGuard(
            settings.peer_bot_names | settings.silent_peer_bot_names,
            peer_bot_ids=settings.peer_bot_ids | settings.silent_peer_bot_ids,
        )
        self.log_writer = DailyShadowLogWriter(
            settings.shadow_log_path,
            keep_days=settings.shadow_log_keep_days,
        )
        self.health = health or HealthMonitor(
            llm_failure_threshold=settings.llm_failure_alert_threshold,
            alert_cooldown_seconds=settings.alert_cooldown_seconds,
        )
        if snapshots is not None:
            self.snapshots: WorkspaceSnapshotManager | None = snapshots
        elif workspace is not None:
            self.snapshots = WorkspaceSnapshotManager(
                workspace.root,
                settings.snapshots_dir,
                max_snapshots=settings.max_snapshots,
            )
        else:
            self.snapshots = None

        # 启动装载上下文窗口时同样过滤同行/播报机器人，避免重启后被历史播报污染最后一条
        init_recent = [
            m
            for m in l0_store.recent_messages(limit=40)
            if m.is_self or not self.peer_guard.is_peer_bot(m.nickname, m.user_id)
        ][-25:]
        self.recent: deque[ChatMessage] = deque(init_recent, maxlen=40)
        self.day_buffer: list[ChatMessage] = []
        self.flush_lock = asyncio.Lock()
        self.sleep_lock = asyncio.Lock()

        # 运行期可变状态（静音为内存态，配额/冷却/签到会落盘到 runtime_kv）
        self.started_at: datetime = datetime.now(tz=CST)
        self.decision_ring = DecisionEventRing(maxlen=200)
        self.muted: bool = False
        self.sent_day: date | None = None
        self.sent_count_today: int = 0
        self.last_proactive_at: datetime | None = None
        self.proactive_day: date | None = None
        self.proactive_count_today: int = 0
        self.checkin_done_day: date | None = None

        self.ensure_sleep_cursor()
        self.restore_state()

    @property
    def display_label(self) -> str:
        return f"{self.group_alias}({self.group_id})" if self.group_alias else self.group_id

    def _quoted(self, msg: IncomingMessage) -> ChatMessage | None:
        if not msg.reply_to:
            return None
        recent = next((m for m in reversed(self.recent) if m.msg_id == msg.reply_to), None)
        return recent or self.l0_store.by_id(msg.reply_to)

    def is_addressed_to_self(self, msg: IncomingMessage) -> bool:
        quoted = self._quoted(msg)
        return self._addressed(msg, quoted)

    def pending_window(self, pending: ChatMessage | None) -> list[ChatMessage]:
        """打字途中收到的点名可能排在发送回执之前，仍应交给下一轮处理。"""
        window = list(self.recent)
        if pending and pending.addressed_to_self and window and window[-1].is_self and pending in window:
            return window[:window.index(pending) + 1]
        return window

    def _addressed(self, msg: IncomingMessage, quoted: ChatMessage | None) -> bool:
        if self.self_id in msg.mentions or (quoted and quoted.is_self):
            return True
        if msg.mentions or msg.reply_to:
            return False
        if not self.self_name:
            return False
        name = re.escape(self.self_name)
        return bool(re.search(rf"(?:^|[@，,。！!？?\s]){name}|{name}[，,。！!？?~～\s]*$", msg.text))

    def build_chat_message(
        self,
        inc: IncomingMessage,
        *,
        media_summary: str | None,
    ) -> tuple[ChatMessage, bool]:
        """标准化入站消息文本（补齐 @鲸鲸 / [回复鲸鲸] 显式标记）并判断是否为直接找鲸鲸。"""
        quoted = self._quoted(inc)
        addressed = self._addressed(inc, quoted)
        display_text = inc.text
        if self.self_id in inc.mentions and f"@{self.self_name}" not in display_text:
            display_text = f"@{self.self_name} {display_text}".strip()
        elif quoted and quoted.is_self:
            display_text = f"[回复鲸鲸] {display_text}".strip()
        msg = ChatMessage(
            msg_id=inc.msg_id,
            ts_ms=inc.ts_ms,
            user_id=inc.user_id,
            nickname=inc.nickname,
            text=display_text,
            is_self=inc.is_self,
            reply_to=inc.reply_to,
            media_summary=media_summary,
            addressed_to_self=addressed,
            directed_elsewhere=bool(inc.mentions or inc.reply_to) and not addressed,
        )
        return msg, addressed

    def capture_feedback(self, inc: IncomingMessage, *, addressed: bool) -> None:
        """命中对鲸鲸的纠偏/教导/紧邻吐槽原话时，0 延迟写入 FEEDBACK_LOG.md 留待夜间自省。"""
        if self.workspace is None:
            return
        quoted = self._quoted(inc)
        quoted_self = quoted if quoted and quoted.is_self else None
        replied_to_other = bool(inc.reply_to and not quoted_self)

        recent_self = next(
            (
                prev
                for prev in reversed(self.recent)
                if prev.is_self and prev.ts_ms <= inc.ts_ms
            ),
            None,
        )
        ref_self = quoted_self or recent_self
        seconds_since_last_self = (
            (inc.ts_ms - ref_self.ts_ms) / 1000.0 if ref_self is not None else None
        )
        mentioned_other = any(uid and uid != self.self_id for uid in inc.mentions)
        targeting_other = (mentioned_other or replied_to_other) and (not addressed)

        if not is_feedback_signal(
            inc.text,
            addressed_to_self=addressed,
            replied_to_self=quoted_self is not None,
            seconds_since_last_self=seconds_since_last_self,
            targeting_other=targeting_other,
        ):
            return

        last_self_text: str | None = None
        if quoted_self is not None:
            last_self_text = quoted_self.text
        elif recent_self is not None and (inc.ts_ms - recent_self.ts_ms) <= 10 * 60 * 1000:
            last_self_text = recent_self.text

        ts_label = datetime.fromtimestamp(inc.ts_ms / 1000.0, tz=CST).strftime("%Y-%m-%d %H:%M")
        try:
            self.workspace.append_feedback(
                ts_label=ts_label,
                speaker=inc.nickname,
                feedback_text=inc.text,
                self_reply=last_self_text,
            )
        except OSError:
            pass

    def roll_sent_day(self, now: datetime | None = None) -> None:
        cur = to_cst(now) if now is not None else datetime.now(tz=CST)
        if self.sent_day != cur.date():
            self.sent_day = cur.date()
            self.sent_count_today = 0

    def roll_proactive_day(self, now: datetime) -> None:
        if self.proactive_day != now.date():
            self.proactive_day = now.date()
            self.proactive_count_today = 0

    def count_workspace(self) -> tuple[int, int]:
        """返回（黑话词条数, 群友卡数）；记忆台缺失时给 0。"""
        if self.workspace is None:
            return 0, 0
        jargon_path = self.workspace.root / "JARGON.md"
        jargon_count = 0
        if jargon_path.exists():
            jargon_count = sum(
                1
                for line in jargon_path.read_text(encoding="utf-8").splitlines()
                if _JARGON_LINE_RE.match(line)
            )
        people_count = len(list(self.workspace.people_dir.glob("*.md")))
        return jargon_count, people_count

    def count_workspace_detail(self) -> dict[str, int]:
        """返回完整记忆台统计（黑话、群友卡、大事记天数、生效习惯、待审习惯、L0 总条数）。"""
        jargon_count, people_count = self.count_workspace()
        daily_count = 0
        habits_count = 0
        pending_habits_count = 0
        if self.workspace is not None:
            if self.workspace.daily_dir.is_dir():
                daily_count = sum(
                    1
                    for p in self.workspace.daily_dir.iterdir()
                    if p.is_file() and _DAILY_FILE_RE.match(p.name)
                )
            habits_count = len(self.workspace.load_habits())
            pending_habits_count = len(self.workspace.load_pending_habits())
        try:
            l0_count = self.l0_store.count()
        except Exception:
            l0_count = 0
        return {
            "jargon_count": jargon_count,
            "people_count": people_count,
            "daily_count": daily_count,
            "habits_count": habits_count,
            "pending_habits_count": pending_habits_count,
            "l0_count": l0_count,
        }

    def record_shadow_log(self, payload: dict[str, object]) -> None:
        self.log_writer.append(payload)
        self.decision_ring.record(payload)

    def sleep_cursor_ms(self) -> int:
        raw = self.l0_store.get_kv(SLEEP_CURSOR_KEY)
        try:
            return int(raw) if raw is not None else 0
        except (TypeError, ValueError):
            return 0

    def ensure_sleep_cursor(self, now_ms: int | None = None) -> None:
        """首次无游标时初始化为当前毫秒（-1ms 容忍同一毫秒到达的新消息）。"""
        if self.l0_store.get_kv(SLEEP_CURSOR_KEY) is not None:
            return
        current = now_ms if now_ms is not None else int(time.time() * 1000)
        self.l0_store.set_kv(SLEEP_CURSOR_KEY, str(current - 1))

    def restore_state(self, now: datetime | None = None) -> None:
        """从 L0 runtime_kv 安全恢复节流、语音、冷场与当日计数；损坏或跨日自动忽略。"""
        cur = to_cst(now) if now is not None else datetime.now(tz=CST)
        now_ts = cur.timestamp()
        today = cur.date()

        raw_fuse = self.l0_store.get_kv(RATE_FUSE_STATE_KEY)
        if raw_fuse:
            try:
                self.rate_fuse.load_state(json.loads(raw_fuse), now=now_ts)
            except Exception:
                pass

        if self.voice is not None and hasattr(self.voice, "load_state"):
            raw_voice = self.l0_store.get_kv(VOICE_QUOTA_STATE_KEY)
            if raw_voice:
                try:
                    self.voice.load_state(json.loads(raw_voice), now=now_ts)
                except Exception:
                    pass

        raw_daily = self.l0_store.get_kv(DAILY_COUNTERS_KEY)
        if not raw_daily:
            return
        try:
            daily = json.loads(raw_daily)
        except Exception:
            return
        if not isinstance(daily, dict):
            return

        if daily.get("sent_day") == today.isoformat():
            try:
                self.sent_day = today
                self.sent_count_today = max(0, int(daily.get("sent_count_today") or 0))
            except (TypeError, ValueError):
                pass
        if daily.get("proactive_day") == today.isoformat():
            try:
                self.proactive_day = today
                self.proactive_count_today = max(
                    0, int(daily.get("proactive_count_today") or 0)
                )
            except (TypeError, ValueError):
                pass
        raw_last_proactive = daily.get("last_proactive_at")
        if isinstance(raw_last_proactive, str) and raw_last_proactive.strip():
            try:
                dt = to_cst(datetime.fromisoformat(raw_last_proactive))
                if abs(cur.timestamp() - dt.timestamp()) <= 86400.0:
                    self.last_proactive_at = dt
            except ValueError:
                pass
        if daily.get("checkin_done_day") == today.isoformat():
            self.checkin_done_day = today

    def persist_state(self, now: datetime | None = None) -> None:
        """将当前节流、语音、冷场与当日计数落盘到 L0 runtime_kv，异常安全不阻断主流程。"""
        cur = to_cst(now) if now is not None else datetime.now(tz=CST)
        now_ts = cur.timestamp()
        try:
            self.l0_store.set_kv(
                RATE_FUSE_STATE_KEY,
                json.dumps(self.rate_fuse.export_state(now=now_ts), ensure_ascii=False),
            )
            if self.voice is not None and hasattr(self.voice, "export_state"):
                self.l0_store.set_kv(
                    VOICE_QUOTA_STATE_KEY,
                    json.dumps(self.voice.export_state(now=now_ts), ensure_ascii=False),
                )
            daily_payload = {
                "sent_day": self.sent_day.isoformat() if self.sent_day else None,
                "sent_count_today": self.sent_count_today,
                "proactive_day": (
                    self.proactive_day.isoformat() if self.proactive_day else None
                ),
                "proactive_count_today": self.proactive_count_today,
                "last_proactive_at": (
                    self.last_proactive_at.isoformat() if self.last_proactive_at else None
                ),
                "checkin_done_day": (
                    self.checkin_done_day.isoformat() if self.checkin_done_day else None
                ),
            }
            self.l0_store.set_kv(
                DAILY_COUNTERS_KEY,
                json.dumps(daily_payload, ensure_ascii=False),
            )
        except Exception as exc:
            print(f"[whale2] 运行态持久化失败（已忽略）: {exc!r}", flush=True)
