from __future__ import annotations

import re
import sqlite3
import threading
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from whale2.legacy_db import ChatMessage

_ASCII_WORD_RE = re.compile(r"[a-zA-Z0-9_]+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


def tokenize_for_fts(text: str, max_tokens: int = 64) -> str:
    """
    面向 SQLite FTS5 的中英混合分词：
    - 英文/数字保留小写整词（支持缩写、模型名、人名）
    - 中文连续段切为重叠 2-gram（单字直接保留），无需外部 jieba 或本地向量模型
    """
    tokens: list[str] = []
    for match in _ASCII_WORD_RE.finditer(text.lower()):
        tokens.append(match.group(0))
    for match in _CJK_RUN_RE.finditer(text):
        run = match.group(0)
        if len(run) == 1:
            tokens.append(run)
        else:
            for i in range(len(run) - 1):
                tokens.append(run[i : i + 2])
    if len(tokens) > max_tokens:
        tokens = tokens[:max_tokens]
    return " ".join(tokens)


@dataclass(frozen=True)
class SearchHit:
    msg_id: str
    ts_ms: int
    user_id: str
    nickname: str
    text: str
    is_self: bool
    media_summary: str | None = None
    reply_to: str | None = None

    def to_message(self) -> ChatMessage:
        return ChatMessage(
            msg_id=self.msg_id,
            ts_ms=self.ts_ms,
            user_id=self.user_id,
            nickname=self.nickname,
            text=self.text,
            is_self=self.is_self,
            media_summary=self.media_summary,
            reply_to=self.reply_to,
        )


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS l0_messages (
    rowid_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    msg_id        TEXT UNIQUE NOT NULL,
    ts_ms         INTEGER NOT NULL,
    user_id       TEXT NOT NULL,
    nickname      TEXT NOT NULL,
    text          TEXT NOT NULL,
    media_summary TEXT,
    reply_to      TEXT,
    is_self       INTEGER NOT NULL DEFAULT 0,
    tokens        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_l0_ts ON l0_messages(ts_ms DESC);
CREATE INDEX IF NOT EXISTS idx_l0_user ON l0_messages(user_id, ts_ms DESC);

CREATE TABLE IF NOT EXISTS runtime_kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS l0_fts USING fts5(
    tokens,
    content='l0_messages',
    content_rowid='rowid_id',
    tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS l0_ai AFTER INSERT ON l0_messages BEGIN
    INSERT INTO l0_fts(rowid, tokens) VALUES (new.rowid_id, new.tokens);
END;

CREATE TRIGGER IF NOT EXISTS l0_ad AFTER DELETE ON l0_messages BEGIN
    INSERT INTO l0_fts(l0_fts, rowid, tokens) VALUES ('delete', old.rowid_id, old.tokens);
END;
"""


def count_l0_file(path: Path) -> int:
    """管理台工作线程和统计命令各自使用短时只读连接查看运行库。"""
    if not path.is_file():
        return 0
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as con:
            return int(con.execute("SELECT COUNT(*) FROM l0_messages").fetchone()[0])
    except sqlite3.Error:
        return 0


class L0Store:
    """
    L0 原话档案与 FTS5 全文检索（SpeakerMem-R1 原话优先 + RAW-RAG 思路）。
    不提前压缩原话；那 3.4% 需要翻远期旧账时按关键词或发言人精准召回原话。
    """

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = str(db_path)
        self._owner_thread = threading.get_ident()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._con = sqlite3.connect(self.db_path)
        self._con.row_factory = sqlite3.Row
        self._con.execute("PRAGMA busy_timeout = 3000;")
        # 临时表/排序全放内存：单进程数据量小，且避免受限环境下系统临时目录不可写
        self._con.execute("PRAGMA temp_store = MEMORY;")
        self._init_schema()

    def _init_schema(self) -> None:
        # WAL 是首选；部分网络盘/虚拟盘上 journal 文件不可用，DDL 会静默丢失，
        # 此时自动回退 TRUNCATE，保证文件库仍可正常读写（:memory: 不受影响）。
        last_error: Exception | None = None
        for journal_mode in ("WAL", "TRUNCATE"):
            try:
                self._con.execute(f"PRAGMA journal_mode = {journal_mode};")
                self._con.executescript(_SCHEMA_SQL)
                self._con.commit()
                if self._schema_ready():
                    self._ensure_reply_index()
                    return
            except sqlite3.OperationalError as exc:
                last_error = exc
                self._con.rollback()
        raise RuntimeError(f"L0 SQLite 初始化失败: {self.db_path}") from last_error

    def _ensure_reply_index(self) -> None:
        # 桌面宿主与运行时可能同时打开旧版 L0，持有写锁后再判断是否需要升级。
        with self._con:
            self._con.execute("BEGIN IMMEDIATE")
            columns = {r["name"] for r in self._con.execute("PRAGMA table_info(l0_messages)")}
            if "reply_to" not in columns:
                self._con.execute("ALTER TABLE l0_messages ADD COLUMN reply_to TEXT")
            self._con.execute(
                "CREATE INDEX IF NOT EXISTS idx_l0_reply ON l0_messages(reply_to, ts_ms) "
                "WHERE reply_to IS NOT NULL"
            )

    def _schema_ready(self) -> bool:
        row = self._con.execute(
            "SELECT COUNT(*) FROM sqlite_master "
            "WHERE (type = 'table' AND name IN ('l0_messages', 'l0_fts', 'runtime_kv')) "
            "OR (type = 'trigger' AND name IN ('l0_ai', 'l0_ad'))"
        ).fetchone()
        return bool(row and int(row[0]) == 5)

    def checkpoint(self, mode: str = "TRUNCATE") -> tuple[int, int, int] | None:
        """优雅刷盘 WAL 日志，防止 .db-wal 文件长期膨胀；内存库直接跳过。"""
        if self.db_path == ":memory:":
            return None
        safe_mode = mode.upper() if mode.upper() in {"PASSIVE", "FULL", "RESTART", "TRUNCATE"} else "TRUNCATE"
        try:
            row = self._con.execute(f"PRAGMA wal_checkpoint({safe_mode});").fetchone()
            if row is not None:
                return (int(row[0]), int(row[1]), int(row[2]))
        except sqlite3.Error:
            return None
        return None

    def close(self) -> None:
        try:
            self.checkpoint()
        except Exception:
            pass
        try:
            self._con.close()
        except sqlite3.Error:
            pass

    def count(self) -> int:
        """L0 原话总条数（导入/统计命令验收用）。"""
        if threading.get_ident() != self._owner_thread:
            return count_l0_file(Path(self.db_path))
        row = self._con.execute("SELECT COUNT(*) FROM l0_messages").fetchone()
        return int(row[0]) if row is not None else 0

    def get_kv(self, key: str) -> str | None:
        """读取 runtime_kv 中的运行时游标/状态；不存在返回 None。"""
        row = self._con.execute(
            "SELECT value FROM runtime_kv WHERE key = ?", (key,)
        ).fetchone()
        return str(row["value"]) if row is not None else None

    def set_kv(self, key: str, value: str) -> None:
        """写入 runtime_kv（同 key 覆盖）。"""
        self.set_kv_many({key: value})

    def set_kv_many(self, values: dict[str, str]) -> None:
        with self._con:
            self._con.executemany(
                """
                INSERT INTO runtime_kv(key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                values.items(),
            )

    def messages_since(
        self, after_ts_ms: int, *, limit: int = 400, after_msg_id: str | None = None,
    ) -> list[ChatMessage]:
        """旧游标只看时间，新游标额外定位同一秒内处理到的最后一条消息。"""
        after_row = 2**63 - 1
        if after_msg_id:
            row = self._con.execute(
                "SELECT rowid_id FROM l0_messages WHERE ts_ms = ? AND msg_id = ?",
                (after_ts_ms, after_msg_id),
            ).fetchone()
            if row:
                after_row = row[0]
        rows = self._con.execute(
            """
            SELECT msg_id, ts_ms, user_id, nickname, text, media_summary, is_self, reply_to
            FROM l0_messages
            WHERE (ts_ms, rowid_id) > (?, ?)
            ORDER BY ts_ms ASC, rowid_id ASC
            LIMIT ?
            """,
            (after_ts_ms, after_row, limit),
        ).fetchall()
        return [self._message(r) for r in rows]

    @staticmethod
    def _message(row: sqlite3.Row) -> ChatMessage:
        fields = dict(row)
        fields["is_self"] = bool(row["is_self"])
        return ChatMessage(**fields)

    def recent_messages(self, *, limit: int = 2000) -> list[ChatMessage]:
        """按时间正序返回最近 limit 条原话，供离线风格挖掘与诊断读取。"""
        rows = self._con.execute(
            """
            SELECT msg_id, ts_ms, user_id, nickname, text, media_summary, is_self, reply_to
            FROM l0_messages
            ORDER BY ts_ms DESC, rowid_id DESC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        ).fetchall()
        return [self._message(r) for r in reversed(rows)]

    def by_id(self, msg_id: str) -> ChatMessage | None:
        row = self._con.execute(
            "SELECT msg_id, ts_ms, user_id, nickname, text, media_summary, is_self, reply_to "
            "FROM l0_messages WHERE msg_id = ?", (msg_id,),
        ).fetchone()
        return self._message(row) if row else None

    def replies_to(self, msg_id: str, *, limit: int = 3) -> list[ChatMessage]:
        rows = self._con.execute(
            "SELECT msg_id, ts_ms, user_id, nickname, text, media_summary, is_self, reply_to "
            "FROM l0_messages WHERE reply_to = ? AND is_self = 0 "
            "ORDER BY ts_ms, rowid_id LIMIT ?", (msg_id, limit),
        )
        return [self._message(r) for r in rows]

    def append_many(self, messages: Iterable[ChatMessage]) -> int:
        rows = []
        for m in messages:
            combined = f"{m.nickname} {m.text} {m.media_summary or ''}".strip()
            toks = tokenize_for_fts(combined)
            rows.append(
                (
                    m.msg_id,
                    m.ts_ms,
                    m.user_id,
                    m.nickname,
                    m.text,
                    m.media_summary,
                    m.reply_to,
                    1 if m.is_self else 0,
                    toks,
                )
            )
        if not rows:
            return 0
        with self._con:
            cur = self._con.executemany(
                """
                INSERT OR IGNORE INTO l0_messages
                    (msg_id, ts_ms, user_id, nickname, text, media_summary, reply_to, is_self, tokens)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            return cur.rowcount

    def recent_messages(self, limit: int = 25) -> list[ChatMessage]:
        rows = self._con.execute(
            """
            SELECT msg_id, ts_ms, user_id, nickname, text, media_summary, is_self, reply_to
            FROM l0_messages
            ORDER BY ts_ms DESC, rowid_id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [self._message(r) for r in reversed(rows)]

    def search(
        self,
        query: str,
        *,
        user_id: str | None = None,
        before_ts_ms: int | None = None,
        limit: int = 8,
    ) -> list[SearchHit]:
        toks = tokenize_for_fts(query, max_tokens=16).split()
        if not toks:
            return []
        fts_query = " OR ".join(f'"{t}"' for t in dict.fromkeys(toks))

        clauses = ["l0_fts MATCH ?"]
        params: list[object] = [fts_query]
        if user_id:
            clauses.append("m.user_id = ?")
            params.append(user_id)
        if before_ts_ms is not None:
            clauses.append("m.ts_ms < ?")
            params.append(before_ts_ms)
        params.append(limit)

        sql = f"""
        SELECT m.msg_id, m.ts_ms, m.user_id, m.nickname, m.text, m.media_summary, m.is_self, m.reply_to
        FROM l0_fts
        JOIN l0_messages m ON l0_fts.rowid = m.rowid_id
        WHERE {' AND '.join(clauses)}
        ORDER BY bm25(l0_fts), m.ts_ms DESC
        LIMIT ?
        """
        rows = self._con.execute(sql, params).fetchall()
        return [
            SearchHit(
                msg_id=str(r["msg_id"]),
                ts_ms=int(r["ts_ms"]),
                user_id=str(r["user_id"]),
                nickname=str(r["nickname"]),
                text=str(r["text"]),
                is_self=bool(r["is_self"]),
                media_summary=r["media_summary"],
                reply_to=r["reply_to"],
            )
            for r in rows
        ]
