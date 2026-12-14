from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from whale2.config import load_settings
from whale2.runtime.storage import iter_shadow_log_files

CST = timezone(timedelta(hours=8))
_JARGON_LINE_RE = re.compile(r"^\s*-\s+\*\*.+?\*\*\s*[：:]")
_DAILY_FILE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")
_BLOCK_REASONS = ("min_gap", "hourly_limit", "period_limit", "daily_limit")


def _parse_ts(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return parsed.replace(tzinfo=CST) if parsed.tzinfo is None else parsed


def _percentile(values: list[float], pct: float) -> float:
    """线性插值分位数（与 numpy 默认口径一致），空列表返回 0。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * (pct / 100.0)
    lo, hi = math.floor(pos), math.ceil(pos)
    if lo == hi:
        return float(ordered[int(pos)])
    return float(ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo))


def _load_entries(path: Path) -> list[dict]:
    files = iter_shadow_log_files(path)
    if not files:
        return []
    entries: list[dict] = []
    for log_file in files:
        try:
            lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            text = line.strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                entries.append(obj)
    return entries


def _count_jargon_entries(path: Path) -> int:
    if not path.exists():
        return 0
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return sum(1 for line in lines if _JARGON_LINE_RE.match(line))


def _count_people_cards(path: Path) -> int:
    return len(list(path.glob("*.md"))) if path.is_dir() else 0


def _count_daily_logs(path: Path) -> int:
    if not path.is_dir():
        return 0
    return sum(1 for p in path.iterdir() if p.is_file() and _DAILY_FILE_RE.match(p.name))


def _count_habits(path: Path) -> int:
    if not path.exists():
        return 0
    return sum(
        1
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
        if line.startswith("- ") and line[2:].strip()
    )


def _count_l0(path: Path) -> int:
    if not path.exists():
        return 0
    try:
        con = sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True)
    except sqlite3.Error:
        return 0
    try:
        row = con.execute("SELECT COUNT(*) FROM l0_messages").fetchone()
        return int(row[0]) if row else 0
    except sqlite3.Error:
        return 0
    finally:
        con.close()


def compute_stats(
    shadow_log_path: Path | str,
    l0_db_path: Path | str,
    workspace_dir: Path | str,
    *,
    days: int = 1,
    now: datetime | None = None,
) -> dict[str, object]:
    """纯函数：按时间窗统计 shadow_log + L0 + workspace，缺失文件一律按 0 处理。"""
    cur = now or datetime.now(tz=CST)
    window_days = max(1, int(days))
    cutoff = cur - timedelta(days=window_days)
    workspace = Path(workspace_dir)

    window: list[tuple[datetime, dict]] = []
    for entry in _load_entries(Path(shadow_log_path)):
        ts = _parse_ts(entry.get("ts"))
        if ts is not None and cutoff <= ts <= cur:
            window.append((ts, entry))

    total = len(window)
    actions = Counter(str(e.get("action") or "unknown") for _, e in window)
    stale_dropped = sum(1 for _, e in window if e.get("stale_dropped") is True)
    blocked = Counter(
        str(e.get("blocked_by")) for _, e in window if e.get("blocked_by")
    )
    shadow_true = sum(1 for _, e in window if e.get("shadow_mode") is True)
    shadow_false = sum(1 for _, e in window if e.get("shadow_mode") is False)

    addressed_total = sum(1 for _, e in window if e.get("addressed") is True)
    addressed_replied = sum(
        1
        for _, e in window
        if e.get("addressed") is True
        and e.get("action") == "reply"
        and bool(e.get("reply"))
        and e.get("stale_dropped") is not True
    )

    planner_values: list[float] = []
    reply_total_values: list[float] = []
    recent_pairs: list[tuple[datetime, dict[str, str]]] = []
    lookup_total = 0
    lookup_hits = 0
    lookup_sources: Counter[str] = Counter()
    sticker_count = 0
    voice_count = 0
    quote_reply_count = 0
    cold_chat_total = 0
    cold_chat_replied = 0
    repeat_guard_count = 0
    for ts, entry in window:
        if entry.get("blocked_by") == "repeat_guard":
            repeat_guard_count += 1
        if entry.get("cold_chat") is True:
            cold_chat_total += 1
            if bool(entry.get("reply")) and entry.get("stale_dropped") is not True:
                cold_chat_replied += 1
        lookup_obj = entry.get("lookup")
        if isinstance(lookup_obj, dict):
            lookup_total += 1
            src = str(lookup_obj.get("source") or "none")
            lookup_sources[src] += 1
            if lookup_obj.get("found") is True:
                lookup_hits += 1
        if entry.get("sticker"):
            sticker_count += 1
        if entry.get("voice"):
            voice_count += 1
        if entry.get("reply_to"):
            quote_reply_count += 1

        planner_ms = entry.get("planner_ms")
        replyer_ms = entry.get("replyer_ms")
        if isinstance(planner_ms, (int, float)) and not isinstance(planner_ms, bool):
            planner_values.append(float(planner_ms))
            if (
                entry.get("action") == "reply"
                and isinstance(replyer_ms, (int, float))
                and not isinstance(replyer_ms, bool)
            ):
                reply_total_values.append(float(planner_ms) + float(replyer_ms))
        if (
            entry.get("shadow_mode") is False
            and entry.get("muted") is not True
            and entry.get("delivered") is not False
            and not entry.get("blocked_by")
            and bool(entry.get("reply"))
            and entry.get("stale_dropped") is not True
        ):
            recent_pairs.append(
                (ts, {"ts": ts.strftime("%m-%d %H:%M"), "text": str(entry["reply"])[:40]})
            )
    recent_pairs.sort(key=lambda pair: pair[0], reverse=True)
    recent = [item for _, item in recent_pairs]

    return {
        "window_days": window_days,
        "total": total,
        "actions": dict(actions),
        "action_ratios": {k: (v / total if total else 0.0) for k, v in actions.items()},
        "stale_dropped": stale_dropped,
        "blocked": {reason: blocked.get(reason, 0) for reason in _BLOCK_REASONS},
        "shadow_true": shadow_true,
        "shadow_false": shadow_false,
        "delivered_count": len(recent),
        "addressed_total": addressed_total,
        "addressed_replied": addressed_replied,
        "addressed_reply_rate": (addressed_replied / addressed_total if addressed_total else 0.0),
        "lookup_total": lookup_total,
        "lookup_hits": lookup_hits,
        "lookup_sources": dict(lookup_sources),
        "sticker_count": sticker_count,
        "voice_count": voice_count,
        "quote_reply_count": quote_reply_count,
        "cold_chat_total": cold_chat_total,
        "cold_chat_replied": cold_chat_replied,
        "repeat_guard_count": repeat_guard_count,
        "planner_p50": _percentile(planner_values, 50),
        "planner_p90": _percentile(planner_values, 90),
        "reply_total_p50": _percentile(reply_total_values, 50),
        "reply_total_p90": _percentile(reply_total_values, 90),
        "recent_replies": recent[:5],
        "jargon_count": _count_jargon_entries(workspace / "JARGON.md"),
        "people_count": _count_people_cards(workspace / "PEOPLE"),
        "daily_count": _count_daily_logs(workspace / "DAILY"),
        "habits_count": _count_habits(workspace / "HABITS.md"),
        "l0_total": _count_l0(Path(l0_db_path)),
    }


def _ratio(part: int, total: int) -> str:
    return f"{part / total * 100:.1f}%" if total else "0.0%"


def render_stats_report(stats: dict[str, object]) -> str:
    actions = stats["actions"]  # type: ignore[assignment]
    blocked = stats["blocked"]  # type: ignore[assignment]
    total = int(stats["total"])  # type: ignore[arg-type]

    dist = " | ".join(
        f"{name} {actions.get(name, 0)} ({_ratio(int(actions.get(name, 0)), total)})"
        for name in ("reply", "wait", "ignore")
    ) or "无"

    lookup_sources = stats.get("lookup_sources") or {}
    src_text = (
        "，来源：" + " / ".join(f"{k}={v}" for k, v in sorted(lookup_sources.items()))
        if isinstance(lookup_sources, dict) and lookup_sources
        else ""
    )

    lines = [
        f"================ 鲸鲸 2.0 观测日报（近 {stats['window_days']} 天）================",
        f"决策总数   {total} 次 | 影子 {stats['shadow_true']} / 正式 {stats['shadow_false']} | 实际发出 {stats.get('delivered_count', 0)} 条",
        f"动作分布   {dist}",
        f"过期丢弃   {stats['stale_dropped']} 次 | 复读刹车 {stats.get('repeat_guard_count', 0)} 次",
        "保险丝拦截 "
        + " | ".join(f"{reason} {blocked.get(reason, 0)}" for reason in _BLOCK_REASONS),
        f"被直接找   {stats['addressed_total']} 次，回复 {stats['addressed_replied']} 次"
        f"（{float(stats['addressed_reply_rate']) * 100:.1f}%）",  # type: ignore[arg-type]
        f"后台查梗   {stats.get('lookup_total', 0)} 次（命中 {stats.get('lookup_hits', 0)} 次{src_text}）",
        f"表达与主动 精准引用 {stats.get('quote_reply_count', 0)} | 表情 {stats.get('sticker_count', 0)}"
        f" | 语音 {stats.get('voice_count', 0)} | 冷场 {stats.get('cold_chat_replied', 0)}/{stats.get('cold_chat_total', 0)}",
        f"规划耗时   p50 {float(stats['planner_p50']):.0f}ms / p90 {float(stats['planner_p90']):.0f}ms",  # type: ignore[arg-type]
        f"回复总耗时 p50 {float(stats['reply_total_p50']):.0f}ms / p90 {float(stats['reply_total_p90']):.0f}ms",  # type: ignore[arg-type]
        f"记忆台     黑话 {stats['jargon_count']} 条 | 群友卡 {stats['people_count']} 位"
        f" | 大事记 {stats.get('daily_count', 0)} 天 | 习惯 {stats.get('habits_count', 0)} 条"
        f" | L0 原话 {stats['l0_total']} 条",
    ]

    recent = stats["recent_replies"]  # type: ignore[assignment]
    if recent:
        lines.append("最近实际发出的回复：")
        for idx, item in enumerate(recent, start=1):
            lines.append(f"  {idx}. [{item['ts']}] {item['text']}")
    else:
        lines.append("最近实际发出的回复：无")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    settings = load_settings()
    parser = argparse.ArgumentParser(description="鲸鲸 2.0 本地观测日报（纯只读，不调模型）")
    parser.add_argument("--days", type=int, default=1, help="统计最近 N 天，默认 1")
    parser.add_argument("--shadow-log", type=Path, default=settings.shadow_log_path)
    parser.add_argument("--l0-db", type=Path, default=settings.l0_db_path)
    parser.add_argument("--workspace", type=Path, default=settings.workspace_dir)
    args = parser.parse_args(argv)

    stats = compute_stats(
        args.shadow_log,
        args.l0_db,
        args.workspace,
        days=args.days,
    )
    print(render_stats_report(stats), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
