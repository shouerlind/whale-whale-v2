from __future__ import annotations

import re
import time
from collections import deque
from datetime import datetime, timedelta, timezone

CST = timezone(timedelta(hours=8))
EVENING_START_HOUR = 18


def _cst_period_key(ts_sec: float) -> tuple[str, str]:
    """按北京时间划分「日间(00:00-18:00)」与「晚间(18:00-24:00)」两个独立预算段。"""
    dt = datetime.fromtimestamp(ts_sec, tz=CST)
    period = "evening" if dt.hour >= EVENING_START_HOUR else "day"
    return dt.strftime("%Y-%m-%d"), period


class RateFuse:
    """
    硬防刷屏保险丝（仅约束主动插话，被动回复 @/引用 不挤占主动额度）：
    - 最小发言间隔（min_gap）：防刚回完一句立刻抢答无关话题；
    - 滑动 1 小时上限（hourly_limit）：防止单小时连珠炮刷屏；
    - 日间/晚间分段独立上限（period_limit）：从机制上杜绝上午透支晚高峰；
    - 自然日总上限（daily_limit）：全天底线保护。
    """

    def __init__(
        self,
        *,
        max_per_hour: int = 8,
        max_per_day: int = 70,
        min_gap_seconds: float = 45.0,
        max_per_period: int | None = None,
    ) -> None:
        self.max_per_hour = max_per_hour
        self.max_per_day = max_per_day
        self.min_gap_seconds = max(0.0, min_gap_seconds)
        self._explicit_max_per_period = max_per_period
        self.max_per_period: int | None = None
        self.day_period_limit: int | None = None
        self.evening_period_limit: int | None = None
        self._apply_period_limits()
        self._sent_ts: deque[float] = deque()
        self._last_any_sent_ts: float | None = None

    def _apply_period_limits(self) -> None:
        # 日间清醒段约 10.5 小时（07:30-18:00），晚间约 6 小时（18:00-24:00）；
        # 大配额（>=20）按清醒时长比例分配日间 65% / 晚间 50%（仍受 daily_limit 封顶），
        # 既避免白天热聊过早熄火，又确保晚高峰永远留有至少 35% 独立预算。
        if self._explicit_max_per_period is not None:
            cap = max(1, self._explicit_max_per_period)
            self.max_per_period = cap
            self.day_period_limit = cap
            self.evening_period_limit = cap
        elif self.max_per_day >= 20:
            self.day_period_limit = max(1, round(self.max_per_day * 0.65))
            self.evening_period_limit = max(1, round(self.max_per_day * 0.50))
            self.max_per_period = self.day_period_limit
        elif self.max_per_day >= 10:
            cap = max(1, (self.max_per_day + 1) // 2)
            self.max_per_period = cap
            self.day_period_limit = cap
            self.evening_period_limit = cap
        else:
            self.max_per_period = None
            self.day_period_limit = None
            self.evening_period_limit = None

    def reconfigure(
        self,
        *,
        max_per_hour: int,
        max_per_day: int,
        min_gap_seconds: float,
    ) -> None:
        """运行期热更新单群节流参数，不丢失已记录的发言历史。"""
        self.max_per_hour = max_per_hour
        self.max_per_day = max_per_day
        self.min_gap_seconds = max(0.0, min_gap_seconds)
        self._apply_period_limits()

    def _prune(self, now: float) -> None:
        day_cutoff = now - 86400.0
        while self._sent_ts and self._sent_ts[0] < day_cutoff:
            self._sent_ts.popleft()

    def check_reason(self, now: float | None = None) -> str | None:
        cur = now if now is not None else time.time()
        self._prune(cur)
        last_ts = self._last_any_sent_ts
        if last_ts is None and self._sent_ts:
            last_ts = self._sent_ts[-1]
        if self.min_gap_seconds > 0 and last_ts is not None:
            if (cur - last_ts) < self.min_gap_seconds:
                return "min_gap"

        cur_day, cur_period = _cst_period_key(cur)
        day_count = 0
        period_count = 0
        hour_cutoff = cur - 3600.0
        hour_count = 0
        for t in self._sent_ts:
            if t >= hour_cutoff:
                hour_count += 1
            t_day, t_period = _cst_period_key(t)
            if t_day == cur_day:
                day_count += 1
                if t_period == cur_period:
                    period_count += 1

        if day_count >= self.max_per_day:
            return "daily_limit"
        period_cap = (
            self.evening_period_limit if cur_period == "evening" else self.day_period_limit
        )
        if period_cap is not None and period_count >= period_cap:
            return "period_limit"
        if hour_count >= self.max_per_hour:
            return "hourly_limit"
        return None

    def record_sent(self, now: float | None = None, *, is_proactive: bool = True) -> None:
        cur = now if now is not None else time.time()
        self._prune(cur)
        self._last_any_sent_ts = cur
        if is_proactive:
            self._sent_ts.append(cur)

    def export_state(self, now: float | None = None) -> dict[str, object]:
        """导出最近 24 小时内的节流状态，用于落盘到 runtime_kv 跨重启恢复。"""
        cur = now if now is not None else time.time()
        self._prune(cur)
        last_ts = self._last_any_sent_ts
        if last_ts is not None and last_ts < cur - 86400.0:
            last_ts = None
        return {
            "sent_ts": list(self._sent_ts),
            "last_any_sent_ts": last_ts,
        }

    def load_state(self, data: dict[str, object], now: float | None = None) -> None:
        """从持久化快照恢复节流状态（自动丢弃超过 24 小时或格式异常的历史时间戳）。"""
        if not isinstance(data, dict):
            return
        cur = now if now is not None else time.time()
        cutoff = cur - 86400.0
        raw_list = data.get("sent_ts")
        parsed: list[float] = []
        if isinstance(raw_list, list):
            for item in raw_list:
                try:
                    ts = float(item)
                except (TypeError, ValueError):
                    continue
                if cutoff <= ts <= cur + 300.0:
                    parsed.append(ts)
        parsed.sort()
        self._sent_ts = deque(parsed)
        raw_last = data.get("last_any_sent_ts")
        last_ts: float | None = None
        if raw_last is not None:
            try:
                cand = float(raw_last)
                if cutoff <= cand <= cur + 300.0:
                    last_ts = cand
            except (TypeError, ValueError):
                last_ts = None
        if last_ts is None and self._sent_ts:
            last_ts = self._sent_ts[-1]
        self._last_any_sent_ts = last_ts


class PeerBotGuard:
    """同类/工具 bot 识别与避让（同时支持 QQ 号精准匹配与昵称关键词兜底）。"""

    def __init__(
        self,
        peer_bot_names: set[str],
        peer_bot_ids: set[str] | None = None,
        yield_seconds: float = 8.0,
    ) -> None:
        self.peer_bot_names = {n.strip().upper() for n in peer_bot_names if n.strip()}
        self.peer_bot_ids = {u.strip() for u in (peer_bot_ids or set()) if u.strip()}
        self.yield_seconds = yield_seconds
        self._last_peer_ts: float = 0.0

    def is_peer_bot(self, nickname: str, user_id: str = "") -> bool:
        if user_id and user_id.strip() in self.peer_bot_ids:
            return True
        upper = nickname.strip().upper()
        for name in self.peer_bot_names:
            if name.isascii():
                if upper == name or re.search(rf"(?<![A-Z0-9_]){re.escape(name)}(?![A-Z0-9_])", upper):
                    return True
            elif name in upper:
                return True
        return False

    def is_calling_peer_bot(self, text: str, mentions: list[str] | None = None) -> bool:
        """
        判断一条群友消息是否在明确点名/调用群内其他机器人（如 `@BotA`、`bota ...`）。
        要求 ASCII 机器人名后必须紧跟空白或常见分隔标点，避免把正常闲聊（如「fm今天没说话」）误判成指令。
        """
        if mentions and any(uid.strip() in self.peer_bot_ids for uid in mentions):
            return True
        clean = (text or "").lstrip()
        if not clean:
            return False
        for name in self.peer_bot_names:
            if name.isascii():
                # 仅拦截句首明确以 `fm ...` / `FM：...` / `@FM ...` / `/fm ...` 形式唤起机器人的指令
                pattern = rf"^[@/]?{re.escape(name)}(?:[\s:：,，!！?？~～]+|$)"
            else:
                pattern = rf"^[@/]?{re.escape(name)}(?:[\s:：,，!！?？~～]|$)"
            if re.match(pattern, clean, flags=re.IGNORECASE):
                return True
        return False

    def note_peer_message(self, now: float | None = None) -> None:
        self._last_peer_ts = now if now is not None else time.time()

    def should_yield(self, *, addressed_to_self: bool, now: float | None = None) -> bool:
        if addressed_to_self or self._last_peer_ts <= 0:
            return False
        cur = now if now is not None else time.time()
        return (cur - self._last_peer_ts) < self.yield_seconds


def calc_typing_delay_seconds(
    trigger_text: str,
    reply_text: str,
    *,
    elapsed_ms: int,
    min_delay: float = 0.4,
    max_delay: float = 6.0,
) -> float:
    """
    继承 1.0 实测验证的读/打节奏公式（读 500 字/分 + 打 190 字/分），
    并扣除模型生成已消耗的时间，避免叠加无谓等待。
    """
    read_sec = len(trigger_text.strip()) / (500.0 / 60.0)
    type_sec = len(reply_text.strip()) / (190.0 / 60.0)
    target = max(1.0, read_sec + type_sec)
    remaining = target - (elapsed_ms / 1000.0)
    return max(min_delay, min(max_delay, remaining))


def split_natural_segments(text: str) -> list[str]:
    """极轻分段：短句整条发，较长且含明显空格/换行时温和拆成最多 2 段。"""
    clean = text.strip()
    if not clean:
        return []
    if "\n" in clean:
        parts = [p.strip() for p in clean.splitlines() if p.strip()]
        return parts[:2]
    if len(clean) >= 28 and " " in clean:
        mid = len(clean) // 2
        spaces = [i for i, ch in enumerate(clean) if ch == " "]
        split_at = min(spaces, key=lambda idx: abs(idx - mid))
        left, right = clean[:split_at].strip(), clean[split_at + 1 :].strip()
        if len(left) >= 6 and len(right) >= 6:
            return [left, right]
    return [clean]
