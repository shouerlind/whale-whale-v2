from __future__ import annotations

import base64
import ctypes
import io
import os
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

from whale2.config import Settings

_STATIC_DIR = Path(__file__).resolve().parents[1] / "web" / "static"
_MAX_UPLOAD_BYTES = 8 * 1024 * 1024

# (field_name, env_key, kind)
_PUBLIC_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("llm_base_url", "WHALE2_LLM_BASE_URL", "str"),
    ("fast_model", "WHALE2_FAST_MODEL", "str"),
    ("reply_model", "WHALE2_REPLY_MODEL", "str"),
    ("sleep_model", "WHALE2_SLEEP_MODEL", "str"),
    ("vision_model", "WHALE2_VISION_MODEL", "str"),
    ("fast_disable_thinking", "WHALE2_FAST_DISABLE_THINKING", "bool"),
    ("single_hop", "WHALE2_SINGLE_HOP", "bool"),
    ("onebot_ws_url", "WHALE2_ONEBOT_WS_URL", "str"),
    ("shadow_mode", "WHALE2_SHADOW_MODE", "bool"),
    ("group_id", "WHALE2_GROUP_ID", "str"),
    ("extra_group_ids", "WHALE2_EXTRA_GROUP_IDS", "str"),
    ("self_id", "WHALE2_SELF_ID", "str"),
    ("self_name", "WHALE2_SELF_NAME", "str"),
    ("owner_ids", "WHALE2_OWNER_IDS", "str"),
    ("bot_nicknames", "WHALE2_BOT_NICKNAMES", "str"),
    ("bot_user_ids", "WHALE2_BOT_USER_IDS", "str"),
    ("silent_bot_nicknames", "WHALE2_SILENT_BOT_NICKNAMES", "str"),
    ("silent_bot_user_ids", "WHALE2_SILENT_BOT_USER_IDS", "str"),
    ("min_gap_seconds", "WHALE2_MIN_GAP_SECONDS", "float"),
    ("max_replies_per_hour", "WHALE2_MAX_REPLIES_PER_HOUR", "int"),
    ("max_replies_per_day", "WHALE2_MAX_REPLIES_PER_DAY", "int"),
    ("web_lookup_enabled", "WHALE2_WEB_LOOKUP_ENABLED", "bool"),
    ("vision_enabled", "WHALE2_VISION_ENABLED", "bool"),
    ("proactive_enabled", "WHALE2_PROACTIVE_ENABLED", "bool"),
    ("proactive_silence_minutes", "WHALE2_PROACTIVE_SILENCE_MINUTES", "int"),
    ("proactive_max_per_day", "WHALE2_PROACTIVE_MAX_PER_DAY", "int"),
    ("llbot_exe_path", "WHALE2_LLBOT_EXE_PATH", "str"),
    ("llbot_webui_url", "WHALE2_LLBOT_WEBUI_URL", "str"),
    ("magpie_exe_path", "WHALE2_MAGPIE_EXE_PATH", "str"),
    ("voice_enabled", "WHALE2_VOICE_ENABLED", "bool"),
    ("breeze_voice_id", "WHALE2_BREEZE_VOICE_ID", "str"),
    ("voice_probability", "WHALE2_VOICE_PROBABILITY", "float"),
    ("voice_max_per_day", "WHALE2_VOICE_MAX_PER_DAY", "int"),
    ("breeze_checkin_enabled", "WHALE2_BREEZE_CHECKIN_ENABLED", "bool"),
)

_SECRET_FIELDS: tuple[tuple[str, str], ...] = (
    ("llm_api_key", "WHALE2_LLM_API_KEY"),
    ("onebot_access_token", "WHALE2_ONEBOT_ACCESS_TOKEN"),
    ("breeze_api_key", "WHALE2_BREEZE_API_KEY"),
)

_ASSET_MAP = {
    "icon": ("app.ico", "whale.ico"),
    "avatar": ("avatar.png", "whale_avatar.png"),
    "mascot": ("mascot.png", None),
}


def resolve_asset_path(workspace_dir: Path | str, kind: str) -> Path | None:
    """优先返回本机 gitignored 的 workspace/assets/ 自定义图，不存在再回落开源默认图。"""
    if kind not in _ASSET_MAP:
        raise ValueError(f"不支持的外观资源类型：{kind!r}")
    custom_name, default_name = _ASSET_MAP[kind]
    custom_path = Path(workspace_dir) / "assets" / custom_name
    if custom_path.is_file():
        return custom_path
    if default_name is not None:
        default_path = _STATIC_DIR / default_name
        if default_path.is_file():
            return default_path
    return None


def get_assets_status(workspace_dir: Path | str) -> dict[str, bool]:
    assets_dir = Path(workspace_dir) / "assets"
    return {
        "has_custom_icon": (assets_dir / "app.ico").is_file(),
        "has_custom_avatar": (assets_dir / "avatar.png").is_file(),
        "has_custom_mascot": (assets_dir / "mascot.png").is_file(),
    }


def _update_env_file(env_path: Path, updates: dict[str, str]) -> None:
    """原位更新 .env 中指定键，保留注释、空行与其他未涉及配置，严防换行注入。"""
    for k, v in updates.items():
        if "\n" in v or "\r" in v:
            raise ValueError(f"配置项 {k} 不允许包含换行符")
    raw = env_path.read_bytes() if env_path.exists() else b""
    has_bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig", errors="replace") if raw else ""
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines() if text else []

    remaining = dict(updates)
    out: list[str] = []
    seen: set[str] = set()
    key_re = re.compile(r"^(\s*)([A-Z0-9_]+)(\s*=\s*)(.*)$")

    for line in lines:
        m = key_re.match(line)
        if m and m.group(2) in updates:
            key = m.group(2)
            if key not in seen:
                out.append(f"{m.group(1)}{key}={updates[key]}")
                seen.add(key)
                remaining.pop(key, None)
            continue
        out.append(line)

    for key, value in remaining.items():
        out.append(f"{key}={value}")

    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text(
        newline.join(out) + newline,
        encoding="utf-8-sig" if has_bom else "utf-8",
        newline="",
    )


def _format_env_value(val: Any, kind: str) -> tuple[Any, str]:
    if kind == "bool":
        parsed = val if isinstance(val, bool) else str(val).strip().lower() in ("1", "true", "yes", "on")
        return parsed, "true" if parsed else "false"
    if kind == "int":
        parsed_i = int(val)
        return parsed_i, str(parsed_i)
    if kind == "float":
        parsed_f = float(val)
        return parsed_f, str(parsed_f)
    parsed_s = str(val if val is not None else "").strip()
    if "\n" in parsed_s or "\r" in parsed_s:
        raise ValueError("配置内容不能包含换行符")
    return parsed_s, parsed_s


def read_safe_settings(env_path: Path, workspace_dir: Path, *, fallback: Settings | None = None) -> dict[str, Any]:
    """读取全部可编辑配置项与密钥已配置布尔态，绝不返回 API Key / Token 明文。"""
    cur = Settings(_env_file=env_path) if env_path.is_file() else fallback or Settings(_env_file=None)
    values: dict[str, Any] = {}
    for field_name, _env_key, _kind in _PUBLIC_FIELDS:
        values[field_name] = getattr(cur, field_name)
    values["group_ids"] = ", ".join(cur.all_group_ids)
    secrets_configured = {
        f"has_{field_name}": bool(str(getattr(cur, field_name) or "").strip())
        for field_name, _env_key in _SECRET_FIELDS
    }
    return {
        "values": values,
        "secrets": secrets_configured,
        "assets": get_assets_status(workspace_dir),
    }


def save_settings_payload(
    env_path: Path,
    live_settings: Settings,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """校验并写回 .env；密钥字段留空时保持原值不变，仅当输入新密钥或显式清空时才改写。"""
    if not isinstance(payload, dict):
        raise ValueError("配置请求体必须为对象")
    updates: dict[str, str] = {}
    changes: dict[str, Any] = {}

    effective_payload = dict(payload)
    if "group_ids" in effective_payload:
        raw_list = str(effective_payload.pop("group_ids") or "")
        if "\n" in raw_list or "\r" in raw_list:
            raise ValueError("托管群号列表不允许包含换行符")
        ordered: list[str] = []
        seen_ids: set[str] = set()
        for seg in re.split(r"[,，\s]+", raw_list):
            gid = seg.strip()
            if gid and gid not in seen_ids:
                seen_ids.add(gid)
                ordered.append(gid)
        existing_root = live_settings.group_id.strip()
        if existing_root and existing_root in ordered:
            # 保持已有根群存储路径稳定，避免用户调整顺序时旧记忆找不到
            effective_payload["group_id"] = existing_root
            effective_payload["extra_group_ids"] = ",".join(
                g for g in ordered if g != existing_root
            )
        else:
            effective_payload["group_id"] = ordered[0] if ordered else ""
            effective_payload["extra_group_ids"] = ",".join(ordered[1:]) if len(ordered) > 1 else ""

    for field_name, env_key, kind in _PUBLIC_FIELDS:
        if field_name not in effective_payload:
            continue
        parsed, env_str = _format_env_value(effective_payload[field_name], kind)
        updates[env_key] = env_str
        changes[field_name] = parsed

    for field_name, env_key in _SECRET_FIELDS:
        clear_flag = bool(payload.get(f"clear_{field_name}", False))
        raw_secret = payload.get(field_name)
        if clear_flag:
            updates[env_key] = ""
            changes[field_name] = ""
        elif isinstance(raw_secret, str) and raw_secret.strip():
            clean_secret = raw_secret.strip()
            if "\n" in clean_secret or "\r" in clean_secret:
                raise ValueError(f"{field_name} 不允许包含换行符")
            updates[env_key] = clean_secret
            changes[field_name] = clean_secret

    if updates:
        _update_env_file(env_path, updates)
        for name, value in changes.items():
            setattr(live_settings, name, value)

    return {
        "ok": True,
        "changed": list(changes),
    }


def _decode_base64_image(raw_data: str) -> bytes:
    text = (raw_data or "").strip()
    if not text:
        raise ValueError("上传图片内容不能为空")
    if text.startswith("data:") and "," in text:
        text = text.split(",", 1)[1]
    if len(text) > int(_MAX_UPLOAD_BYTES * 1.4):
        raise ValueError("图片体积超过 8 MB 上限，请压缩后再试")
    try:
        blob = base64.b64decode(text, validate=True)
    except Exception as exc:
        raise ValueError("图片 base64 数据格式无效") from exc
    if not blob or len(blob) > _MAX_UPLOAD_BYTES:
        raise ValueError("图片体积非法或超过 8 MB 上限")
    return blob


def _has_real_transparency(im: Any) -> bool:
    if im.mode != "RGBA":
        return False
    alpha = im.getchannel("A")
    lo, _hi = alpha.getextrema()
    return lo < 245


def _crop_center_square(im: Any) -> Any:
    w, h = im.size
    side = min(w, h)
    left = (w - side) // 2
    top = (h - side) // 2
    return im.crop((left, top, left + side, top + side))


def _apply_rounded_corners(im: Any, size: int, radius_ratio: float = 0.22) -> Any:
    from PIL import Image, ImageDraw

    ss = max(256, size * 4)
    base = im.convert("RGBA").resize((ss, ss), Image.Resampling.LANCZOS)
    mask = Image.new("L", (ss, ss), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, ss - 1, ss - 1), radius=int(round(ss * radius_ratio)), fill=255
    )
    out = Image.new("RGBA", (ss, ss), (0, 0, 0, 0))
    out.paste(base, (0, 0), mask)
    return out.resize((size, size), Image.Resampling.LANCZOS)


def _mirror_local_icon_and_notify(ico_path: Path) -> None:
    if sys.platform != "win32":
        return
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        try:
            dest_dir = Path(local_app) / "WhaleWhale"
            dest_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ico_path, dest_dir / "whale2.ico")
        except OSError:
            pass
    try:
        ctypes.windll.shell32.SHChangeNotify(0x08000000, 0x0000, None, None)
    except Exception:
        pass


def save_uploaded_asset(
    workspace_dir: Path,
    *,
    kind: str,
    data_base64: str,
    mirror_windows_icon: bool = True,
) -> dict[str, Any]:
    """保存用户上传的自定义软件图标 / 侧边栏头像 / 总览大立绘到 workspace/assets/。"""
    if kind not in _ASSET_MAP:
        raise ValueError(f"不支持的资源类型：{kind!r}（仅支持 icon / avatar / mascot）")
    blob = _decode_base64_image(data_base64)
    assets_dir = Path(workspace_dir) / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    custom_name = _ASSET_MAP[kind][0]
    target = assets_dir / custom_name

    if kind == "icon" and blob[:4] == b"\x00\x00\x01\x00":
        # 已是标准 .ico，直接保存
        target.write_bytes(blob)
        if mirror_windows_icon:
            _mirror_local_icon_and_notify(target)
        return {"ok": True, "kind": kind, "path": str(target), "bytes": len(blob)}

    from PIL import Image

    try:
        opened = Image.open(io.BytesIO(blob))
        opened.load()
    except Exception as exc:
        raise ValueError("无法识别图片格式，请上传 PNG / JPG / WEBP / ICO 图片") from exc

    if kind == "icon":
        rgba = opened.convert("RGBA")
        sq = _crop_center_square(rgba)
        keep_alpha = _has_real_transparency(sq)
        sizes = [256, 128, 64, 48, 32, 24, 16]
        imgs = [
            sq.resize((s, s), Image.Resampling.LANCZOS)
            if keep_alpha
            else _apply_rounded_corners(sq, s)
            for s in sizes
        ]
        buf = io.BytesIO()
        imgs[0].save(buf, format="ICO", bitmap_format="bmp", append_images=imgs[1:])
        ico_bytes = bytearray(buf.getvalue())
        _, _, cnt = struct.unpack_from("<HHH", ico_bytes, 0)
        for idx in range(cnt):
            struct.pack_into("<H", ico_bytes, 6 + idx * 16 + 4, 1)
        target.write_bytes(bytes(ico_bytes))
        if mirror_windows_icon:
            _mirror_local_icon_and_notify(target)
        return {"ok": True, "kind": kind, "path": str(target), "bytes": len(ico_bytes)}

    if kind == "avatar":
        rgba = opened.convert("RGBA")
        sq = _crop_center_square(rgba)
        avatar = _apply_rounded_corners(sq, 256)
        avatar.save(target, format="PNG", optimize=True)
        return {"ok": True, "kind": kind, "path": str(target), "bytes": target.stat().st_size}

    # mascot：保持完整构图等比缩放
    mascot_im = opened.convert("RGBA") if _has_real_transparency(opened.convert("RGBA")) else opened.convert("RGB")
    mascot_im.thumbnail((800, 1000), Image.Resampling.LANCZOS)
    mascot_im.save(target, format="PNG", optimize=True)
    return {"ok": True, "kind": kind, "path": str(target), "bytes": target.stat().st_size}


def reset_custom_asset(
    workspace_dir: Path,
    *,
    kind: str,
    mirror_windows_icon: bool = True,
) -> dict[str, Any]:
    if kind not in _ASSET_MAP:
        raise ValueError(f"不支持的资源类型：{kind!r}")
    target = Path(workspace_dir) / "assets" / _ASSET_MAP[kind][0]
    removed = False
    if target.is_file():
        target.unlink()
        removed = True
    if kind == "icon" and mirror_windows_icon:
        default_ico = resolve_asset_path(workspace_dir, "icon")
        if default_ico is not None:
            _mirror_local_icon_and_notify(default_ico)
    return {"ok": True, "kind": kind, "removed": removed}


def refresh_windows_shortcuts(repo_root: Path) -> dict[str, Any]:
    """调用 scripts/run.ps1 shortcut 创建或刷新桌面与开始菜单「鲸鲸 2.0」快捷方式。"""
    if sys.platform != "win32":
        return {"ok": False, "detail": "仅 Windows 支持桌面与开始菜单快捷方式"}
    run_ps1 = Path(repo_root) / "scripts" / "run.ps1"
    if not run_ps1.is_file():
        raise FileNotFoundError(f"未找到脚本：{run_ps1}")
    shell_exe = shutil.which("pwsh") or shutil.which("powershell") or "powershell.exe"
    proc = subprocess.run(
        [shell_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(run_ps1), "shortcut"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or f"exit={proc.returncode}").strip())
    return {"ok": True, "output": (proc.stdout or "").strip()}
