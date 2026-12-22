from __future__ import annotations

import base64
import io
import json
import struct
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from PIL import Image

from whale2.config import Settings
from whale2.desktop.settings_store import (
    get_assets_status,
    read_safe_settings,
    reset_custom_asset,
    resolve_asset_path,
    save_settings_payload,
    save_uploaded_asset,
)
from whale2.desktop.supervisor import DesktopSupervisor
from whale2.memory.store import L0Store
from whale2.memory.workspace import MemoryWorkspace
from whale2.runtime.context import GroupContext
from whale2.web.server import LocalWebConsole


def _png_data_url(color: tuple[int, int, int, int] = (56, 189, 248, 255), size: int = 64) -> str:
    im = Image.new("RGBA", (size, size), color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _http_json(url: str, *, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=3.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def test_settings_store_never_leaks_secrets_and_preserves_blank_keys(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# custom comment\n"
        "WHALE2_LLM_API_KEY=sk-top-secret-value\n"
        "WHALE2_GROUP_ID=100000001\n",
        encoding="utf-8",
    )
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir()

    safe = read_safe_settings(env_file, ws_dir)
    raw_dump = json.dumps(safe, ensure_ascii=False)
    assert "sk-top-secret-value" not in raw_dump
    assert safe["secrets"]["has_llm_api_key"] is True
    assert safe["secrets"]["has_breeze_api_key"] is False
    assert safe["values"]["group_id"] == "100000001"

    live = Settings(_env_file=env_file)
    # 留空 llm_api_key 时必须保留原密钥，同时正确更新其他配置与保留注释
    res = save_settings_payload(
        env_file,
        live,
        {
            "group_id": "200000002",
            "self_name": "小蓝鲸",
            "llm_api_key": "",
            "shadow_mode": False,
        },
    )
    assert res["ok"] is True
    assert live.group_id == "200000002"
    assert live.self_name == "小蓝鲸"
    assert live.llm_api_key == "sk-top-secret-value"
    env_text = env_file.read_text(encoding="utf-8")
    assert "# custom comment" in env_text
    assert "WHALE2_LLM_API_KEY=sk-top-secret-value" in env_text
    assert "WHALE2_GROUP_ID=200000002" in env_text
    assert "WHALE2_SHADOW_MODE=false" in env_text


def test_asset_upload_converts_png_to_windows_bmp_ico_and_resets_cleanly(tmp_path: Path) -> None:
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir()

    # 默认：icon 和 avatar 回落开源默认图，mascot 为 None（不留空框）
    assert resolve_asset_path(ws_dir, "icon") is not None
    assert resolve_asset_path(ws_dir, "avatar") is not None
    assert resolve_asset_path(ws_dir, "mascot") is None
    assert get_assets_status(ws_dir) == {
        "has_custom_icon": False,
        "has_custom_avatar": False,
        "has_custom_mascot": False,
    }

    # 上传 PNG 图标 -> 自动生成标准 Windows 32-bit BMP 多尺寸 ICO 且 planes=1
    ico_res = save_uploaded_asset(
        ws_dir, kind="icon", data_base64=_png_data_url(), mirror_windows_icon=False
    )
    assert ico_res["ok"] is True
    custom_ico = resolve_asset_path(ws_dir, "icon")
    assert custom_ico == ws_dir / "assets" / "app.ico"
    raw_ico = custom_ico.read_bytes()
    r, t, cnt = struct.unpack_from("<HHH", raw_ico, 0)
    assert (r, t) == (0, 1) and cnt == 7
    for idx in range(cnt):
        planes = struct.unpack_from("<H", raw_ico, 6 + idx * 16 + 4)[0]
        assert planes == 1

    # 上传头像与大立绘
    save_uploaded_asset(ws_dir, kind="avatar", data_base64=_png_data_url(), mirror_windows_icon=False)
    save_uploaded_asset(ws_dir, kind="mascot", data_base64=_png_data_url(), mirror_windows_icon=False)
    assert get_assets_status(ws_dir) == {
        "has_custom_icon": True,
        "has_custom_avatar": True,
        "has_custom_mascot": True,
    }
    assert resolve_asset_path(ws_dir, "mascot") == ws_dir / "assets" / "mascot.png"

    # 恢复默认
    reset_custom_asset(ws_dir, kind="mascot", mirror_windows_icon=False)
    assert resolve_asset_path(ws_dir, "mascot") is None


def test_workspace_ensure_initialized_copies_templates_without_overwriting(tmp_path: Path) -> None:
    ws = MemoryWorkspace(tmp_path / "ws")
    created = ws.ensure_initialized()
    assert set(created) == {"SOUL.md", "GROUP.md", "JARGON.md", "STYLE_EXAMPLES.md"}
    assert "SOUL" in ws.soul

    # 改写 SOUL.md 后再次初始化绝不覆盖用户自定义人设
    (ws.root / "SOUL.md").write_text("# 我的自定义人设\n", encoding="utf-8")
    created_again = ws.ensure_initialized()
    assert created_again == []
    assert "我的自定义人设" in ws.soul


def test_web_console_settings_and_asset_endpoints(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("WHALE2_LLM_API_KEY=secret-abc\n", encoding="utf-8")
    ws = MemoryWorkspace(tmp_path / "workspace")
    l0 = L0Store(":memory:")
    settings = Settings(
        _env_file=env_file,
        workspace_dir=ws.root,
        shadow_log_path=tmp_path / "shadow.jsonl",
        snapshots_dir=tmp_path / "snapshots",
        web_console_enabled=True,
        web_console_host="127.0.0.1",
        web_console_port=0,
    )
    sup = DesktopSupervisor(tmp_path, settings, probe_fn=lambda _h, _p: False)
    ctx = GroupContext(settings, l0, workspace=ws)
    console = LocalWebConsole(ctx, service_probe=lambda _h, _p: False, app_controller=sup)
    assert console.start() is True
    try:
        base = console.url
        code, cfg = _http_json(base + "/api/app/settings")
        assert code == 200
        assert "secret-abc" not in json.dumps(cfg)
        assert cfg["secrets"]["has_llm_api_key"] is True

        code, saved = _http_json(
            base + "/api/app/settings",
            method="PUT",
            body={
                "group_id": "100000001",
                "self_id": "10001",
                "bot_nicknames": "BotA",
                "fast_model": "planner-fast",
                "reply_model": "reply-persona",
            },
        )
        assert code == 200 and saved["ok"] is True
        assert settings.group_id == "100000001"
        assert settings.effective_reply_model == "reply-persona"
        assert Settings(_env_file=None, fast_model="planner-fast", reply_model="").effective_reply_model == "planner-fast"

        # 未上传立绘时 /whale_mascot.png 返回 404，上传后立刻返回 200 PNG
        code_404, _ = _http_json(base + "/whale_mascot.png")
        assert code_404 == 404

        code_up, up_res = _http_json(
            base + "/api/app/assets",
            method="POST",
            body={"kind": "mascot", "data": _png_data_url()},
        )
        assert code_up == 200 and up_res["assets"]["has_custom_mascot"] is True
        with urlopen(base + "/whale_mascot.png", timeout=3.0) as resp:
            assert resp.status == 200
            assert "image/png" in (resp.headers.get("Content-Type") or "")
    finally:
        console.stop()
        l0.close()
