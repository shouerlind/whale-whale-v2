from __future__ import annotations

import json
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import AsyncIterator
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from whale2.channel.onebot11 import IncomingMessage
from whale2.config import Settings
from whale2.launcher_ui import port_is_open, read_web_console_url
from whale2.memory.store import L0Store
from whale2.memory.workspace import MemoryWorkspace
from whale2.runtime.context import GroupContext
from whale2.runtime.runner import WhaleRuntime
from whale2.web.server import LocalWebConsole, validate_loopback_host, validate_memory_rel_path

CST = timezone(timedelta(hours=8))


def _http_request_json(url: str, *, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=3.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def _http_get_json(url: str) -> dict:
    status, payload = _http_request_json(url, method="GET")
    assert status == 200
    return payload


def test_validate_loopback_host_rejects_non_loopback_addresses() -> None:
    assert validate_loopback_host("127.0.0.1") == "127.0.0.1"
    assert validate_loopback_host("localhost") == "127.0.0.1"
    assert validate_loopback_host("::1") == "::1"

    for forbidden in ("0.0.0.0", "::", "192.168.1.10", "10.0.0.1", "example.com", ""):
        with pytest.raises(ValueError):
            validate_loopback_host(forbidden)


def test_web_console_disabled_does_not_listen_and_graceful_close_releases_port(
    tmp_path: Path,
) -> None:
    l0 = L0Store(":memory:")
    try:
        # 1. 禁用开关：不监听任何端口
        settings_off = Settings(
            _env_file=None,
            web_console_enabled=False,
            web_console_host="127.0.0.1",
            web_console_port=0,
            shadow_log_path=tmp_path / "shadow.jsonl",
        )
        ctx_off = GroupContext(settings_off, l0)
        console_off = LocalWebConsole(ctx_off)
        assert console_off.start() is False
        assert console_off.is_running is False
        assert console_off.bound_port is None

        # 2. 启用后绑定随机本机端口，关闭后端口立即释放
        settings_on = Settings(
            _env_file=None,
            web_console_enabled=True,
            web_console_host="127.0.0.1",
            web_console_port=0,
            shadow_log_path=tmp_path / "shadow.jsonl",
        )
        ctx_on = GroupContext(settings_on, l0)
        console_on = LocalWebConsole(ctx_on, service_probe=lambda _h, _p: True)
        assert console_on.start() is True
        port = console_on.bound_port
        assert port is not None and port > 0
        assert port_is_open("127.0.0.1", port) is True

        console_on.stop()
        assert console_on.is_running is False
        assert port_is_open("127.0.0.1", port, timeout=0.2) is False

        # 验证端口确实彻底释放，可重新绑定
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", port))
    finally:
        l0.close()


def test_web_console_readonly_apis_filtering_and_no_secret_leak(tmp_path: Path) -> None:
    ws = MemoryWorkspace(tmp_path / "ws")
    ws.upsert_jargon("反重力", "AI 协作编辑器")
    ws.write_person("u1", "# 群友A\n- 喜欢打游戏")
    ws.write_habits(["遇到日期问题 → 先看北京时间"])
    ws.add_pending_habits(["冷场时 → 轻松抛句日常"], created_date="2026-12-03")

    shadow_log = tmp_path / "shadow_log.jsonl"
    now = datetime.now(tz=CST)
    hist_entry = {
        "ts": (now - timedelta(days=1)).isoformat(),
        "shadow_mode": False,
        "delivered": True,
        "action": "reply",
        "reason": "历史顺口接话",
        "latest_input": "[12:00:00] 群友A: 昨天那款游戏真好玩",
        "reply": "我也刷到实况了看着挺解压",
        "planner_ms": 420,
        "replyer_ms": 680,
    }
    shadow_log.write_text(json.dumps(hist_entry, ensure_ascii=False) + "\n", encoding="utf-8")

    l0 = L0Store(":memory:")
    settings = Settings(
        _env_file=None,
        llm_api_key="SUPER_SECRET_LLM_KEY_12345",
        breeze_api_key="SUPER_SECRET_BREEZE_KEY_999",
        onebot_access_token="SUPER_SECRET_OB_TOKEN",
        shadow_mode=True,
        shadow_log_path=shadow_log,
        l0_db_path=tmp_path / "missing_l0.db",
        workspace_dir=ws.root,
        web_console_enabled=True,
        web_console_host="127.0.0.1",
        web_console_port=0,
    )
    ctx = GroupContext(settings, l0, workspace=ws)
    ctx.health.record_llm_success()
    ctx.health.record_sleep_result(ok=True, detail="ok")

    # 往内存事件环写入 3 条不同类型实时决策
    ctx.decision_ring.record(
        {
            "ts": (now - timedelta(minutes=3)).isoformat(),
            "shadow_mode": True,
            "action": "reply",
            "reason": "查梗后自然回应",
            "latest_input": "[14:01:00] 群友A: 丝之歌终于有消息了",
            "reply": "等了这么多年终于动静啦",
            "lookup": {"query": "丝之歌", "source": "web", "found": True},
            "planner_ms": 300,
            "replyer_ms": 500,
        }
    )
    ctx.decision_ring.record(
        {
            "ts": (now - timedelta(minutes=2)).isoformat(),
            "shadow_mode": True,
            "action": "ignore",
            "reason": "决策解析失败，默认沉默",
            "latest_input": "[14:02:00] 群友B: 哈哈",
            "planner_ms": 200,
        }
    )
    ctx.decision_ring.record(
        {
            "ts": (now - timedelta(minutes=1)).isoformat(),
            "shadow_mode": True,
            "action": "reply",
            "cold_chat": True,
            "reason": "冷场破冰",
            "latest_input": "[13:30:00] 群友A: 拜拜",
            "reply": "刚路过楼下看到只超胖橘猫",
            "planner_ms": 250,
            "replyer_ms": 400,
        }
    )

    console = LocalWebConsole(
        ctx,
        service_probe=lambda _h, p: p == 3425,  # 模拟 magpie 在线、LLBot 离线
    )
    assert console.start() is True
    try:
        base = console.url
        # 1. 首页 HTML
        with urlopen(base + "/", timeout=3.0) as html_resp:
            assert html_resp.status == 200
            html_body = html_resp.read().decode("utf-8")
            assert "鲸鲸 2.0 · 本机观测管理台" in html_body

        # 2. /api/status：快照、健康状态、服务红绿灯、零密钥泄露
        status = _http_get_json(base + "/api/status")
        assert status["shadow_mode"] is True
        assert status["memory"]["jargon_count"] == 1
        assert status["memory"]["pending_habits_count"] == 1
        assert status["services"]["magpie"]["ok"] is True
        assert status["services"]["llbot"]["ok"] is False
        raw_status = json.dumps(status, ensure_ascii=False)
        for secret in ("SUPER_SECRET_LLM_KEY_12345", "SUPER_SECRET_BREEZE_KEY_999", "SUPER_SECRET_OB_TOKEN"):
            assert secret not in raw_status

        # 3. /api/stats?days=7：包含总计与 7 天趋势
        stats = _http_get_json(base + "/api/stats?days=7")
        assert stats["window_days"] == 7
        assert len(stats["daily_trend"]) == 7
        assert stats["total"] >= 1

        # 4. /api/decisions：实时 + 历史合并及多维筛选
        all_dec = _http_get_json(base + "/api/decisions?limit=20")
        assert all_dec["count"] == 4  # 3 条实时环 + 1 条昨日历史文件
        lookup_dec = _http_get_json(base + "/api/decisions?action=lookup")
        assert lookup_dec["count"] == 1 and lookup_dec["items"][0]["lookup"]["query"] == "丝之歌"
        cold_dec = _http_get_json(base + "/api/decisions?action=cold")
        assert cold_dec["count"] == 1 and cold_dec["items"][0]["cold_chat"] is True
        err_dec = _http_get_json(base + "/api/decisions?only_errors=1")
        assert err_dec["count"] == 1 and "失败" in err_dec["items"][0]["reason"]
        q_dec = _http_get_json(base + "/api/decisions?q=%E8%A7%A3%E5%8E%8B")  # 解压
        assert q_dec["count"] == 1 and "解压" in q_dec["items"][0]["reply"]
    finally:
        console.stop()
        l0.close()


async def test_runtime_aclose_stops_web_console_and_launcher_url_reader(tmp_path: Path) -> None:
    class _NullCh:
        async def events(self) -> AsyncIterator[IncomingMessage]:
            if False:
                yield  # pragma: no cover

        async def send_group_message(self, *a, **k):
            return None

        async def send_group_image(self, *a, **k):
            return None

        async def send_group_voice(self, *a, **k):
            return None

        async def send_private_message(self, *a, **k):
            return None

        async def close(self) -> None:
            pass

    l0 = L0Store(":memory:")
    settings = Settings(
        _env_file=None,
        shadow_log_path=tmp_path / "shadow.jsonl",
        web_console_enabled=True,
        web_console_host="127.0.0.1",
        web_console_port=0,
        vision_enabled=False,
    )
    rt = WhaleRuntime(settings, _NullCh(), None, l0)  # type: ignore[arg-type]
    assert rt.web_console is not None
    assert rt.web_console.start() is True
    port = rt.web_console.bound_port
    assert port is not None and port_is_open("127.0.0.1", port) is True

    await rt.aclose()
    assert rt.web_console.is_running is False
    assert port_is_open("127.0.0.1", port, timeout=0.2) is False
    l0.close()

    # launcher_ui 端口读取与默认地址
    env_file = tmp_path / ".env"
    assert read_web_console_url(env_file) == "http://127.0.0.1:18345"
    env_file.write_text("WHALE2_WEB_CONSOLE_PORT=19001\nWHALE2_LLM_API_KEY=secret\n", encoding="utf-8")
    assert read_web_console_url(env_file) == "http://127.0.0.1:19001"


def test_web_console_memory_edit_path_guard_snapshot_diff_and_restore(tmp_path: Path) -> None:
    # 1. 路径白名单与防穿越校验
    assert validate_memory_rel_path("JARGON.md") == "JARGON.md"
    assert validate_memory_rel_path("PEOPLE/u1.md") == "PEOPLE/u1.md"
    assert validate_memory_rel_path("DAILY/2026-12-03.md") == "DAILY/2026-12-03.md"
    for bad in ("../.env", "..\\.env", "PEOPLE/../../.env", "life_state.json", "/etc/passwd", "SOUL.txt"):
        with pytest.raises(ValueError):
            validate_memory_rel_path(bad)

    ws = MemoryWorkspace(tmp_path / "ws")
    (ws.root / "SOUL.md").write_text("# 鲸鲸\n温柔自然\n", encoding="utf-8")
    (ws.root / "JARGON.md").write_text("# JARGON\n- **反重力**：原始释义\n", encoding="utf-8")
    ws.write_person("2000100003", "# 小蓝（2000100003）\n- 喜欢打游戏")
    ws.write_person("u1", "# 群友A\n- 喜欢打游戏")

    l0 = L0Store(":memory:")
    settings = Settings(
        _env_file=None,
        shadow_log_path=tmp_path / "shadow.jsonl",
        snapshots_dir=tmp_path / "snapshots",
        workspace_dir=ws.root,
        web_console_enabled=True,
        web_console_host="127.0.0.1",
        web_console_port=0,
    )
    ctx = GroupContext(settings, l0, workspace=ws)
    console = LocalWebConsole(ctx, service_probe=lambda _h, _p: True)
    assert console.start() is True
    try:
        base = console.url
        # 列表与读取（群友印象卡返回真实昵称 display_name 与 QQ 副标）
        files_resp = _http_get_json(base + "/api/memory/files")
        by_path = {it["path"]: it for it in files_resp["items"]}
        assert "SOUL.md" in by_path and "JARGON.md" in by_path and "PEOPLE/u1.md" in by_path
        assert by_path["PEOPLE/2000100003.md"]["display_name"] == "小蓝"
        assert by_path["PEOPLE/2000100003.md"]["subtitle"] == "QQ 2000100003"
        assert by_path["SOUL.md"]["display_name"] == "人设与性格"

        jargon_doc = _http_get_json(base + "/api/memory/file?path=JARGON.md")
        assert "原始释义" in jargon_doc["content"]

        # 路径穿越与空内容保存均被 400 拒绝
        code_bad_get, _ = _http_request_json(base + "/api/memory/file?path=../.env")
        assert code_bad_get == 400
        code_bad_put, _ = _http_request_json(
            base + "/api/memory/file",
            method="PUT",
            body={"path": "../.env", "content": "HACK=1"},
        )
        assert code_bad_put == 400
        code_empty, _ = _http_request_json(
            base + "/api/memory/file",
            method="PUT",
            body={"path": "JARGON.md", "content": "   "},
        )
        assert code_empty == 400

        # 正常保存自动留前置快照并落盘新内容
        code_ok, save_res = _http_request_json(
            base + "/api/memory/file",
            method="PUT",
            body={"path": "JARGON.md", "content": "# JARGON\n- **反重力**：被改坏的释义"},
        )
        assert code_ok == 200 and save_res["ok"] is True
        snap_id = save_res["snapshot_id"]
        assert "被改坏的释义" in (ws.root / "JARGON.md").read_text(encoding="utf-8")

        # 快照列表与 diff 准确显示改动
        snaps = _http_get_json(base + "/api/snapshots")
        assert snaps["count"] >= 1 and snaps["items"][0]["snapshot_id"] == snap_id
        diff_res = _http_get_json(base + f"/api/snapshots/{snap_id}/diff")
        assert diff_res["count"] == 1
        assert diff_res["diffs"][0]["rel_path"] == "JARGON.md"
        assert "- **反重力**：原始释义" in diff_res["diffs"][0]["diff_text"]
        assert "+- **反重力**：被改坏的释义" in diff_res["diffs"][0]["diff_text"]

        # 一键回滚准确还原被改坏的记忆文件
        code_restore, restore_res = _http_request_json(
            base + f"/api/snapshots/{snap_id}/restore",
            method="POST",
            body={"rel_path": "JARGON.md"},
        )
        assert code_restore == 200 and restore_res["changed"] == ["JARGON.md"]
        restored_text = (ws.root / "JARGON.md").read_text(encoding="utf-8")
        assert "原始释义" in restored_text and "被改坏的释义" not in restored_text
    finally:
        console.stop()
        l0.close()


def test_web_console_habit_approval_and_mark_bad_decision_apis(tmp_path: Path) -> None:
    ws = MemoryWorkspace(tmp_path / "ws")
    ws.add_pending_habits(
        [
            "提到星期日期 → 先看当前北京时间",
            "群友刷表情包 → 别逢图必评",
        ],
        evidence="群友反馈",
        created_date="2026-12-03",
    )
    reg_path = tmp_path / "eval_data" / "regression_cases.json"
    l0 = L0Store(":memory:")
    settings = Settings(
        _env_file=None,
        shadow_log_path=tmp_path / "shadow.jsonl",
        l0_db_path=tmp_path / "missing_l0.db",
        workspace_dir=ws.root,
        web_console_enabled=True,
        web_console_host="127.0.0.1",
        web_console_port=0,
    )
    ctx = GroupContext(settings, l0, workspace=ws)
    console = LocalWebConsole(
        ctx,
        service_probe=lambda _h, _p: True,
        regression_cases_path=reg_path,
    )
    assert console.start() is True
    try:
        base = console.url
        # 1. 待审习惯列表 + 采纳 + 驳回 + 手动新增
        habits = _http_get_json(base + "/api/habits/pending")
        assert [h["habit_id"] for h in habits["pending"]] == ["h1", "h2"]

        code_app, app_res = _http_request_json(base + "/api/habits/pending/h1/approve", method="POST", body={})
        assert code_app == 200 and app_res["ok"] is True
        assert "提到星期日期 → 先看当前北京时间" in ws.load_habits()

        code_rej, rej_res = _http_request_json(base + "/api/habits/pending/h2/reject", method="POST", body={})
        assert code_rej == 200 and rej_res["ok"] is True
        assert ws.load_pending_habits() == []
        assert "逢图必评" not in ws.render_habits()

        code_404, _ = _http_request_json(base + "/api/habits/pending/h99/approve", method="POST", body={})
        assert code_404 == 404

        code_man, man_res = _http_request_json(
            base + "/api/habits/manual",
            method="POST",
            body={"rule": "接话时 → 别整句照抄群友开头"},
        )
        assert code_man == 200 and man_res["added"] is True
        assert "接话时 → 别整句照抄群友开头" in ws.load_habits()

        # 2. 决策流一键标反例：自动脱敏入回归考卷，并同步写入 FEEDBACK_LOG.md
        code_bad, bad_res = _http_request_json(
            base + "/api/decisions/mark-bad",
            method="POST",
            body={
                "entry": {
                    "ts": "2026-12-03T12:10:00+08:00",
                    "action": "reply",
                    "addressed": False,
                    "reason": "回复张三真名",
                    "latest_input": "[12:09:58] 张三真名: 赛博梗 联系 10002",
                    "reply": "张三真名 说的赛博梗是啥呀",
                },
                "description": "不懂黑话又追问是啥呀",
                "expected_action": "ignore",
                "must_not_contain": "是啥呀, 这是什么",
                "record_feedback": True,
            },
        )
        assert code_bad == 200 and bad_res["ok"] is True
        assert bad_res["feedback_recorded"] is True
        saved_raw = reg_path.read_text(encoding="utf-8")
        assert "张三真名" not in saved_raw
        assert "10002" not in saved_raw
        assert "群友A" in saved_raw
        assert "是啥呀" in saved_raw
        feedbacks = ws.read_pending_feedback()
        assert len(feedbacks) == 1 and "不懂黑话又追问是啥呀" in feedbacks[0]
    finally:
        console.stop()
        l0.close()
