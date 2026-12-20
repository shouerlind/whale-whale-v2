from __future__ import annotations

import hashlib
import io
import json
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from whale2.config import Settings
from whale2.desktop.llbot_bridge import (
    LLBotLoginBridge,
    read_webui_token_hash,
    resolve_headless_llbot,
)
from whale2.desktop.supervisor import DesktopSupervisor
from whale2.memory.store import L0Store
from whale2.memory.workspace import MemoryWorkspace
from whale2.runtime.context import GroupContext
from whale2.web.server import LocalWebConsole


class _FakeHeadlessProc:
    def __init__(self, pid: int = 54321, lines: list[str] | None = None) -> None:
        self.pid = pid
        self.stdout = io.StringIO("".join(f"{line}\n" for line in (lines or [])))
        self._alive = True
        self.terminated = False
        self._done = threading.Event()

    def poll(self) -> int | None:
        return None if self._alive else 0

    def terminate(self) -> None:
        self.terminated = True
        self._alive = False
        self._done.set()

    def kill(self) -> None:
        self.terminated = True
        self._alive = False
        self._done.set()

    def wait(self, timeout: float | None = None) -> int:
        self._done.wait(timeout=timeout)
        return 0


class _FakeLLBotWebUI:
    """100% 离线假 LLBot V9 WebUI 网关，严格校验 SHA-256 x-webui-token。"""

    def __init__(self, token: str) -> None:
        self.expected_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        self.online = False
        self.uin = ""
        self.nick = ""
        self.mode = "direct"
        self.protocol = "linux"
        self.qr_calls = 0
        self.auth_token_issue = ""
        self.quick_accounts = [{"uin": "10001", "nickName": "测试鲸鲸"}]
        self.unauthorized_hits = 0

        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send(self, code: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _check_auth(self) -> bool:
                presented = (self.headers.get("x-webui-token") or "").strip()
                if presented != outer.expected_hash:
                    outer.unauthorized_hits += 1
                    self._send(HTTPStatus.FORBIDDEN, {"success": False, "message": "密码错误"})
                    return False
                return True

            def do_GET(self) -> None:  # noqa: N802
                if not self._check_auth():
                    return
                if self.path == "/api/login-info":
                    self._send(
                        200,
                        {
                            "success": True,
                            "data": {
                                "online": outer.online,
                                "uin": outer.uin,
                                "nick": outer.nick,
                                "mode": outer.mode,
                                "protocol": outer.protocol,
                                "loginMethod": "qr",
                            },
                        },
                    )
                    return
                if self.path == "/api/auth-token/status":
                    self._send(
                        200,
                        {
                            "success": True,
                            "data": {
                                "applicable": True,
                                "hasToken": not bool(outer.auth_token_issue),
                                "loginError": outer.auth_token_issue,
                            },
                        },
                    )
                    return
                if self.path == "/api/quick-login-list":
                    self._send(
                        200,
                        {
                            "success": True,
                            "data": {"ready": True, "LocalLoginInfoList": outer.quick_accounts},
                        },
                    )
                    return
                if self.path == "/api/login-qrcode":
                    outer.qr_calls += 1
                    self._send(
                        200,
                        {
                            "success": True,
                            "data": {
                                "qrcodeUrl": f"https://ssl.ptlogin2.qq.com/qr/{outer.qr_calls}",
                                "pngBase64QrcodeData": f"data:image/png;base64,FAKEQR{outer.qr_calls}",
                                "expireTime": 115,
                            },
                        },
                    )
                    return
                self._send(404, {"success": False, "message": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                if not self._check_auth():
                    return
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
                body = json.loads(raw) if raw.strip() else {}
                if self.path == "/api/quick-login":
                    uin = str(body.get("uin") or "").strip()
                    outer.online = True
                    outer.uin = uin
                    outer.nick = "测试鲸鲸"
                    self._send(200, {"success": True, "data": {"result": "0"}})
                    return
                if self.path == "/api/logout":
                    outer.online = False
                    outer.uin = ""
                    outer.nick = ""
                    self._send(200, {"success": True})
                    return
                self._send(404, {"success": False, "message": "not found"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._server.server_address[1])
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _make_fake_llbot_tree(root: Path, *, token: str = "demo-pass") -> tuple[Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    exe = root / "LuckyLillia.exe"
    exe.write_bytes(b"fake-exe")
    node_exe = root / "bin" / "node.exe"
    node_exe.parent.mkdir(parents=True, exist_ok=True)
    node_exe.write_bytes(b"fake-node")
    llbot_dir = root / "bin" / "llbot"
    (llbot_dir / "data").mkdir(parents=True, exist_ok=True)
    entry = llbot_dir / "llbot.js"
    entry.write_text("// fake llbot\n", encoding="utf-8")
    (root / "app_settings.json").write_text(
        json.dumps({"node_path": str(node_exe)}, ensure_ascii=False),
        encoding="utf-8",
    )
    if token is not None:
        (llbot_dir / "data" / "webui_token.txt").write_text(token, encoding="utf-8")
    return exe, entry


def _http_json(url: str, *, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=3.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def _wait_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


def test_resolve_headless_llbot_detects_exe_and_direct_js(tmp_path: Path) -> None:
    exe, entry = _make_fake_llbot_tree(tmp_path / "llbot", token="secret")

    spec_from_exe = resolve_headless_llbot(exe, webui_port=3089, parent_pid=7788)
    assert spec_from_exe is not None
    assert spec_from_exe.entry_script == entry
    assert spec_from_exe.cwd == entry.parent
    assert spec_from_exe.command[1:] == [str(entry), "--webui-port=3089", "--parent-pid=7788"]

    spec_from_js = resolve_headless_llbot(entry, webui_port=3090, parent_pid=9900)
    assert spec_from_js is not None
    assert spec_from_js.command[1:] == [str(entry), "--webui-port=3090", "--parent-pid=9900"]

    # 旧版/非 V9 可执行文件应安全返回 None 供回落
    legacy_exe = tmp_path / "legacy" / "OldBot.exe"
    legacy_exe.parent.mkdir(parents=True, exist_ok=True)
    legacy_exe.write_bytes(b"old")
    assert resolve_headless_llbot(legacy_exe) is None


def test_login_bridge_loopback_guard_and_unset_token_never_locks_out(tmp_path: Path) -> None:
    exe, _ = _make_fake_llbot_tree(tmp_path / "llbot", token="")
    assert read_webui_token_hash(exe) is None

    # 1. 非本机回环地址必须拒绝
    remote = LLBotLoginBridge("http://192.168.1.99:3081", str(exe))
    res_remote = remote.get_login_panel()
    assert res_remote["available"] is False and res_remote["reason"] == "invalid_url"

    # 2. webui_token.txt 为空时不发错误请求，避免触发 LLBot 4 次锁 1 小时机制
    fake = _FakeLLBotWebUI("real-token")
    fake.start()
    try:
        bridge = LLBotLoginBridge(fake.url, str(exe))
        res_unset = bridge.get_login_panel()
        assert res_unset["available"] is False and res_unset["reason"] == "token_unset"
        assert fake.unauthorized_hits == 0
    finally:
        fake.stop()


def test_web_console_in_app_qq_login_qr_quick_login_and_logout(tmp_path: Path) -> None:
    exe, _ = _make_fake_llbot_tree(tmp_path / "llbot", token="whale-webui-pass")
    fake = _FakeLLBotWebUI("whale-webui-pass")
    fake.start()
    ws = MemoryWorkspace(tmp_path / "workspace")
    l0 = L0Store(":memory:")
    ports = {3425: True, 3001: False, fake.port: True}

    settings = Settings(
        _env_file=None,
        workspace_dir=ws.root,
        shadow_log_path=tmp_path / "shadow.jsonl",
        snapshots_dir=tmp_path / "snapshots",
        llbot_exe_path=str(exe),
        llbot_webui_url=fake.url,
        web_console_enabled=True,
        web_console_host="127.0.0.1",
        web_console_port=0,
    )
    sup = DesktopSupervisor(
        tmp_path,
        settings,
        probe_fn=lambda _h, p: ports.get(p, False),
        poll_interval_seconds=0.02,
    )
    console = LocalWebConsole(
        GroupContext(settings, l0, workspace=ws),
        service_probe=lambda _h, p: ports.get(p, False),
        app_controller=sup,
    )
    assert console.start() is True
    try:
        base = console.url
        # 1. 离线态：返回二维码与一键快捷登录账号列表
        code, panel = _http_json(base + "/api/app/qq-login")
        assert code == 200
        assert panel["available"] is True
        assert panel["online"] is False
        assert panel["mode"] == "direct" and panel["protocol"] == "linux"
        assert panel["qr_image"] == "data:image/png;base64,FAKEQR1"
        assert panel["quick_accounts"] == [{"uin": "10001", "nick": "测试鲸鲸"}]

        # 2. 手动刷新二维码
        code, qr_res = _http_json(base + "/api/app/qq-login/refresh-qr", method="POST", body={})
        assert code == 200 and qr_res["ok"] is True
        assert qr_res["qr_image"] == "data:image/png;base64,FAKEQR2"

        # 3. 发起一键快捷登录 -> 切换为在线态
        code, ql_res = _http_json(
            base + "/api/app/qq-login/quick",
            method="POST",
            body={"uin": "10001"},
        )
        assert code == 200 and ql_res["ok"] is True

        ports[3001] = True
        code, online_panel = _http_json(base + "/api/app/qq-login")
        assert code == 200 and online_panel["online"] is True
        assert online_panel["uin"] == "10001" and online_panel["nick"] == "测试鲸鲸"
        assert online_panel["onebot_ready"] is True

        # 4. 退出当前账号 -> 回到待扫码态
        code, lo_res = _http_json(base + "/api/app/qq-login/logout", method="POST", body={})
        assert code == 200 and lo_res["ok"] is True
        assert fake.online is False
    finally:
        console.stop()
        l0.close()
        fake.stop()


def test_supervisor_manages_headless_llbot_lifecycle_and_filters_qr_art(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("WHALE2_SHADOW_MODE=true\n", encoding="utf-8")
    exe, _ = _make_fake_llbot_tree(tmp_path / "llbot", token="whale-token")
    fake = _FakeLLBotWebUI("whale-token")
    fake.start()

    ports = {3425: True, 3001: False, fake.port: False}
    llbot_procs: list[_FakeHeadlessProc] = []
    whale_procs: list[_FakeHeadlessProc] = []

    def fake_launch_llbot(_exe: Path) -> _FakeHeadlessProc:
        proc = _FakeHeadlessProc(
            pid=61001,
            lines=[
                "\x1b[32m[llbot] WebUI started\x1b[0m",
                "████████████████████████",
                "▀▄▀▄▀▄▀▄▀▄▀▄▀▄▀▄▀▄▀▄▀▄▀▄",
                "[llbot] waiting for QR scan",
            ],
        )
        llbot_procs.append(proc)
        ports[fake.port] = True
        return proc

    def fake_spawn_whale(_root: Path, _port: int) -> _FakeHeadlessProc:
        proc = _FakeHeadlessProc(pid=62001)
        whale_procs.append(proc)
        return proc

    settings = Settings(
        _env_file=None,
        workspace_dir=tmp_path / "workspace",
        llbot_exe_path=str(exe),
        llbot_webui_url=fake.url,
    )
    sup = DesktopSupervisor(
        tmp_path,
        settings,
        probe_fn=lambda _h, p: ports.get(p, False),
        launch_llbot_fn=fake_launch_llbot,
        spawn_whale_fn=fake_spawn_whale,
        magpie_wait_seconds=0.1,
        llbot_wait_seconds=0.5,
        poll_interval_seconds=0.02,
    )
    try:
        sup.start_bootstrap_async(launch_deps=True)
        # 1. 启动无头内核并进入鲸鲸内置扫码等待态
        assert _wait_until(lambda: sup.get_state()["needs_llbot_login"] is True)
        assert sup.is_managed_llbot_running() is True
        assert sup.get_state()["llbot_headless_managed"] is True

        # 2. 日志已剥离 ANSI 颜色码并过滤字符画二维码噪音
        assert _wait_until(
            lambda: any("waiting for QR scan" in row["text"] for row in sup.get_logs()["items"])
        )
        log_texts = [row["text"] for row in sup.get_logs()["items"]]
        assert any("[llbot] WebUI started" in t for t in log_texts)
        assert not any("\x1b[" in t for t in log_texts)
        assert not any("████" in t for t in log_texts)

        # 3. 模拟扫码上线，自动拉起鲸鲸大脑
        fake.online = True
        ports[3001] = True
        assert _wait_until(lambda: sup.is_whale_running() is True)
        assert len(whale_procs) == 1

        # 4. 单独停止鲸鲸大脑时，无头 QQ 内核保持在线不断线
        sup.stop_whale()
        assert sup.is_whale_running() is False
        assert sup.is_managed_llbot_running() is True
        assert llbot_procs[0].terminated is False

        # 5. 彻底退出鲸鲸应用时，自动回收托管的无头 QQ 内核
        sup.request_shutdown()
        assert llbot_procs[0].terminated is True
        assert sup.is_managed_llbot_running() is False
    finally:
        sup.stop_whale()
        sup.stop_managed_llbot()
        fake.stop()
