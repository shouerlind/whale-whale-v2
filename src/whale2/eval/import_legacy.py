from __future__ import annotations

import argparse
import time
from pathlib import Path

from whale2.config import load_settings
from whale2.legacy_db import fetch_merged_window, open_legacy_readonly
from whale2.memory.store import L0Store

# 37,884 条主群原话一次拉全即可；留足余量，未来数据增长仍够用
_FETCH_LIMIT = 100_000
_WRITE_BATCH = 2_000


def count_legacy_rows(legacy_db: Path | str, group_id: str) -> int:
    """只读统计冻结库中可导入的主群原话条数（群友 events + 鲸鲸已发送）。"""
    con = open_legacy_readonly(Path(legacy_db))
    try:
        # 37k 行 UNION + 排序不落系统临时目录（受限环境下 temp 目录可能不可写）
        con.execute("PRAGMA temp_store = MEMORY;")
        row = con.execute(
            """
            SELECT COUNT(*) FROM (
                SELECT id AS msg_id
                FROM events
                WHERE group_id = ? AND type = 'message'

                UNION ALL

                SELECT COALESCE(sent_message_id, id) AS msg_id
                FROM pending_sends
                WHERE group_id = ? AND status = 'sent' AND finished_at IS NOT NULL
            )
            """,
            (group_id, group_id),
        ).fetchone()
        return int(row[0]) if row is not None else 0
    finally:
        con.close()


def import_legacy_to_l0(
    legacy_db: Path | str,
    l0_db: Path | str,
    group_id: str,
    self_id: str,
    self_name: str = "鲸鲸",
) -> int:
    """
    把 1.0 冻结库主群全部合并原话幂等导入 L0 + FTS5，返回本次新增条数。

    幂等性由 `l0_messages.msg_id UNIQUE` + `INSERT OR IGNORE` 保证：
    重复执行时新增条数为 0，总行数不变。冻结库全程只读。
    """
    con = open_legacy_readonly(Path(legacy_db))
    store = L0Store(l0_db)
    added = 0
    try:
        con.execute("PRAGMA temp_store = MEMORY;")
        messages = fetch_merged_window(
            con,
            group_id=group_id,
            self_id=self_id,
            before_ts_ms=9_999_999_999_999,
            limit=_FETCH_LIMIT,
            self_name=self_name,
        )
        for start in range(0, len(messages), _WRITE_BATCH):
            added += store.append_many(messages[start : start + _WRITE_BATCH])
    finally:
        store.close()
        con.close()
    return added


def main(argv: list[str] | None = None) -> int:
    settings = load_settings()
    parser = argparse.ArgumentParser(
        description="把 1.0 冻结库主群原话一次性幂等导入 data/v2_l0.db 的 FTS5 索引"
    )
    parser.add_argument("--legacy-db", type=Path, default=settings.legacy_db_path)
    parser.add_argument("--l0-db", type=Path, default=settings.l0_db_path)
    parser.add_argument("--group-id", default=settings.group_id)
    parser.add_argument("--self-id", default=settings.self_id)
    parser.add_argument("--self-name", default=settings.self_name)
    args = parser.parse_args(argv)

    started = time.perf_counter()
    source_total = count_legacy_rows(args.legacy_db, args.group_id)
    added = import_legacy_to_l0(
        args.legacy_db,
        args.l0_db,
        args.group_id,
        args.self_id,
        args.self_name,
    )

    store = L0Store(args.l0_db)
    try:
        l0_total = store.count()
    finally:
        store.close()
    elapsed = time.perf_counter() - started

    print(
        f"[import-legacy] 源库可导入 {source_total} 条 | 本次新增 {added} 条 | "
        f"L0 现有 {l0_total} 条 | 耗时 {elapsed:.2f}s",
        flush=True,
    )
    if source_total >= _FETCH_LIMIT:
        print(
            f"[import-legacy] 警告：源库条数触达单次上限 {_FETCH_LIMIT}，可能被截断",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
