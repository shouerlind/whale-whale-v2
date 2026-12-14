from __future__ import annotations

import argparse
import asyncio
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

from whale2.brain.sleep import SleepConsolidator
from whale2.config import load_settings
from whale2.legacy_db import ChatMessage, open_legacy_readonly
from whale2.llm import OpenAICompatClient
from whale2.memory.life import LifeController
from whale2.memory.workspace import MemoryWorkspace

CST = timezone(timedelta(hours=8))


def fetch_day_messages(
    legacy_db: Path,
    *,
    day_str: str,
    group_id: str,
    self_id: str,
    self_name: str = "鲸鲸",
    max_messages: int = 450,
) -> list[ChatMessage]:
    """从 1.0 冻结库只读拉取指定日期（本地时区 YYYY-MM-DD）的主群合并原话。"""
    day_start = datetime.strptime(day_str, "%Y-%m-%d").replace(tzinfo=CST)
    day_end = day_start + timedelta(days=1)
    start_ms = int(day_start.timestamp() * 1000)
    end_ms = int(day_end.timestamp() * 1000)

    con = open_legacy_readonly(legacy_db)
    try:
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
            WHERE group_id = ? AND type = 'message' AND ts >= ? AND ts < ?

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
            WHERE group_id = ? AND status = 'sent'
              AND finished_at IS NOT NULL AND finished_at >= ? AND finished_at < ?
        )
        ORDER BY ts_ms DESC
        LIMIT ?
        """
        rows = con.execute(
            sql,
            (group_id, start_ms, end_ms, self_id, self_name, group_id, start_ms, end_ms, max_messages),
        ).fetchall()
    finally:
        con.close()

    return [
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


async def run_sleep_demo(day_str: str, max_messages: int = 360) -> Path:
    settings = load_settings()
    sandbox_ws = settings.eval_output_dir / f"sleep_sandbox_{day_str}"
    if sandbox_ws.exists():
        shutil.rmtree(sandbox_ws)
    shutil.copytree(settings.workspace_dir, sandbox_ws)

    msgs = fetch_day_messages(
        settings.legacy_db_path,
        day_str=day_str,
        group_id=settings.group_id,
        self_id=settings.self_id,
        self_name=settings.self_name,
        max_messages=max_messages,
    )

    workspace = MemoryWorkspace(sandbox_ws)
    life = LifeController(sandbox_ws / "life_state.json")
    llm = OpenAICompatClient(
        base_url=settings.llm_base_url,
        api_key=settings.llm_api_key,
        default_model=settings.sleep_model,
        timeout_seconds=max(settings.llm_timeout_seconds, 45.0),
    )
    sleeper = SleepConsolidator(
        llm,
        workspace,
        life,
        model=settings.sleep_model,
        disable_thinking=True,
    )

    try:
        report = await sleeper.consolidate(msgs, day_label=day_str, batch_size=120)
    finally:
        await llm.aclose()

    lines = [
        f"# 睡眠期离线整理实测报告（{day_str}）",
        "",
        f"- 离线模型：`{settings.sleep_model}`",
        f"- 消化消息数：{len(msgs)} 条（分 {report.batches_run} 批，总耗时 {report.latency_ms} ms）",
        f"- 防回环拦截条数：{report.filtered_loop_messages}",
        f"- 新挖出黑话词条（{len(report.added_jargon)} 条）：{', '.join(report.added_jargon) or '无'}",
        f"- 更新群友印象卡（{len(report.updated_people)} 位）：{', '.join(report.updated_people) or '无'}",
        "",
        "## 1. 自动挖掘并写入的 JARGON.md",
        "",
        (sandbox_ws / "JARGON.md").read_text(encoding="utf-8").strip(),
        "",
        "## 2. 自动生成的当日大事记（DAILY）",
        "",
    ]
    daily_file = sandbox_ws / "DAILY" / f"{day_str}.md"
    if daily_file.exists():
        lines.append(daily_file.read_text(encoding="utf-8").strip())
    else:
        lines.append("（无）")

    lines.extend(["", "## 3. 自动生成的群友印象卡（PEOPLE/*.md）", ""])
    for card in sorted((sandbox_ws / "PEOPLE").glob("*.md")):
        lines.append(card.read_text(encoding="utf-8").strip())
        lines.append("")

    out_path = settings.eval_output_dir / f"sleep_report_{day_str}.md"
    out_path.write_text("\n".join(lines), encoding="utf-8")
    print(
        f"睡眠整理完成（{day_str}）：{len(msgs)} 条消息 / {report.batches_run} 批 / {report.latency_ms}ms | "
        f"新黑话 {len(report.added_jargon)} 条 | 群友卡 {len(report.updated_people)} 位 | 报告 → {out_path}"
    )
    return out_path


def main() -> None:
    parser = argparse.ArgumentParser(description="对 1.0 某一天真实群聊运行睡眠期离线整理")
    parser.add_argument("--day", type=str, default="2026-11-26", help="日期 YYYY-MM-DD")
    parser.add_argument("--max-messages", type=int, default=360, help="最多拉取多少条消息")
    args = parser.parse_args()
    asyncio.run(run_sleep_demo(day_str=args.day, max_messages=args.max_messages))


if __name__ == "__main__":
    main()
