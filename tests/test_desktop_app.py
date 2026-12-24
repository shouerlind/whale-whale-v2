from __future__ import annotations

import io
import json
import threading
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from whale2.config import Settings
from whale2.desktop.app import build_app_window_command
from whale2.desktop.supervisor import DesktopSupervisor
from whale2.launcher_ui import read_shadow_mode
from whale2.memory.store import L0Store
from whale2.memory.workspace import MemoryWorkspace
from whale2.runtime.context import GroupContext
from whale2.web.server import LocalWebConsole


class _FakeProc:
    def __init__(self, pid: int = 43210, lines: list[str] | None = None) -> None:
        self.pid = pid
        self.stdout = io.StringIO("".join(f"{line}\n" for line in (lines or [])))
        self._alive = True
        self.terminated = False
        self.killed = False
        self._done = threading.Event()

    def poll(self) -> int | None:
        return None if self._alive else 0

    def terminate(self) -> None:
        self.terminated = True
        self._alive = False
        self._done.set()

    def kill(self) -> None:
        self.killed = True
        self._alive = False
        self._done.set()

    def wait(self, timeout: float | None = None) -> int:
        self._done.wait(timeout=timeout)
        return 0


def _wait_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


def _http_json(url: str, *, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=3.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def test_desktop_supervisor_auto_bootstrap_and_option_a_shutdown(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("WHALE2_SHADOW_MODE=true\n", encoding="utf-8")
    magpie_exe = tmp_path / "magpie.exe"
    llbot_exe = tmp_path / "LuckyLillia.exe"
    magpie_exe.write_bytes(b"fake")
    llbot_exe.write_bytes(b"fake")

    ports = {3425: False, 3001: False, 3081: False}
    events: list[str] = []
    spawned: list[_FakeProc] = []
    shutdown_called = threading.Event()

    def fake_launch_magpie(exe: Path) -> None:
        events.append(f"magpie:{exe.name}")
        ports[3425] = True

    def fake_launch_llbot(exe: Path) -> None:
        events.append(f"llbot:{exe.name}")
        ports[3001] = True
        ports[3081] = True

    def fake_spawn_whale(_root: Path, internal_port: int) -> _FakeProc:
        events.append(f"whale:{internal_port}")
        proc = _FakeProc(
            pid=9527,
            lines=[
                "[whale2] 启动完成 | 模式=影子模式",
                "[SHADOW][REPLY] (320ms) -> 哈哈确实",
            ],
        )
        spawned.append(proc)
        return proc

    settings = Settings(
        _env_file=None,
        workspace_dir=tmp_path / "workspace",
        magpie_exe_path=str(magpie_exe),
        llbot_exe_path=str(llbot_exe),
    )
    sup = DesktopSupervisor(
        tmp_path,
        settings,
        probe_fn=lambda _h, p: ports.get(p, False),
        launch_magpie_fn=fake_launch_magpie,
        launch_llbot_fn=fake_launch_llbot,
        spawn_whale_fn=fake_spawn_whale,
        on_shutdown=shutdown_called.set,
        magpie_wait_seconds=1.0,
        llbot_wait_seconds=1.0,
        poll_interval_seconds=0.02,
    )

    sup.start_bootstrap_async(launch_deps=True)
    assert _wait_until(lambda: sup.is_whale_running() and not sup.get_state()["bootstrapping"])
    assert events[:2] == ["magpie:magpie.exe", "llbot:LuckyLillia.exe"]
    assert events[2].startswith("whale:")

    # 增量日志采集与分类
    assert _wait_until(
        lambda: any("哈哈确实" in item["text"] for item in sup.get_logs()["items"])
    )
    logs_all = sup.get_logs(since=0)
    texts = [item["text"] for item in logs_all["items"]]
    assert any("启动完成" in t for t in texts)
    assert any("哈哈确实" in t for t in texts)
    logs_inc = sup.get_logs(since=logs_all["next_seq"])
    assert logs_inc["count"] == 0

    # 选项 A：彻底退出只停止鲸鲸进程，绝不关闭 magpie 和 LLBot
    sup.request_shutdown()
    assert spawned[0].terminated is True
    assert sup.is_whale_running() is False
    assert ports[3425] is True and ports[3001] is True
    assert shutdown_called.wait(timeout=2.0) is True


def test_desktop_supervisor_waits_for_llbot_qr_login_then_auto_starts_whale(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("WHALE2_SHADOW_MODE=true\n", encoding="utf-8")
    llbot_exe = tmp_path / "LuckyLillia.exe"
    llbot_exe.write_bytes(b"fake")

    ports = {3425: True, 3001: False, 3081: True}
    spawned: list[_FakeProc] = []

    def fake_spawn_whale(_root: Path, _port: int) -> _FakeProc:
        proc = _FakeProc(pid=8811)
        spawned.append(proc)
        return proc

    settings = Settings(
        _env_file=None,
        workspace_dir=tmp_path / "workspace",
        magpie_exe_path=str(tmp_path / "missing_magpie.exe"),
        llbot_exe_path=str(llbot_exe),
    )
    sup = DesktopSupervisor(
        tmp_path,
        settings,
        probe_fn=lambda _h, p: ports.get(p, False),
        launch_llbot_fn=lambda _p: None,
        spawn_whale_fn=fake_spawn_whale,
        magpie_wait_seconds=0.1,
        llbot_wait_seconds=0.06,
        poll_interval_seconds=0.02,
    )

    sup.start_bootstrap_async(launch_deps=True)
    # 超过初次等待后进入扫码守候态，暂不启动鲸鲸
    assert _wait_until(lambda: sup.get_state()["needs_llbot_login"] is True)
    assert sup.is_whale_running() is False

    # 模拟用户扫码完成，3001 上线后自动续接启动鲸鲸
    ports[3001] = True
    assert _wait_until(lambda: sup.is_whale_running() is True)
    assert len(spawned) == 1
    sup.stop_whale()


def test_web_console_desktop_control_apis_and_favicon(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("WHALE2_LLM_API_KEY=keep_me\nWHALE2_SHADOW_MODE=true\n", encoding="utf-8")
    ws = MemoryWorkspace(tmp_path / "workspace")
    l0 = L0Store(":memory:")

    opened_urls: list[str] = []
    opened_folders: list[Path] = []
    ports = {3425: True, 3001: True, 3081: True}
    procs: list[_FakeProc] = []

    settings = Settings(
        _env_file=None,
        workspace_dir=ws.root,
        shadow_log_path=tmp_path / "shadow.jsonl",
        snapshots_dir=tmp_path / "snapshots",
        web_console_enabled=True,
        web_console_host="127.0.0.1",
        web_console_port=0,
    )
    sup = DesktopSupervisor(
        tmp_path,
        settings,
        probe_fn=lambda _h, p: ports.get(p, False),
        spawn_whale_fn=lambda _r, _p: (procs.append(_FakeProc(pid=1000 + len(procs))) or procs[-1]),
        open_url_fn=opened_urls.append,
        open_folder_fn=opened_folders.append,
        poll_interval_seconds=0.02,
    )
    ctx = GroupContext(settings, l0, workspace=ws)
    console = LocalWebConsole(
        ctx,
        service_probe=lambda _h, p: ports.get(p, False),
        app_controller=sup,
    )
    assert console.start() is True
    try:
        base = console.url
        # 1. favicon.ico 与侧边栏头像 whale_avatar.png 可正常读取
        with urlopen(base + "/favicon.ico", timeout=3.0) as ico_resp:
            assert ico_resp.status == 200
            assert "icon" in (ico_resp.headers.get("Content-Type") or "")
            assert len(ico_resp.read()) > 100
        with urlopen(base + "/whale_avatar.png", timeout=3.0) as avatar_resp:
            assert avatar_resp.status == 200
            assert "image/png" in (avatar_resp.headers.get("Content-Type") or "")
            assert len(avatar_resp.read()) > 1000
        # 开源默认无自定义立绘时 /whale_mascot.png 返回 404，避免前台展示空框
        code_mascot, _ = _http_json(base + "/whale_mascot.png")
        assert code_mascot == 404

        # 2. 获取桌面状态 + 一键启动 + 停止
        code, st = _http_json(base + "/api/app/state")
        assert code == 200 and st["desktop_mode"] is True

        code, res = _http_json(base + "/api/app/start", method="POST", body={"launch_deps": True})
        assert code == 200 and res["ok"] is True
        assert _wait_until(sup.is_whale_running)

        # 3. 切换影子/正式模式，保留其他 .env 字段并自动重启
        code, mode_res = _http_json(
            base + "/api/app/mode",
            method="POST",
            body={"shadow_mode": False, "restart_if_running": True},
        )
        assert code == 200 and mode_res["shadow_mode"] is False and mode_res["restarted"] is True
        assert read_shadow_mode(env_file) is False
        assert "WHALE2_LLM_API_KEY=keep_me" in env_file.read_text(encoding="utf-8")
        assert _wait_until(sup.is_whale_running)

        # 4. 快捷打开目录与 LLBot 页面
        code, _ = _http_json(base + "/api/app/open-folder", method="POST", body={})
        assert code == 200 and opened_folders == [ws.root]
        code, _ = _http_json(base + "/api/app/open-llbot", method="POST", body={})
        assert code == 200 and opened_urls == [settings.llbot_webui_url]

        # 5. 停止鲸鲸
        code, stop_res = _http_json(base + "/api/app/stop", method="POST", body={})
        assert code == 200 and stop_res["ok"] is True
        assert sup.is_whale_running() is False
    finally:
        sup.stop_whale()
        console.stop()
        l0.close()


def test_build_app_window_command_uses_isolated_profile(tmp_path: Path) -> None:
    cmd = build_app_window_command(
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        "http://127.0.0.1:18345",
        tmp_path / "profile",
    )
    assert cmd[0].endswith("msedge.exe")
    assert "--app=http://127.0.0.1:18345" in cmd
    assert any(arg.startswith("--user-data-dir=") for arg in cmd)


def test_open_desktop_window_focuses_existing_and_debounces(tmp_path: Path, monkeypatch) -> None:
    import whale2.desktop.app as app_mod

    monkeypatch.setattr(app_mod, "_LAST_WINDOW_OPEN_AT", 0.0)
    launched: list[list[str]] = []
    monkeypatch.setattr(app_mod, "find_app_browser", lambda: Path("msedge.exe"))
    monkeypatch.setattr(
        app_mod.subprocess,
        "Popen",
        lambda cmd, **kwargs: launched.append(list(cmd)),
    )

    # 1. 已有窗口打开时：直接置顶激活，绝不新开第二个窗口
    assert (
        app_mod.open_desktop_window(
            "http://127.0.0.1:18345",
            tmp_path / "profile",
            focus_fn=lambda: True,
        )
        == "focused"
    )
    assert launched == []

    # 2. 无现有窗口时：首次拉起，紧邻连点触发防抖不重复多开
    monkeypatch.setattr(app_mod, "_LAST_WINDOW_OPEN_AT", 0.0)
    first = app_mod.open_desktop_window(
        "http://127.0.0.1:18345",
        tmp_path / "profile",
        focus_fn=lambda: False,
        debounce_seconds=5.0,
    )
    second = app_mod.open_desktop_window(
        "http://127.0.0.1:18345",
        tmp_path / "profile",
        focus_fn=lambda: False,
        debounce_seconds=5.0,
    )
    assert first == "app_window"
    assert second == "debounced"
    assert len(launched) == 1


def test_supervisor_detects_code_update_and_reload_endpoint(tmp_path: Path) -> None:
    import os
    import threading
    from whale2.desktop.app import build_relaunch_command_and_env

    src_pkg = tmp_path / "src" / "whale2"
    src_pkg.mkdir(parents=True)
    mod_file = src_pkg / "sample.py"
    mod_file.write_text("x = 1\n", encoding="utf-8")

    ws = MemoryWorkspace(tmp_path / "workspace")
    ws.ensure_initialized()
    l0 = L0Store(tmp_path / "v2_l0.db")
    reloaded = threading.Event()
    settings = Settings(
        _env_file=None,
        llm_base_url="http://127.0.0.1:3425/v1",
        onebot_ws_url="ws://127.0.0.1:3001",
        target_group_id="100000001",
        workspace_dir=ws.root,
        l0_db_path=tmp_path / "v2_l0.db",
        shadow_log_path=tmp_path / "shadow.jsonl",
        snapshots_dir=tmp_path / "snapshots",
        web_console_enabled=True,
        web_console_host="127.0.0.1",
        web_console_port=0,
    )
    sup = DesktopSupervisor(
        tmp_path,
        settings,
        probe_fn=lambda _h, _p: True,
        on_reload_process=reloaded.set,
        poll_interval_seconds=0.02,
    )
    ctx = GroupContext(settings, l0, workspace=ws)
    console = LocalWebConsole(ctx, service_probe=lambda _h, _p: True, app_controller=sup)
    assert console.start() is True
    try:
        base = console.url
        code, st1 = _http_json(base + "/api/app/state")
        assert code == 200
        assert st1["code_updated"] is False
        assert st1["process_reload_supported"] is True

        # 模拟磁盘上 .py 文件更新（mtime 推进 10 秒）
        future_mt = mod_file.stat().st_mtime + 10.0
        os.utime(mod_file, (future_mt, future_mt))
        assert sup.has_code_update(force=True) is True

        code, st2 = _http_json(base + "/api/app/state")
        assert code == 200 and st2["code_updated"] is True

        code, res = _http_json(base + "/api/app/reload", method="POST", body={})
        assert code == 200 and res["ok"] is True and res["reloading"] is True
        assert reloaded.wait(timeout=2.0) is True
    finally:
        console.stop()
        l0.close()

    cmd, env = build_relaunch_command_and_env(
        tmp_path, executable=r"C:\Python312\pythonw.exe", packaged=False, base_env={}
    )
    assert cmd == [r"C:\Python312\pythonw.exe", "-m", "whale2.desktop.app", "--no-window"]
    assert str(tmp_path / "src") in env["PYTHONPATH"]
    assert str(tmp_path / ".venv" / "Lib" / "site-packages") in env["PYTHONPATH"]
