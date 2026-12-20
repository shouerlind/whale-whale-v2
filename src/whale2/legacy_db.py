from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from pathlib import Path

CST = timezone(timedelta(hours=8))
_CQ_RE = re.compile(r"\[CQ:[^\]]+\]")


@dataclass(frozen=True)
class ChatMessage:
    msg_id: str
    ts_ms: int
    user_id: str
    nickname: str
    text: str
    is_self: bool
    reply_to: str | None = None
    media_summary: str | None = None
    addressed_to_self: bool = False
    directed_elsewhere: bool = False

    @property
    def time_str(self) -> str:
        dt = datetime.fromtimestamp(self.ts_ms / 1000, tz=CST)
        return dt.strftime("%Y-%m-%d %H:%M:%S")

    @property
    def rendered(self) -> str:
        """把消息渲染成带说话人、时间与媒体摘要的紧凑行。"""
        body = _CQ_RE.sub("", self.text or "").replace("\r", " ").replace("\n", " ").strip()
        if self.media_summary:
            summary = self.media_summary.strip()
            body = f"{body} [图/媒体: {summary}]".strip() if body else f"[图/媒体: {summary}]"
        if not body:
            body = "[空/表情]"
        dt = datetime.fromtimestamp(self.ts_ms / 1000, tz=CST)
        tag = "鲸鲸(我)" if self.is_self else self.nickname
        return f"[{dt.strftime('%H:%M:%S')}] {tag}: {body}"


def open_legacy_readonly(db_path: Path) -> sqlite3.Connection:
    """多层写保护只读打开 1.0 冻结归档库，确保永远不会写入任何字节。"""
    resolved = db_path.resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"1.0 冻结库不存在: {resolved}")
    uri = f"file:{resolved.as_posix()}?mode=ro&immutable=1"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only = ON;")
    return con


def fetch_merged_window(
    con: sqlite3.Connection,
    *,
    group_id: str,
    self_id: str,
    before_ts_ms: int,
    limit: int = 40,
    self_name: str = "鲸鲸",
) -> list[ChatMessage]:
    """
    从 1.0 冻结库拉取某时刻之前的合并群聊流：
    主群 events（群友发言）+ pending_sends（鲸鲸自己已发送的发言，因 OneBot reportSelfMessage=false）。
    严格按时间升序返回最近 limit 条。
    """
    sql = """
    SELECT msg_id, ts_ms, user_id, nickname, text, is_self, reply_to, media_summary
    FROM (
        SELECT
            id AS msg_id,
            ts AS ts_ms,
            COALESCE(user_id, '') AS user_id,
            COALESCE(NULLIF(nickname, ''), user_id, '未知群友') AS nickname,
            COALESCE(text, '') AS text,
            0 AS is_self,
            reply_to AS reply_to,
            media_summary AS media_summary
        FROM events
        WHERE group_id = ? AND type = 'message' AND ts < ?

        UNION ALL

        SELECT
            COALESCE(sent_message_id, id) AS msg_id,
            finished_at AS ts_ms,
            ? AS user_id,
            ? AS nickname,
            COALESCE(text, '') AS text,
            1 AS is_self,
            quote_id AS reply_to,
            NULL AS media_summary
        FROM pending_sends
        WHERE group_id = ? AND status = 'sent' AND finished_at IS NOT NULL AND finished_at < ?
    )
    ORDER BY ts_ms DESC
    LIMIT ?
    """
    rows = con.execute(
        sql,
        (group_id, before_ts_ms, self_id, self_name, group_id, before_ts_ms, limit),
    ).fetchall()
    msgs = [
        ChatMessage(
            msg_id=str(r["msg_id"]),
            ts_ms=int(r["ts_ms"]),
            user_id=str(r["user_id"]),
            nickname=str(r["nickname"]),
            text=str(r["text"]),
            is_self=bool(r["is_self"]),
            reply_to=r["reply_to"],
            media_summary=r["media_summary"],
        )
        for r in reversed(rows)
    ]
    return msgs
