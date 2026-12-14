from __future__ import annotations

import threading
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from whale2.runtime.context import GroupContext

CST = timezone(timedelta(hours=8))


def _to_cst(moment: datetime) -> datetime:
    return moment.replace(tzinfo=CST) if moment.tzinfo is None else moment.astimezone(CST)


class DecisionEventRing:
    """
    线程/协程安全的内存决策事件环形缓冲：
    - 默认保留最近 200 条完整决策事件，超限自动淘汰最旧记录；
    - 支持按动作（reply/wait/ignore/lookup/cold）、仅错误与关键词倒序筛选，
      作为主人状态查询与本机网页管理台的统一实时事件源。
    """

    def __init__(self, maxlen: int = 200) -> None:
        self._maxlen = max(1, int(maxlen))
        self._lock = threading.Lock()
        self._events: deque[dict[str, Any]] = deque(maxlen=self._maxlen)
        self._seq: int = 0

    @property
    def maxlen(self) -> int:
        return self._maxlen

    def record(self, payload: dict[str, object]) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            item: dict[str, Any] = dict(payload)
            item.setdefault("seq", self._seq)
            self._events.append(item)
            return dict(item)

    def count(self) -> int:
        with self._lock:
            return len(self._events)

    def query(
        self,
        *,
        action: str | None = None,
        only_errors: bool = False,
        query: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        act_norm = (action or "").strip().lower()
        q_norm = (query or "").strip().lower()
        max_items = max(1, int(limit))

        with self._lock:
            snapshot = list(reversed(self._events))

        matched: list[dict[str, Any]] = []
        for item in snapshot:
            if act_norm:
                if act_norm == "lookup":
                    if not isinstance(item.get("lookup"), dict):
                        continue
                elif act_norm in ("cold", "cold_chat"):
                    if item.get("cold_chat") is not True:
                        continue
                elif str(item.get("action") or "").lower() != act_norm:
                    continue

            if only_errors:
                reason = str(item.get("reason") or "")
                has_err = bool(item.get("error")) or ("失败" in reason) or ("异常" in reason)
                if not has_err:
                    continue

            if q_norm:
                lookup_obj = item.get("lookup")
                lookup_q = (
                    str(lookup_obj.get("query") or "")
                    if isinstance(lookup_obj, dict)
                    else ""
                )
                haystack = " ".join(
                    [
                        str(item.get("latest_input") or ""),
                        str(item.get("reply") or ""),
                        str(item.get("reason") or ""),
                        str(item.get("blocked_by") or ""),
                        lookup_q,
                    ]
                ).lower()
                if q_norm not in haystack:
                    continue

            matched.append(dict(item))
            if len(matched) >= max_items:
                break
        return matched


@dataclass(frozen=True)
class RuntimeStatusSnapshot:
    """运行期唯一只读状态真相源（供主人私聊状态指令与本机网页管理台共用）。"""

    captured_at: str
    started_at: str
    uptime_seconds: int
    group_id: str
    self_name: str
    shadow_mode: bool
    muted: bool
    single_hop: bool
    health: dict[str, Any]
    quotas: dict[str, int]
    memory: dict[str, int]
    recent_decisions_count: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_status_snapshot(
    ctx: GroupContext,
    *,
    now: datetime | None = None,
) -> RuntimeStatusSnapshot:
    """从 GroupContext 统一采样构造可 JSON 序列化的运行态快照。"""
    cur = _to_cst(now) if now is not None else datetime.now(tz=CST)
    cur_ts = cur.timestamp()
    ctx.roll_sent_day(cur)
    ctx.roll_proactive_day(cur)

    fuse_state = ctx.rate_fuse.export_state(now=cur_ts)
    sent_ts_list = fuse_state.get("sent_ts")
    hour_cutoff = cur_ts - 3600.0
    cur_day = cur.strftime("%Y-%m-%d")
    proactive_hour_used = 0
    proactive_day_used = 0
    if isinstance(sent_ts_list, list):
        for raw_t in sent_ts_list:
            try:
                t = float(raw_t)
            except (TypeError, ValueError):
                continue
            if t >= hour_cutoff:
                proactive_hour_used += 1
            if datetime.fromtimestamp(t, tz=CST).strftime("%Y-%m-%d") == cur_day:
                proactive_day_used += 1

    voice_day_used = 0
    if ctx.voice is not None and hasattr(ctx.voice, "export_state"):
        v_state = ctx.voice.export_state(now=cur_ts)
        v_list = v_state.get("sent_ts")
        if isinstance(v_list, list):
            voice_day_used = len(v_list)

    uptime = max(0, int(cur_ts - ctx.started_at.timestamp()))
    mem = ctx.count_workspace_detail()

    return RuntimeStatusSnapshot(
        captured_at=cur.isoformat(),
        started_at=ctx.started_at.isoformat(),
        uptime_seconds=uptime,
        group_id=ctx.group_id,
        self_name=ctx.self_name,
        shadow_mode=ctx.settings.shadow_mode,
        muted=ctx.muted,
        single_hop=ctx.settings.single_hop,
        health=ctx.health.summary(),
        quotas={
            "sent_today": ctx.sent_count_today,
            "proactive_hour_used": proactive_hour_used,
            "proactive_hour_limit": ctx.settings.max_replies_per_hour,
            "proactive_day_used": proactive_day_used,
            "proactive_day_limit": ctx.settings.max_replies_per_day,
            "voice_day_used": voice_day_used,
            "voice_day_limit": ctx.settings.voice_max_per_day,
            "cold_chat_day_used": ctx.proactive_count_today,
            "cold_chat_day_limit": ctx.settings.proactive_max_per_day,
        },
        memory=mem,
        recent_decisions_count=ctx.decision_ring.count(),
    )
