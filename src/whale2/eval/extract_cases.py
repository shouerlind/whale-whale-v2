from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path

from whale2.config import load_settings
from whale2.legacy_db import fetch_merged_window, open_legacy_readonly


@dataclass
class EvalCase:
    case_id: str
    category: str  # unknown_term | life_overinject | stale_mismatch | natural_chat
    send_id: str
    sent_ts_ms: int
    sent_time: str
    legacy_reply: str
    legacy_branch: str
    addressed_to_self: bool
    context: list[dict[str, object]]
    note: str = ""


def _build_case(
    con: sqlite3.Connection,
    *,
    case_id: str,
    category: str,
    row: sqlite3.Row,
    group_id: str,
    self_id: str,
    self_name: str,
    note: str = "",
) -> EvalCase:
    sent_ts_ms = int(row["finished_at"])
    # 回看 1.0 发出前 30 条合并对话（不含 1.0 本条发出）
    msgs = fetch_merged_window(
        con,
        group_id=group_id,
        self_id=self_id,
        before_ts_ms=sent_ts_ms,
        limit=30,
        self_name=self_name,
    )
    branch = str(row["branch"] or "")
    addressed = branch == "REPLY_TRIGGERED" or any(
        (not m.is_self) and (self_name in m.text or self_id in m.text)
        for m in msgs[-3:]
    )
    return EvalCase(
        case_id=case_id,
        category=category,
        send_id=str(row["id"]),
        sent_ts_ms=sent_ts_ms,
        sent_time=str(row["sent_time"]),
        legacy_reply=str(row["text"] or "").strip(),
        legacy_branch=branch,
        addressed_to_self=addressed,
        context=[
            {
                "msg_id": m.msg_id,
                "ts_ms": m.ts_ms,
                "user_id": m.user_id,
                "nickname": m.nickname,
                "text": m.text,
                "is_self": m.is_self,
                "media_summary": m.media_summary,
                "rendered": m.rendered,
            }
            for m in msgs
        ],
        note=note,
    )


def extract_benchmark_cases(
    legacy_db: Path,
    *,
    group_id: str = "100000001",
    self_id: str = "10001",
    self_name: str = "鲸鲸",
    per_category: int = 5,
) -> list[EvalCase]:
    con = open_legacy_readonly(legacy_db)
    cases: list[EvalCase] = []
    seen_send_ids: set[str] = set()

    def pick_rows(sql: str, params: tuple[object, ...], category: str, note: str) -> None:
        rows = con.execute(sql, params).fetchall()
        idx = 0
        for r in rows:
            sid = str(r["id"])
            if sid in seen_send_ids:
                continue
            seen_send_ids.add(sid)
            idx += 1
            cases.append(
                _build_case(
                    con,
                    case_id=f"{category}_{idx:02d}",
                    category=category,
                    row=r,
                    group_id=group_id,
                    self_id=self_id,
                    self_name=self_name,
                    note=note,
                )
            )
            if idx >= per_category:
                break

    try:
        # 1. 不懂梗 / 反复追问「这是什么」的翻车现场（精准过滤日常反问，聚焦真实听不懂新词/黑话）
        pick_rows(
            """
            SELECT id, text, branch, finished_at,
                   datetime(finished_at/1000,'unixepoch','localtime') AS sent_time
            FROM pending_sends
            WHERE group_id = ? AND status = 'sent' AND finished_at IS NOT NULL
              AND (
                text LIKE '%是什么梗%' OR text LIKE '%这是什么梗%' OR text LIKE '%是啥呀%'
                OR text LIKE '%是啥意思%' OR text LIKE '%没听过%' OR text LIKE '%啥意思%'
              )
              AND text NOT LIKE '%陪你睡觉%'
            ORDER BY finished_at DESC
            LIMIT 40
            """,
            (group_id,),
            category="unknown_term",
            note="1.0 听不懂梗/热词而直接追问「这是什么」",
        )

        # 2. 日程 / 烫到嘴 / 上课强行植入或循环复读现场
        pick_rows(
            """
            SELECT id, text, branch, finished_at,
                   datetime(finished_at/1000,'unixepoch','localtime') AS sent_time
            FROM pending_sends
            WHERE group_id = ? AND status = 'sent' AND finished_at IS NOT NULL
              AND (
                text LIKE '%烫%' OR text LIKE '%（上课%' OR text LIKE '%（在上课%'
                OR text LIKE '%像上课%' OR text LIKE '%像我上课%' OR text LIKE '%二食堂%'
              )
            ORDER BY finished_at DESC
            LIMIT 40
            """,
            (group_id,),
            category="life_overinject",
            note="1.0 强行把课表/烫到嘴植入无关话题或循环复读",
        )

        # 3. 1.0 事后判官判为 stale（回复过时错位）的现场
        pick_rows(
            """
            SELECT p.id, p.text, p.branch, p.finished_at,
                   datetime(p.finished_at/1000,'unixepoch','localtime') AS sent_time
            FROM reply_checks rc
            JOIN pending_sends p ON p.id = rc.send_id
            WHERE rc.group_id = ? AND rc.verdict = 'stale'
              AND p.status = 'sent' AND p.finished_at IS NOT NULL
            ORDER BY p.finished_at DESC
            LIMIT 40
            """,
            (group_id,),
            category="stale_mismatch",
            note="1.0 接话过时错位（stale）",
        )

        # 4. 正常自然接话与被 @（防矫枉过正变成冷漠机器）
        pick_rows(
            """
            SELECT p.id, p.text, p.branch, p.finished_at,
                   datetime(p.finished_at/1000,'unixepoch','localtime') AS sent_time
            FROM reply_checks rc
            JOIN pending_sends p ON p.id = rc.send_id
            WHERE rc.group_id = ? AND rc.verdict = 'on_topic'
              AND p.status = 'sent' AND p.finished_at IS NOT NULL
              AND length(p.text) BETWEEN 6 AND 28
            ORDER BY p.finished_at DESC
            LIMIT 40
            """,
            (group_id,),
            category="natural_chat",
            note="1.0 表现较好的自然接话样本（验证 2.0 依然活泼合群）",
        )
    finally:
        con.close()

    return cases


def main() -> None:
    settings = load_settings()
    cases = extract_benchmark_cases(
        settings.legacy_db_path,
        group_id=settings.group_id,
        self_id=settings.self_id,
        self_name=settings.self_name,
        per_category=5,
    )
    settings.eval_output_dir.mkdir(parents=True, exist_ok=True)
    out_path = settings.eval_output_dir / "benchmark_cases.json"
    out_path.write_text(
        json.dumps([asdict(c) for c in cases], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    by_cat: dict[str, int] = {}
    for c in cases:
        by_cat[c.category] = by_cat.get(c.category, 0) + 1
    print(f"已抽取 {len(cases)} 道黄金考题 → {out_path}")
    for cat, cnt in by_cat.items():
        print(f"  - {cat}: {cnt} 道")


if __name__ == "__main__":
    main()
