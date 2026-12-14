from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta
from pathlib import Path

from whale2.brain.sleep import SleepConsolidator
from whale2.config import load_settings
from whale2.eval.run_sleep import fetch_day_messages
from whale2.llm import OpenAICompatClient
from whale2.memory.life import LifeController
from whale2.memory.workspace import MemoryWorkspace


async def run_warmup(days: list[str], max_per_day: int = 240) -> Path:
    """
    对冻结库最近连续多天按时间顺序运行睡眠固结，
    直接预热正式 workspace/（JARGON.md、PEOPLE/*.md、DAILY/*.md），并输出可审阅汇总报告。
    """
    settings = load_settings()
    workspace = MemoryWorkspace(settings.workspace_dir)
    life = LifeController(settings.workspace_dir / "life_state.json")
    llm = OpenAICompatClient(
        base_url=settings.llm_base_url,
        api_key=settings.llm_api_key,
        default_model=settings.sleep_model,
        timeout_seconds=45.0,
        max_retries=1,
    )
    sleeper = SleepConsolidator(
        llm,
        workspace,
        life,
        model=settings.sleep_model,
        disable_thinking=True,
        max_notes_per_person=8,
    )

    summary_rows: list[str] = []
    total_msgs = 0
    total_ms = 0
    all_new_jargon: list[str] = []

    try:
        for day in days:
            msgs = fetch_day_messages(
                settings.legacy_db_path,
                day_str=day,
                group_id=settings.group_id,
                self_id=settings.self_id,
                self_name=settings.self_name,
                max_messages=max_per_day,
            )
            if not msgs:
                summary_rows.append(f"| {day} | 0 | 0 | 无 | 0 |")
                continue
            rep = await sleeper.consolidate(msgs, day_label=day, batch_size=60)
            total_msgs += len(msgs)
            total_ms += rep.latency_ms
            all_new_jargon.extend(rep.added_jargon)
            summary_rows.append(
                f"| {day} | {len(msgs)} | {rep.latency_ms} ms | "
                f"{', '.join(rep.added_jargon) or '—'} | {len(rep.updated_people)} 位 |"
            )
            print(
                f"[warmup {day}] {len(msgs)} 条 / {rep.latency_ms}ms | "
                f"新黑话 {len(rep.added_jargon)} | 更新人物 {len(rep.updated_people)}"
            )
    finally:
        await llm.aclose()

    people_files = sorted((settings.workspace_dir / "PEOPLE").glob("*.md"))
    lines = [
        "# 正式记忆台多日预热审阅报告",
        "",
        f"- 覆盖日期：{days[0]} → {days[-1]}（共 {len(days)} 天）",
        f"- 离线模型：`{settings.sleep_model}`",
        f"- 累计消化消息：{total_msgs} 条（总耗时 {total_ms / 1000:.1f} 秒）",
        f"- 正式黑话词典条目：{len(workspace.load_jargon())} 个别名索引",
        f"- 正式群友印象卡：{len(people_files)} 位（单卡上限 8 条，已去重融合）",
        "",
        "## 按日运行汇总",
        "",
        "| 日期 | 消息数 | 耗时 | 新挖黑话 | 更新人数 |",
        "|---|---:|---:|---|---:|",
        *summary_rows,
        "",
        "## 预热后的正式 JARGON.md",
        "",
        (settings.workspace_dir / "JARGON.md").read_text(encoding="utf-8").strip(),
        "",
        "## 预热后的正式 PEOPLE/*.md",
        "",
    ]
    for pf in people_files:
        lines.append(pf.read_text(encoding="utf-8").strip())
        lines.append("")

    settings.eval_output_dir.mkdir(parents=True, exist_ok=True)
    out_path = settings.eval_output_dir / "warmup_report.md"
    out_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n多日预热完成！审阅报告 → {out_path}")
    return out_path


def _date_range(start_str: str, end_str: str) -> list[str]:
    start = datetime.strptime(start_str, "%Y-%m-%d")
    end = datetime.strptime(end_str, "%Y-%m-%d")
    days: list[str] = []
    cur = start
    while cur <= end:
        days.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)
    return days


def main() -> None:
    parser = argparse.ArgumentParser(description="用冻结库多天真实群聊预热正式 workspace/")
    parser.add_argument("--start", type=str, default="2026-11-24", help="起始日期 YYYY-MM-DD")
    parser.add_argument("--end", type=str, default="2026-11-28", help="结束日期 YYYY-MM-DD")
    parser.add_argument("--max-per-day", type=int, default=240, help="每天最多取多少条")
    args = parser.parse_args()
    asyncio.run(run_warmup(_date_range(args.start, args.end), max_per_day=args.max_per_day))


if __name__ == "__main__":
    main()
