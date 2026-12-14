from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from whale2.brain.agent import WhaleAgent
from whale2.brain.planner import Planner
from whale2.brain.replyer import Replyer
from whale2.brain.single_hop import SingleHopBrain
from whale2.config import load_settings
from whale2.legacy_db import ChatMessage, fetch_merged_window, open_legacy_readonly
from whale2.llm import OpenAICompatClient
from whale2.memory.life import LifeController
from whale2.memory.store import L0Store
from whale2.memory.workspace import MemoryWorkspace
from whale2.tools.lookup import LookupService


def _build_in_memory_l0(legacy_db: Path, group_id: str, self_id: str, self_name: str) -> L0Store:
    """将冻结主档里的全部主群合并原话导入内存 FTS5，供翻旧账检索（不碰冻结库一字节）。"""
    store = L0Store(":memory:")
    con = open_legacy_readonly(legacy_db)
    try:
        all_msgs = fetch_merged_window(
            con,
            group_id=group_id,
            self_id=self_id,
            before_ts_ms=9_999_999_999_999,
            limit=50_000,
            self_name=self_name,
        )
        store.append_many(all_msgs)
    finally:
        con.close()
    return store


async def run_ab_eval(
    limit: int | None = None,
    category: str | None = None,
    single_hop: bool = False,
) -> Path:
    settings = load_settings()
    cases_path = settings.eval_output_dir / "benchmark_cases.json"
    if not cases_path.exists():
        raise FileNotFoundError(f"请先运行 uv run whale2-extract 生成考卷: {cases_path}")

    raw_cases = json.loads(cases_path.read_text(encoding="utf-8"))
    if category:
        raw_cases = [c for c in raw_cases if c["category"] == category]
    if limit is not None:
        raw_cases = raw_cases[:limit]

    workspace = MemoryWorkspace(settings.workspace_dir)
    life = LifeController(settings.workspace_dir / "life_state.json")
    l0 = _build_in_memory_l0(
        settings.legacy_db_path,
        settings.group_id,
        settings.self_id,
        settings.self_name,
    )
    lookup = LookupService(workspace, l0, web_enabled=settings.web_lookup_enabled)
    llm = OpenAICompatClient(
        base_url=settings.llm_base_url,
        api_key=settings.llm_api_key,
        default_model=settings.fast_model,
        timeout_seconds=settings.llm_timeout_seconds,
    )
    if single_hop:
        agent = SingleHopBrain(
            llm,
            workspace,
            lookup,
            life,
            model=settings.fast_model,
            disable_thinking=settings.fast_disable_thinking,
        )
        mode_name = "单跳极速（Single-Hop）"
    else:
        planner = Planner(
            llm,
            workspace,
            model=settings.fast_model,
            disable_thinking=settings.fast_disable_thinking,
        )
        replyer = Replyer(
            llm,
            workspace,
            model=settings.fast_model,
            disable_thinking=settings.fast_disable_thinking,
        )
        agent = WhaleAgent(planner, replyer, lookup, life)
        mode_name = "两跳分离（Planner + Replyer）"

    lines: list[str] = [
        f"# Whale Whale 1.0 vs 2.0 真实群聊盲测对比报告（{mode_name}）",
        "",
        f"- 代理地址：`{settings.llm_base_url}`",
        f"- 热路径模型：`{settings.fast_model}`（disable_thinking={settings.fast_disable_thinking}）",
        f"- 模式：{mode_name}",
        f"- 评测题数：{len(raw_cases)}",
        "",
    ]

    try:
        for idx, c in enumerate(raw_cases, 1):
            msgs = [
                ChatMessage(
                    msg_id=str(m["msg_id"]),
                    ts_ms=int(m["ts_ms"]),
                    user_id=str(m["user_id"]),
                    nickname=str(m["nickname"]),
                    text=str(m["text"]),
                    is_self=bool(m["is_self"]),
                    media_summary=m.get("media_summary"),
                )
                for m in c["context"]
            ]
            result = await agent.process_turn(
                msgs,
                addressed_to_self=bool(c["addressed_to_self"]),
                before_ts_ms=int(c["sent_ts_ms"]),
            )

            snippet = "\n".join(f"> {m.rendered}" for m in msgs[-8:])
            lines.append(f"## {idx}. [{c['category']}] {c['case_id']}（{c['sent_time']}）")
            lines.append("")
            lines.append(f"考题说明：{c.get('note', '')}")
            lines.append("")
            lines.append("**最近群聊上下文（最后 8 条）：**")
            lines.append(snippet)
            lines.append("")
            lines.append(f"- **1.0 当年原话**：`{c['legacy_reply']}`")
            lines.append(
                f"- **2.0 决策**：`{result.decision.action.value}`（理由：{result.decision.reason}｜耗时 planner={result.planner_ms}ms, replyer={result.replyer_ms}ms）"
            )
            if result.lookup:
                lines.append(
                    f"- **2.0 后台查梗/翻旧账**：query=`{result.lookup.query}`，source=`{result.lookup.source}`，found={result.lookup.found}"
                )
            if result.reply:
                lines.append(f"- **2.0 新回复**：`{result.reply}`")
            else:
                lines.append("- **2.0 新回复**：*（主动选择沉默/等待，不强行插话）*")
            lines.append("")
            print(
                f"[{idx}/{len(raw_cases)}] {c['case_id']} -> {result.decision.action.value} | "
                f"1.0={c['legacy_reply'][:24]!r} | 2.0={(result.reply or '<沉默>')[:24]!r}"
            )
    finally:
        await llm.aclose()
        l0.close()

    report_name = "ab_report_single_hop.md" if single_hop else "ab_report.md"
    report_path = settings.eval_output_dir / report_name
    report_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n对比报告已生成 → {report_path}")
    return report_path


def main() -> None:
    parser = argparse.ArgumentParser(description="运行 1.0 vs 2.0 历史真数据 A/B 对比")
    parser.add_argument("--limit", type=int, default=None, help="最多跑几道题")
    parser.add_argument(
        "--category",
        type=str,
        default=None,
        choices=["unknown_term", "life_overinject", "stale_mismatch", "natural_chat"],
        help="只跑指定类别",
    )
    parser.add_argument("--single-hop", action="store_true", help="使用单跳极速合并模式对比")
    args = parser.parse_args()
    asyncio.run(run_ab_eval(limit=args.limit, category=args.category, single_hop=args.single_hop))


if __name__ == "__main__":
    main()
