from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Callable

CST = timezone(timedelta(hours=8))


class HealthMonitor:
    """
    轻量运行健康监控与告警去重器：
    - 追踪 LLM 上游连续失败、LLBot 断连持续时长、定时睡眠整理与 BreezeBlue 签到异常；
    - 同类故障按冷却时间去重（默认 6 小时最多私聊告警一次），故障恢复后重置失败计数；
    - 输出结构化 summary() 供状态指令与本机网页管理台直接复用。
    """

    def __init__(
        self,
        *,
        llm_failure_threshold: int = 3,
        onebot_disconnect_alert_seconds: float = 300.0,
        alert_cooldown_seconds: float = 6 * 3600.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.llm_failure_threshold = max(1, int(llm_failure_threshold))
        self.onebot_disconnect_alert_seconds = max(1.0, float(onebot_disconnect_alert_seconds))
        self.alert_cooldown_seconds = max(0.0, float(alert_cooldown_seconds))
        self._clock = clock or time.time

        self.llm_consecutive_failures: int = 0
        self.last_llm_error: str | None = None
        self.last_llm_ok_at: float | None = None

        self.onebot_connected: bool = True
        self.onebot_disconnected_since: float | None = None
        self.last_onebot_error: str | None = None
        self.qq_online: bool | None = None
        self.qq_offline_since: float | None = None
        self.last_qq_status_check_at: float | None = None
        self.last_qq_status_error: str | None = None

        self.last_sleep_ok: bool | None = None
        self.last_sleep_status: str = "尚未运行"
        self.last_sleep_at: float | None = None

        self.last_checkin_ok: bool | None = None
        self.last_checkin_status: str = "尚未检查"
        self.last_checkin_at: float | None = None

        self._last_alert_ts: dict[str, float] = {}

    def _should_emit(self, category: str, now: float) -> bool:
        prev = self._last_alert_ts.get(category)
        if prev is not None and (now - prev) < self.alert_cooldown_seconds:
            return False
        self._last_alert_ts[category] = now
        return True

    def record_llm_success(self) -> None:
        self.llm_consecutive_failures = 0
        self.last_llm_error = None
        self.last_llm_ok_at = self._clock()

    def record_llm_failure(self, detail: str) -> str | None:
        now = self._clock()
        self.llm_consecutive_failures += 1
        self.last_llm_error = detail[:200]
        if self.llm_consecutive_failures < self.llm_failure_threshold:
            return None
        if not self._should_emit("llm_failure", now):
            return None
        return (
            f"⚠️ 鲸鲸告警：上游模型接口（magpie）已连续失败 {self.llm_consecutive_failures} 次，"
            f"最近错误：{self.last_llm_error}。请检查本机代理或网络状态。"
        )

    def record_onebot_connected(self) -> None:
        self.onebot_connected = True
        self.onebot_disconnected_since = None
        self.last_onebot_error = None

    def record_onebot_disconnected(self, detail: str) -> str | None:
        now = self._clock()
        self.onebot_connected = False
        self.last_onebot_error = detail[:200]
        if self.onebot_disconnected_since is None:
            self.onebot_disconnected_since = now
            return None
        duration = now - self.onebot_disconnected_since
        if duration < self.onebot_disconnect_alert_seconds:
            return None
        if not self._should_emit("onebot_disconnect", now):
            return None
        mins = max(1, int(duration // 60))
        return (
            f"⚠️ 鲸鲸告警：LLBot（OneBot 11）已断连约 {mins} 分钟，"
            f"最近错误：{self.last_onebot_error}。"
        )

    def record_qq_online_status(
        self,
        *,
        online: bool,
        detail: str | None = None,
    ) -> str | None:
        now = self._clock()
        self.last_qq_status_check_at = now
        if online:
            self.qq_online = True
            self.qq_offline_since = None
            self.last_qq_status_error = None
            return None
        self.qq_online = False
        self.last_qq_status_error = (detail or "QQ 已离线（online=false）")[:200]
        if self.qq_offline_since is None:
            self.qq_offline_since = now
            return None
        duration = now - self.qq_offline_since
        if duration < self.onebot_disconnect_alert_seconds:
            return None
        if not self._should_emit("qq_offline", now):
            return None
        mins = max(1, int(duration // 60))
        return (
            f"⚠️ 鲸鲸告警：LLBot 端口虽在线，但 QQ 登录态已离线约 {mins} 分钟，"
            f"原因：{self.last_qq_status_error}。请检查 LLBot 登录状态。"
        )

    def record_sleep_result(self, *, ok: bool, detail: str) -> str | None:
        now = self._clock()
        self.last_sleep_ok = ok
        self.last_sleep_status = detail[:200]
        self.last_sleep_at = now
        if ok:
            return None
        if not self._should_emit("sleep_failed", now):
            return None
        return (
            f"⚠️ 鲸鲸告警：夜间定时记忆整理重试后仍失败（游标已保护未丢失），"
            f"原因：{self.last_sleep_status}。"
        )

    def record_checkin_result(self, *, error_kind: str | None, detail: str) -> str | None:
        now = self._clock()
        self.last_checkin_ok = error_kind is None
        self.last_checkin_status = detail[:200]
        self.last_checkin_at = now
        if error_kind != "cookie_expired":
            return None
        if not self._should_emit("checkin_cookie_expired", now):
            return None
        return (
            "⚠️ 鲸鲸告警：BreezeBlue 语音积分签到 Cookie 已失效（401），"
            "请更新本机 breeze.cookie 后恢复每日自动签到。"
        )

    def summary(self) -> dict[str, object]:
        def _fmt_ts(ts: float | None) -> str | None:
            if ts is None:
                return None
            return datetime.fromtimestamp(ts, tz=CST).isoformat()

        return {
            "llm_ok": self.llm_consecutive_failures < self.llm_failure_threshold,
            "llm_consecutive_failures": self.llm_consecutive_failures,
            "last_llm_error": self.last_llm_error,
            "last_llm_ok_at": _fmt_ts(self.last_llm_ok_at),
            "onebot_connected": self.onebot_connected,
            "onebot_disconnected_since": _fmt_ts(self.onebot_disconnected_since),
            "last_onebot_error": self.last_onebot_error,
            "qq_online": self.qq_online,
            "qq_offline_since": _fmt_ts(self.qq_offline_since),
            "last_qq_status_check_at": _fmt_ts(self.last_qq_status_check_at),
            "last_qq_status_error": self.last_qq_status_error,
            "last_sleep_ok": self.last_sleep_ok,
            "last_sleep_status": self.last_sleep_status,
            "last_sleep_at": _fmt_ts(self.last_sleep_at),
            "last_checkin_ok": self.last_checkin_ok,
            "last_checkin_status": self.last_checkin_status,
            "last_checkin_at": _fmt_ts(self.last_checkin_at),
        }
