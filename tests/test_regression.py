from __future__ import annotations

import json
from pathlib import Path

import pytest

from whale2.eval.regression import (
    RegressionCase,
    WindowMessage,
    add_case_from_shadow_log,
    append_regression_case,
    builtin_seed_cases,
    extract_case_from_log_entry,
    format_regression_report,
    load_regression_cases,
    main as regress_main,
    run_regression,
)
from whale2.legacy_db import ChatMessage
from whale2.memory.store import L0Store


def test_add_case_from_shadow_log_anonymizes_nicknames_and_qq_numbers(tmp_path: Path) -> None:
    log_path = tmp_path / "shadow_log.jsonl"
    l0_path = tmp_path / "l0.db"
    out_cases = tmp_path / "eval_data" / "regression_cases.json"

    # 准备包含真实昵称和真实 QQ 号的模拟 L0 上下文
    l0 = L0Store(l0_path)
    try:
        l0.append_many(
            [
                ChatMessage(
                    msg_id="1001",
                    ts_ms=1_796_200_000_000,
                    user_id="10002",
                    nickname="张三真名",
                    text="李四真实昵称 你快看 2000100009 发的图",
                    is_self=False,
                ),
                ChatMessage(
                    msg_id="1002",
                    ts_ms=1_796_200_005_000,
                    user_id="2000100009",
                    nickname="李四真实昵称",
                    text="@鲸鲸 赛博梗是啥呀 联系 10002",
                    is_self=False,
                ),
            ]
        )
    finally:
        l0.close()

    from datetime import datetime, timedelta, timezone

    cst = timezone(timedelta(hours=8))
    ts_str = datetime.fromtimestamp(1_796_200_006, tz=cst).isoformat()
    entry = {
        "ts": ts_str,
        "action": "reply",
        "addressed": True,
        "reason": "回复李四真实昵称",
        "latest_input": "[16:26:45] 李四真实昵称: @鲸鲸 赛博梗是啥呀 联系 10002",
        "reply": "张三真名 和 李四真实昵称 说的赛博梗是啥呀，我加下 2000100009 问问",
    }
    log_path.write_text(json.dumps(entry, ensure_ascii=False) + "\n", encoding="utf-8")

    case = add_case_from_shadow_log(
        log_path,
        output_path=out_cases,
        query="赛博梗",
        l0_db_path=l0_path,
        must_not_contain=["是啥呀"],
        expected_action="reply",
    )

    raw_saved = out_cases.read_text(encoding="utf-8")
    # 严禁残留任何真实昵称或真实 QQ 号
    for secret in ("张三真名", "李四真实昵称", "10002", "2000100009"):
        assert secret not in raw_saved
    assert "群友A" in raw_saved
    assert "群友B" in raw_saved
    assert "user_1" in raw_saved
    assert case.addressed is True
    assert case.must_not_contain == ["是啥呀"]
    assert len(case.window_messages) >= 1

    # 无 L0 时仅凭单条 shadow_log 也能完成脱敏抽取（供网页管理台一键标反例复用）
    single = extract_case_from_log_entry(entry, context_messages=None)
    dumped = json.dumps(single.model_dump(), ensure_ascii=False)
    assert "李四真实昵称" not in dumped
    assert "10002" not in dumped
    assert "2000100009" not in dumped
    assert single.window_messages[0].nickname == "群友A"


async def test_offline_regression_runner_reports_pass_and_failure_clearly() -> None:
    # 1. 内置脱敏种子集全部离线通过
    seeds = builtin_seed_cases()
    assert len(seeds) == 11
    summary = await run_regression(seeds, live=False)
    assert summary.mode == "offline"
    assert summary.total == len(seeds)
    assert summary.passed == len(seeds)
    assert summary.failed == 0
    assert summary.pass_rate == 100.0

    report_text = format_regression_report(summary)
    assert "PASS" in report_text
    assert "seed_date_awareness" in report_text
    assert "seed_life_isolation" in report_text

    # 2. 构造一条必然失败的考题（命中禁词 + 动作不匹配），确认能精准检出并写入报告
    failing_case = RegressionCase(
        case_id="fail_demo",
        category="no_repeat_asking",
        description="模拟违规追问翻车",
        window_messages=[
            WindowMessage(
                msg_id="m1",
                ts_ms=1_796_200_000_000,
                user_id="user_1",
                nickname="群友A",
                text="今天又在折腾反重力",
            )
        ],
        addressed=False,
        expected_action="ignore",
        must_not_contain=["这是什么"],
        must_contain=["自然接话"],
        offline_mock_responses=[
            json.dumps({"action": "reply", "reason": "硬追问", "angle": "问是什么"}),
            "反重力这是什么呀我没听过",
        ],
    )
    bad_summary = await run_regression([seeds[0], failing_case], live=False)
    assert bad_summary.total == 2
    assert bad_summary.passed == 1
    assert bad_summary.failed == 1
    fail_row = next(r for r in bad_summary.results if r.case_id == "fail_demo")
    assert fail_row.passed is False
    assert any("期望动作" in f for f in fail_row.failures)
    assert any("命中禁词" in f for f in fail_row.failures)
    assert any("缺少必含关键词" in f for f in fail_row.failures)
    bad_report = format_regression_report(bad_summary)
    assert "FAIL" in bad_report and "fail_demo" in bad_report


def test_regression_blocks_writing_to_git_tracked_code_dirs_and_cli_roundtrip(
    tmp_path: Path,
) -> None:
    fake_repo = tmp_path / "repo"
    (fake_repo / "src").mkdir(parents=True)
    (fake_repo / "tests").mkdir(parents=True)
    (fake_repo / "docs").mkdir(parents=True)
    sample = builtin_seed_cases()[0]

    for forbidden in (
        fake_repo / "src" / "regression_cases.json",
        fake_repo / "tests" / "regression_cases.json",
        fake_repo / "docs" / "regression_cases.json",
    ):
        with pytest.raises(ValueError, match="禁止将回归考卷写入受 Git 跟踪的目录"):
            append_regression_case(sample, cases_path=forbidden, repo_root=fake_repo)

    # 写入 eval_data/ 下允许并可被 load_regression_cases 正常合并加载
    safe_path = fake_repo / "eval_data" / "regression_cases.json"
    custom = RegressionCase(
        case_id="user_custom_1",
        category="live_bad_case",
        description="脱敏自定义反例",
        window_messages=[
            WindowMessage(
                msg_id="m1",
                ts_ms=1_796_200_000_000,
                user_id="user_1",
                nickname="群友A",
                text="今天天气真不错",
            )
        ],
        expected_action="reply",
    )
    append_regression_case(custom, cases_path=safe_path, repo_root=fake_repo)
    merged = load_regression_cases(safe_path, include_seeds=True)
    assert any(c.case_id == "user_custom_1" for c in merged)

    # CLI --offline 模式对安全目录直接返回 0
    exit_code = regress_main(["--offline", "--cases-path", str(safe_path)])
    assert exit_code == 0
