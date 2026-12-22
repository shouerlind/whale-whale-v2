"""单进程多群路由器、物理隔离记忆台与管理台多群切换离线单测。"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

import pytest
import websockets

from whale2.channel.onebot11 import IncomingMessage, OneBot11Client
from whale2.config import Settings
from whale2.desktop.settings_store import read_safe_settings, save_settings_payload
from whale2.llm import LLMResponse
from whale2.memory.store import L0Store
from whale2.memory.workspace import MemoryWorkspace
from whale2.runtime.context import GroupContext
from whale2.runtime.multigroup import MultiGroupRuntime, _build_single_group_runtime
from whale2.tools.vision import VisionCache
from whale2.web.server import LocalWebConsole


class _FakeChannel:
    def __init__(self, events_list: list[IncomingMessage] | None = None) -> None:
        self._events = list(events_list or [])
        self.sent_group: list[tuple[str, str, str | None]] = []
        self.sent_private: list[tuple[str, str]] = []
        self.closed = False

    async def events(self) -> AsyncIterator[IncomingMessage]:
        for ev in self._events:
            yield ev

    async def send_group_message(
        self,
        group_id: str,
        text: str,
        *,
        reply_to: str | None = None,
    ) -> str | None:
        self.sent_group.append((group_id, text, reply_to))
        return f"sent_{len(self.sent_group)}"

    async def send_group_voice(self, group_id: str, audio_path: Path) -> str | None:
        return None

    async def send_group_image(self, group_id: str, image_path: Path) -> str | None:
        return None

    async def send_private_message(self, user_id: str, text: str) -> str | None:
        self.sent_private.append((user_id, text))
        return f"priv_{len(self.sent_private)}"

    async def close(self) -> None:
        self.closed = True


class _FakeLLM:
    def __init__(self) -> None:
        self.calls: list[list[dict[str, str]]] = []

    def with_timeout(self, timeout_seconds: float) -> _FakeLLM:
        return self

    async def chat(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        temperature: float = 0.7,
        max_tokens: int = 512,
        disable_thinking: bool = False,
        json_mode: bool = False,
    ) -> LLMResponse:
        self.calls.append(messages)
        user_text = str(messages[-1].get("content", "")) if messages else ""
        if "A群暗号" in user_text:
            payload = {
                "action": "reply",
                "vibe": "casual",
                "reason": "接A群话题",
                "reply": "A群收到啦",
            }
        elif "B群暗号" in user_text:
            payload = {
                "action": "reply",
                "vibe": "casual",
                "reason": "接B群话题",
                "reply": "B群收到啦",
            }
        else:
            payload = {"action": "ignore", "reason": "略过"}
        return LLMResponse(
            content=json.dumps(payload, ensure_ascii=False),
            latency_ms=5,
            model=model or "fake",
            usage={},
        )


def _http_json(url: str, *, method: str = "GET", body: dict[str, Any] | None = None) -> dict[str, Any]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = Request(url, data=data, headers=headers, method=method)
    with urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def test_settings_extra_groups_and_for_group(tmp_path: Path) -> None:
    s = Settings(
        _env_file=None,
        group_id="100001",
        extra_group_ids="100002, 100001，100003, 100002",
        workspace_dir=tmp_path / "workspace",
        l0_db_path=tmp_path / "data" / "v2_l0.db",
        shadow_log_path=tmp_path / "data" / "shadow_log.jsonl",
        snapshots_dir=tmp_path / "data" / "snapshots",
        web_console_enabled=True,
        breeze_checkin_enabled=True,
    )
    assert s.extra_group_id_list == ["100002", "100003"]
    assert s.all_group_ids == ["100001", "100002", "100003"]
    assert s.for_group("100001") is s

    sub = s.for_group("100002")
    assert sub.group_id == "100002"
    assert sub.extra_group_ids == ""
    assert sub.workspace_dir == tmp_path / "workspace" / "GROUPS" / "100002"
    assert sub.l0_db_path == tmp_path / "data" / "groups" / "100002" / "v2_l0.db"
    assert sub.shadow_log_path == tmp_path / "data" / "groups" / "100002" / "shadow_log.jsonl"
    assert sub.snapshots_dir == tmp_path / "data" / "groups" / "100002" / "snapshots"
    assert sub.web_console_enabled is False
    assert sub.breeze_checkin_enabled is False


def test_memory_workspace_shared_soul_inheritance_and_override(tmp_path: Path) -> None:
    main_ws = MemoryWorkspace(tmp_path / "workspace")
    main_ws.ensure_initialized()
    (main_ws.root / "SOUL.md").write_text("# 鲸鲸主群核心人设\n轻松随和", encoding="utf-8")
    (main_ws.root / "GROUP.md").write_text("# 主群背景\n热闹大群", encoding="utf-8")

    sub_ws = MemoryWorkspace(
        tmp_path / "workspace" / "GROUPS" / "100002",
        shared_soul_path=main_ws.root / "SOUL.md",
    )
    sub_ws.ensure_initialized()

    # 副群初始化不主动写本地 SOUL.md，自动继承主群
    assert not (sub_ws.root / "SOUL.md").exists()
    assert "鲸鲸主群核心人设" in sub_ws.soul
    assert "热闹大群" not in sub_ws.group_vibe

    # 副群显式保存本地 SOUL.md 后转为独立覆盖，不污染主群
    (sub_ws.root / "SOUL.md").write_text("# 副群专属人设\n更熟更放松", encoding="utf-8")
    assert "副群专属人设" in sub_ws.soul
    assert "鲸鲸主群核心人设" in main_ws.soul


@pytest.mark.asyncio
async def test_onebot11_client_multi_group_filter() -> None:
    frames = [
        {
            "post_type": "message",
            "message_type": "group",
            "group_id": 100001,
            "user_id": 2001,
            "message_id": 11,
            "message": [{"type": "text", "data": {"text": "来自A群"}}],
            "sender": {"nickname": "阿甲"},
            "time": 1700000001,
        },
        {
            "post_type": "message",
            "message_type": "group",
            "group_id": 999999,
            "user_id": 2002,
            "message_id": 12,
            "message": [{"type": "text", "data": {"text": "来自未订阅群"}}],
            "sender": {"nickname": "路人"},
            "time": 1700000002,
        },
        {
            "post_type": "message",
            "message_type": "group",
            "group_id": 100002,
            "user_id": 2003,
            "message_id": 13,
            "message": [{"type": "text", "data": {"text": "来自B群"}}],
            "sender": {"nickname": "阿乙"},
            "time": 1700000003,
        },
        {
            "post_type": "message",
            "message_type": "private",
            "user_id": 8888,
            "message_id": 14,
            "message": [{"type": "text", "data": {"text": "私聊状态"}}],
            "sender": {"nickname": "主人"},
            "time": 1700000004,
        },
    ]

    async def _handler(ws: Any) -> None:
        for frame in frames:
            await ws.send(json.dumps(frame, ensure_ascii=False))
        await asyncio.sleep(0.2)

    async with websockets.serve(_handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = OneBot11Client(
            f"ws://127.0.0.1:{port}",
            self_id="10000",
            target_group_ids=["100001", "100002"],
        )
        received: list[IncomingMessage] = []
        async for ev in client.events():
            received.append(ev)
            if len(received) >= 3:
                await client.close()
                break

    assert [(e.group_id, e.is_private, e.text) for e in received] == [
        ("100001", False, "来自A群"),
        ("100002", False, "来自B群"),
        ("", True, "私聊状态"),
    ]


@pytest.mark.asyncio
async def test_multigroup_runtime_strict_isolation_and_private_routing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("whale2.runtime.delivery.calc_typing_delay_seconds", lambda *a, **k: 0.0)
    base_settings = Settings(
        _env_file=None,
        group_id="100001",
        extra_group_ids="100002",
        self_id="10000",
        self_name="鲸鲸",
        owner_ids="8888",
        shadow_mode=False,
        single_hop=True,
        vision_enabled=False,
        web_lookup_enabled=False,
        voice_enabled=False,
        proactive_enabled=False,
        breeze_checkin_enabled=False,
        web_console_enabled=False,
        debounce_seconds=0.0,
        mention_debounce_seconds=0.0,
        min_gap_seconds=0.0,
        workspace_dir=tmp_path / "workspace",
        l0_db_path=tmp_path / "data" / "v2_l0.db",
        shadow_log_path=tmp_path / "data" / "shadow_log.jsonl",
        snapshots_dir=tmp_path / "data" / "snapshots",
    )

    channel = _FakeChannel()
    llm = _FakeLLM()
    vision = VisionCache(
        base_settings.l0_db_path,
        llm_base_url="http://127.0.0.1:9",
        llm_api_key="test",
        vision_model="fake-vision",
        enabled=False,
    )

    rt_a, store_a = _build_single_group_runtime(
        base_settings,
        channel=channel,  # type: ignore[arg-type]
        llm=llm,  # type: ignore[arg-type]
        vision=vision,
    )
    sub_settings = base_settings.for_group("100002")
    rt_b, store_b = _build_single_group_runtime(
        sub_settings,
        channel=channel,  # type: ignore[arg-type]
        llm=llm,  # type: ignore[arg-type]
        vision=vision,
        shared_soul_path=base_settings.workspace_dir / "SOUL.md",
    )
    # 屏蔽真实系统时钟作息，确保单测在任意时段秒级稳定通过
    rt_a.life = None
    rt_b.life = None

    multi = MultiGroupRuntime(
        base_settings,
        channel,  # type: ignore[arg-type]
        {"100001": rt_a, "100002": rt_b},
        [store_a, store_b],
    )

    now_ms = int(time.time() * 1000)
    try:
        await multi.handle_incoming(
            IncomingMessage(
                msg_id="m1",
                group_id="100001",
                user_id="2001",
                nickname="阿甲",
                text="鲸鲸 A群暗号",
                ts_ms=now_ms,
                mentions=["10000"],
            )
        )
        await multi.handle_incoming(
            IncomingMessage(
                msg_id="m2",
                group_id="100002",
                user_id="2002",
                nickname="阿乙",
                text="鲸鲸 B群暗号",
                ts_ms=now_ms + 100,
                mentions=["10000"],
            )
        )
        await multi.handle_incoming(
            IncomingMessage(
                msg_id="m3",
                group_id="",
                user_id="8888",
                nickname="主人",
                text="状态",
                ts_ms=now_ms + 200,
                is_private=True,
            )
        )

        # 等待两个群的防抖触发与异步回复任务完成
        for _ in range(40):
            if len(channel.sent_group) >= 2:
                break
            await asyncio.sleep(0.02)

        # 两个群的 L0 数据库严格隔离，互不串台
        msgs_a = [m.text for m in store_a.recent_messages(limit=20)]
        msgs_b = [m.text for m in store_b.recent_messages(limit=20)]
        assert any("A群暗号" in t for t in msgs_a)
        assert not any("B群暗号" in t for t in msgs_a)
        assert any("B群暗号" in t for t in msgs_b)
        assert not any("A群暗号" in t for t in msgs_b)

        # 发送通道精准落到各自群号，私聊状态汇总展示全部平等群
        assert any(gid == "100001" and "A群收到啦" in txt for gid, txt, _ in channel.sent_group)
        assert any(gid == "100002" and "B群收到啦" in txt for gid, txt, _ in channel.sent_group)
        assert any(
            uid == "8888" and "100001" in txt and "100002" in txt
            for uid, txt in channel.sent_private
        )

        # 私聊闭麦/开麦默认对所有群生效，加群号可单独控制
        await multi.handle_incoming(
            IncomingMessage(
                msg_id="m4",
                group_id="",
                user_id="8888",
                nickname="主人",
                text="闭麦",
                ts_ms=now_ms + 300,
                is_private=True,
            )
        )
        assert rt_a.ctx.muted is True
        assert rt_b.ctx.muted is True

        await multi.handle_incoming(
            IncomingMessage(
                msg_id="m5",
                group_id="",
                user_id="8888",
                nickname="主人",
                text="开麦 100002",
                ts_ms=now_ms + 400,
                is_private=True,
            )
        )
        assert rt_a.ctx.muted is True
        assert rt_b.ctx.muted is False

        await multi.handle_incoming(
            IncomingMessage(
                msg_id="m6",
                group_id="",
                user_id="8888",
                nickname="主人",
                text="开麦",
                ts_ms=now_ms + 500,
                is_private=True,
            )
        )
        assert rt_a.ctx.muted is False
        assert rt_b.ctx.muted is False

        # 私聊切影子/正式同步全部群
        await multi.handle_incoming(
            IncomingMessage(
                msg_id="m7",
                group_id="",
                user_id="8888",
                nickname="主人",
                text="影子",
                ts_ms=now_ms + 600,
                is_private=True,
            )
        )
        assert rt_a.ctx.settings.shadow_mode is True
        assert rt_b.ctx.settings.shadow_mode is True

        await multi.handle_incoming(
            IncomingMessage(
                msg_id="m8",
                group_id="",
                user_id="8888",
                nickname="主人",
                text="正式",
                ts_ms=now_ms + 700,
                is_private=True,
            )
        )
        assert rt_a.ctx.settings.shadow_mode is False
        assert rt_b.ctx.settings.shadow_mode is False

        # 记习惯支持单群指定或全群同步
        await multi.handle_incoming(
            IncomingMessage(
                msg_id="m9",
                group_id="",
                user_id="8888",
                nickname="主人",
                text="记习惯 100002 仅二群专属习惯",
                ts_ms=now_ms + 800,
                is_private=True,
            )
        )
        assert rt_a.ctx.workspace is not None and rt_b.ctx.workspace is not None
        assert "仅二群专属习惯" in rt_b.ctx.workspace.load_habits()
        assert "仅二群专属习惯" not in rt_a.ctx.workspace.load_habits()

        await multi.handle_incoming(
            IncomingMessage(
                msg_id="m10",
                group_id="",
                user_id="8888",
                nickname="主人",
                text="记习惯 全群通用习惯",
                ts_ms=now_ms + 900,
                is_private=True,
            )
        )
        assert "全群通用习惯" in rt_a.ctx.workspace.load_habits()
        assert "全群通用习惯" in rt_b.ctx.workspace.load_habits()
    finally:
        await multi.aclose()
        await multi.aclose()  # 幂等关闭校验
        vision.close()


def test_web_console_multigroup_switching(tmp_path: Path) -> None:
    s_main = Settings(
        _env_file=None,
        group_id="100001",
        extra_group_ids="100002",
        workspace_dir=tmp_path / "workspace",
        l0_db_path=tmp_path / "data" / "v2_l0.db",
        shadow_log_path=tmp_path / "data" / "shadow_log.jsonl",
        snapshots_dir=tmp_path / "data" / "snapshots",
        web_console_enabled=True,
        web_console_host="127.0.0.1",
        web_console_port=0,
    )
    ws_main = MemoryWorkspace(s_main.workspace_dir)
    ws_main.ensure_initialized()
    (ws_main.root / "SOUL.md").write_text("# 主群灵魂内容", encoding="utf-8")
    (ws_main.root / "GROUP.md").write_text("# 主群原背景", encoding="utf-8")
    l0_main = L0Store(s_main.l0_db_path)
    ctx_main = GroupContext(s_main, l0_main, workspace=ws_main)

    s_sub = s_main.for_group("100002")
    ws_sub = MemoryWorkspace(s_sub.workspace_dir, shared_soul_path=ws_main.root / "SOUL.md")
    ws_sub.ensure_initialized()
    l0_sub = L0Store(s_sub.l0_db_path)
    ctx_sub = GroupContext(s_sub, l0_sub, workspace=ws_sub)

    console = LocalWebConsole(ctx_main, extra_contexts={"100002": ctx_sub}, port=0)
    assert console.start()
    base = console.url
    try:
        st_main = _http_json(f"{base}/api/status")
        assert st_main["group_id"] == "100001"
        assert st_main["groups"] == ["100001", "100002"]
        assert st_main["active_group"] == "100001"

        st_sub = _http_json(f"{base}/api/status?group=100002")
        assert st_sub["group_id"] == "100002"
        assert st_sub["active_group"] == "100002"

        files_sub = _http_json(f"{base}/api/memory/files?group=100002")["items"]
        soul_entry = next(it for it in files_sub if it["path"] == "SOUL.md")
        assert soul_entry["inherited"] is True
        assert "共用人设" in soul_entry["subtitle"]

        soul_read = _http_json(f"{base}/api/memory/file?path=SOUL.md&group=100002")
        assert soul_read["inherited"] is True
        assert "主群灵魂内容" in soul_read["content"]

        # 修改副群 GROUP.md 不影响主群 GROUP.md，且快照归属副群
        save_res = _http_json(
            f"{base}/api/memory/file",
            method="PUT",
            body={"path": "GROUP.md", "content": "# 副群安静熟人小群", "group": "100002"},
        )
        assert save_res["ok"] is True
        assert "副群安静熟人小群" in (ws_sub.root / "GROUP.md").read_text(encoding="utf-8")
        assert "主群原背景" in (ws_main.root / "GROUP.md").read_text(encoding="utf-8")

        snaps_sub = _http_json(f"{base}/api/snapshots?group=100002")["items"]
        snaps_main = _http_json(f"{base}/api/snapshots?group=100001")["items"]
        assert len(snaps_sub) >= 1
        assert len(snaps_main) == 0

        # 副群手动新增习惯仅写入副群 HABITS.md
        _http_json(
            f"{base}/api/habits/manual",
            method="POST",
            body={"rule": "副群说话更温柔一点", "group": "100002"},
        )
        assert "副群说话更温柔一点" in ws_sub.load_habits()
        assert "副群说话更温柔一点" not in ws_main.load_habits()
    finally:
        console.stop()
        l0_main.close()
        l0_sub.close()


def test_settings_store_unified_group_ids_preserves_root_path(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("WHALE2_GROUP_ID=100001\n", encoding="utf-8")
    live = Settings(_env_file=env_file, workspace_dir=tmp_path / "workspace")

    # 即使在单框里把新群写在前面，也自动保留原根群路径不搬家
    save_settings_payload(env_file, live, {"group_ids": "100002，100001, 100003"})
    assert live.group_id == "100001"
    assert live.extra_group_id_list == ["100002", "100003"]
    assert live.all_group_ids == ["100001", "100002", "100003"]

    safe = read_safe_settings(env_file, tmp_path / "workspace", fallback=live)
    assert safe["values"]["group_ids"] == "100001, 100002, 100003"


def test_group_profile_api_hot_reload_and_per_group_mode_mute(tmp_path: Path) -> None:
    s_main = Settings(
        _env_file=None,
        group_id="100001",
        extra_group_ids="100002",
        shadow_mode=False,
        max_replies_per_hour=8,
        max_replies_per_day=70,
        workspace_dir=tmp_path / "workspace",
        l0_db_path=tmp_path / "data" / "v2_l0.db",
        shadow_log_path=tmp_path / "data" / "shadow_log.jsonl",
        snapshots_dir=tmp_path / "data" / "snapshots",
        web_console_enabled=True,
        web_console_host="127.0.0.1",
        web_console_port=0,
    )
    ws_main = MemoryWorkspace(s_main.workspace_dir)
    ws_main.ensure_initialized()
    l0_main = L0Store(s_main.l0_db_path)
    ctx_main = GroupContext(s_main, l0_main, workspace=ws_main)

    s_sub = s_main.for_group("100002")
    ws_sub = MemoryWorkspace(s_sub.workspace_dir, shared_soul_path=ws_main.root / "SOUL.md")
    ws_sub.ensure_initialized()
    l0_sub = L0Store(s_sub.l0_db_path)
    ctx_sub = GroupContext(s_sub, l0_sub, workspace=ws_sub)

    console = LocalWebConsole(ctx_main, extra_contexts={"100002": ctx_sub}, port=0)
    assert console.start()
    base = console.url
    try:
        # 仅给 100002 单独配置备注、影子模式、工具机器人与节律，不影响 100001
        res = _http_json(
            f"{base}/api/group/profile",
            method="PUT",
            body={
                "group": "100002",
                "overrides": {
                    "alias": "熟人小群",
                    "shadow_mode": True,
                    "max_replies_per_hour": 5,
                    "silent_bot_nicknames": "抽签姬,播报娘",
                    "silent_bot_user_ids": "500001,500002",
                },
            },
        )
        assert res["ok"] is True
        assert ctx_sub.group_alias == "熟人小群"
        assert ctx_sub.settings.shadow_mode is True
        assert ctx_sub.rate_fuse.max_per_hour == 5
        assert ctx_sub.peer_guard.is_peer_bot("抽签姬", "500001") is True
        # 100001 完全不受影响
        assert ctx_main.settings.shadow_mode is False
        assert ctx_main.rate_fuse.max_per_hour == 8
        assert ctx_main.peer_guard.is_peer_bot("抽签姬", "500001") is False

        # 单群一键闭麦仅影响目标群
        _http_json(f"{base}/api/group/mute", method="POST", body={"group": "100002", "muted": True})
        assert ctx_sub.muted is True
        assert ctx_main.muted is False

        # /api/groups 返回全部平等群速览元数据
        fleet = _http_json(f"{base}/api/groups")["items"]
        g2 = next(x for x in fleet if x["group_id"] == "100002")
        assert g2["alias"] == "熟人小群"
        assert g2["shadow_mode"] is True
        assert g2["muted"] is True
        assert g2["has_overrides"] is True

        # 重启后 Settings.for_group("100002") 自动持久化恢复覆盖配置
        reloaded = s_main.for_group("100002")
        assert reloaded.shadow_mode is True
        assert reloaded.max_replies_per_hour == 5
        assert "500001" in reloaded.silent_peer_bot_ids
    finally:
        console.stop()
        l0_main.close()
        l0_sub.close()


def test_desktop_supervisor_exposes_qq_offline_instead_of_fake_green_light(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from whale2.desktop.supervisor import DesktopSupervisor
    from whale2.runtime.health import HealthMonitor

    s = Settings(
        _env_file=None,
        group_id="100001",
        llm_base_url="http://127.0.0.1:3425/v1",
        onebot_ws_url="ws://127.0.0.1:3001",
        workspace_dir=tmp_path / "workspace",
    )
    sup = DesktopSupervisor(tmp_path, s, probe_fn=lambda _h, _p: True)
    hm = HealthMonitor()
    hm.record_qq_online_status(online=False, detail="QQ 已离线")
    fake_ctx = SimpleNamespace(health=hm, settings=s)
    sup._embedded = SimpleNamespace(
        is_alive=lambda: True,
        context=fake_ctx,
        contexts={"100001": fake_ctx},
        error=None,
    )  # type: ignore[assignment]

    state = sup.get_state()
    assert state["qq_online"] is False
    assert state["needs_llbot_login"] is True
    assert state["phase"] == "waiting_llbot_login"
    assert state["steps"][1]["state"] == "error"


def test_extract_json_recovers_garbled_header_and_proportional_day_budget() -> None:
    from datetime import datetime, timedelta, timezone

    from whale2.llm import extract_json_object
    from whale2.runtime.guards import RateFuse

    # 复现 2026-12-21 04:05 真实睡眠批次元凶：开头多花括号+乱码字+U+FFFD
    broken = '{\n忒{\n  "new_jargon": [\n    {"term":\ufffd "外挂测试", "meaning": "调侃"}\n  ]\n}'
    parsed = extract_json_object(broken)
    assert parsed["new_jargon"][0]["term"] == "外挂测试"

    # 日间 10.5 小时大配额按 65% 分配（70 -> 46），不会在 35 条就提前熄火，晚间仍保底 24+
    cst = timezone(timedelta(hours=8))
    day_ts = datetime(2026, 12, 21, 10, 0, tzinfo=cst).timestamp()
    evening_ts = datetime(2026, 12, 21, 19, 0, tzinfo=cst).timestamp()
    fuse = RateFuse(max_per_hour=60, max_per_day=70, min_gap_seconds=0.0)
    for i in range(45):
        fuse.record_sent(day_ts + i, is_proactive=True)
    assert fuse.check_reason(day_ts + 50) is None
    fuse.record_sent(day_ts + 50, is_proactive=True)
    assert fuse.check_reason(day_ts + 60) == "period_limit"
    assert fuse.check_reason(evening_ts) is None


def test_bots_strictly_isolated_per_group_and_managed_group_add_remove(tmp_path: Path) -> None:
    from whale2.desktop.supervisor import DesktopSupervisor
    from whale2.runtime.group_profile import read_group_profile_payload, save_group_profile

    env_file = tmp_path / ".env"
    env_file.write_text(
        "WHALE2_GROUP_ID=100001\nWHALE2_BOT_NICKNAMES=甲群机\nWHALE2_BOT_USER_IDS=700001\n",
        encoding="utf-8",
    )
    s = Settings(
        _env_file=env_file,
        workspace_dir=tmp_path / "workspace",
        l0_db_path=tmp_path / "data" / "v2_l0.db",
        shadow_log_path=tmp_path / "data" / "shadow_log.jsonl",
        snapshots_dir=tmp_path / "data" / "snapshots",
    )
    # 1. 新建群 100002 绝不继承 100001 的机器人名单（防跨群过度保护）
    s2 = s.for_group("100002")
    assert s2.peer_bot_names == set()
    assert s2.peer_bot_ids == set()
    assert s2.silent_peer_bot_names == set()
    assert s2.silent_peer_bot_ids == set()

    # 2. 结构化 bots 列表写入 100002 后仅影响 100002，100001 完全不受影响
    save_group_profile(
        s2.workspace_dir,
        {"bots": [{"name": "乙群签筒", "user_id": "800001", "kind": "silent"}]},
        merge=True,
    )
    s2_reloaded = s.for_group("100002")
    assert "乙群签筒" in s2_reloaded.silent_peer_bot_names
    assert "800001" in s2_reloaded.silent_peer_bot_ids
    assert "甲群机" not in s2_reloaded.peer_bot_names
    p2 = read_group_profile_payload(s, s2.workspace_dir, group_id="100002")
    assert p2["bots"] == [{"name": "乙群签筒", "user_id": "800001", "kind": "silent"}]

    # 3. 通过 DesktopSupervisor 一键增删托管群并自动保存群备注
    sup = DesktopSupervisor(tmp_path, s, probe_fn=lambda _h, _p: False)
    add_res = sup.add_managed_group("100003", alias="新小群")
    assert add_res["ok"] is True
    assert add_res["added"] is True
    assert "100003" in sup.settings.all_group_ids
    p3 = read_group_profile_payload(sup.settings, sup.settings.for_group("100003").workspace_dir, group_id="100003")
    assert p3["effective"]["alias"] == "新小群"
    assert p3["bots"] == []

    rem_res = sup.remove_managed_group("100003")
    assert rem_res["removed"] is True
    assert "100003" not in sup.settings.all_group_ids


def test_per_group_reply_model_override_and_inherit(tmp_path: Path) -> None:
    from whale2.runtime.group_profile import save_group_profile

    s = Settings(
        _env_file=None,
        group_id="100001",
        extra_group_ids="100002",
        fast_model="planner-fast",
        reply_model="default-reply",
        workspace_dir=tmp_path / "workspace",
        l0_db_path=tmp_path / "data" / "v2_l0.db",
        shadow_log_path=tmp_path / "data" / "shadow_log.jsonl",
        snapshots_dir=tmp_path / "data" / "snapshots",
    )
    save_group_profile(s.workspace_dir, {"reply_model": "group-a-reply"}, merge=True)
    save_group_profile(s.workspace_dir / "GROUPS" / "100002", {"reply_model": "group-b-reply"}, merge=True)

    assert s.for_group("100001").effective_reply_model == "group-a-reply"
    assert s.for_group("100002").effective_reply_model == "group-b-reply"

    # 清空单群 reply_model 后自动恢复继承全局 reply_model
    save_group_profile(s.workspace_dir / "GROUPS" / "100002", {"reply_model": ""}, merge=True)
    assert s.for_group("100002").effective_reply_model == "default-reply"
