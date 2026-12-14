from __future__ import annotations

import importlib
import socket
from pathlib import Path

from whale2.launcher_ui import (
    _classify_log_tag,
    append_daily_log,
    port_is_open,
    read_shadow_mode,
    resolve_base_python,
    write_shadow_mode,
)


def test_shadow_mode_roundtrip_preserves_other_lines_and_comments(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text(
        "# 鲸鲸配置\n"
        "WHALE2_LLM_API_KEY=magpie-secret-key\n"
        "WHALE2_SHADOW_MODE=true  # 默认只看不发\n"
        "# 下面这行也不能丢\n"
        "WHALE2_GROUP_ID=100000001\n",
        encoding="utf-8",
    )

    assert read_shadow_mode(env) is True
    write_shadow_mode(env, False)
    text = env.read_text(encoding="utf-8")
    assert "WHALE2_SHADOW_MODE=false  # 默认只看不发" in text
    assert "WHALE2_LLM_API_KEY=magpie-secret-key" in text
    assert "# 鲸鲸配置" in text
    assert "# 下面这行也不能丢" in text
    assert "WHALE2_GROUP_ID=100000001" in text
    assert read_shadow_mode(env) is False

    write_shadow_mode(env, True)
    assert read_shadow_mode(env) is True


def test_shadow_mode_missing_file_defaults_to_safe_true_and_gets_created(tmp_path: Path) -> None:
    env = tmp_path / "new.env"
    assert read_shadow_mode(env) is True
    write_shadow_mode(env, False)
    assert env.exists()
    assert read_shadow_mode(env) is False


def test_port_probe_true_for_listening_port_and_false_for_closed_port() -> None:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    listening_port = server.getsockname()[1]
    try:
        assert port_is_open("127.0.0.1", listening_port, timeout=0.5) is True
    finally:
        server.close()

    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    closed_port = probe.getsockname()[1]
    probe.close()
    assert port_is_open("127.0.0.1", closed_port, timeout=0.2) is False


def test_resolve_base_python_reads_pyvenv_home_not_venv_shim(tmp_path: Path) -> None:
    base_home = tmp_path / "base-python"
    base_home.mkdir()
    (base_home / "python.exe").write_bytes(b"")
    (base_home / "pythonw.exe").write_bytes(b"")

    repo = tmp_path / "repo"
    venv = repo / ".venv"
    venv.mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text(
        f"home = {base_home}\nimplementation = CPython\nversion_info = 3.12.10\n",
        encoding="utf-8",
    )

    assert resolve_base_python(repo) == base_home / "python.exe"
    assert resolve_base_python(repo, windowed=True) == base_home / "pythonw.exe"


def test_launcher_ui_module_imports_without_missing_dependency() -> None:
    module = importlib.import_module("whale2.launcher_ui")
    assert callable(module.main)
    assert callable(module.LauncherApp)


def test_launcher_daily_log_and_tag_classification(tmp_path: Path) -> None:
    append_daily_log(tmp_path, "[LIVE][REPLY] -> 你好呀")
    log_files = list((tmp_path / "logs").glob("whale2-*.log"))
    assert len(log_files) == 1
    assert "[LIVE][REPLY] -> 你好呀" in log_files[0].read_text(encoding="utf-8")

    assert _classify_log_tag("[LIVE][REPLY] -> hi") == "live"
    assert _classify_log_tag("[SHADOW][WAIT] 观望") == "shadow"
    assert _classify_log_tag("[launcher] 已启动") == "launcher"
    assert _classify_log_tag("[ERROR] 失败了") == "error"
