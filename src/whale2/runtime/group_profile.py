"""单群独立配置覆写（group_profile.json）：按群隔离备注、影子模式、节律、冷场、能力开关与同群机器人名单。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from whale2.config import Settings
    from whale2.runtime.context import GroupContext

GROUP_PROFILE_FILENAME = "group_profile.json"

# (字段名, 类型, 是否映射到 Settings)
GROUP_PROFILE_SCHEMA: tuple[tuple[str, str, bool], ...] = (
    ("alias", "str", False),
    ("shadow_mode", "bool", True),
    ("min_gap_seconds", "float", True),
    ("max_replies_per_hour", "int", True),
    ("max_replies_per_day", "int", True),
    ("proactive_enabled", "bool", True),
    ("proactive_silence_minutes", "int", True),
    ("proactive_max_per_day", "int", True),
    ("web_lookup_enabled", "bool", True),
    ("vision_enabled", "bool", True),
    ("voice_enabled", "bool", True),
    ("bot_nicknames", "str", True),
    ("bot_user_ids", "str", True),
    ("silent_bot_nicknames", "str", True),
    ("silent_bot_user_ids", "str", True),
)
_SCHEMA_MAP: dict[str, tuple[str, bool]] = {
    name: (kind, in_settings) for name, kind, in_settings in GROUP_PROFILE_SCHEMA
}


def _coerce_value(name: str, raw: Any, kind: str) -> Any:
    if raw is None:
        return None
    if kind == "bool":
        if isinstance(raw, bool):
            return raw
        low = str(raw).strip().lower()
        if low in ("", "inherit", "default", "null", "none"):
            return None
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
        raise ValueError(f"群配置项 {name} 布尔值无效：{raw!r}")
    if kind == "int":
        if isinstance(raw, str) and not raw.strip():
            return None
        val_i = int(raw)
        if val_i < 0:
            raise ValueError(f"群配置项 {name} 不能为负数：{val_i}")
        return val_i
    if kind == "float":
        if isinstance(raw, str) and not raw.strip():
            return None
        val_f = float(raw)
        if val_f < 0:
            raise ValueError(f"群配置项 {name} 不能为负数：{val_f}")
        return val_f
    text = str(raw).strip()
    if "\n" in text or "\r" in text:
        raise ValueError(f"群配置项 {name} 不允许包含换行符")
    if name == "alias":
        return text[:32] if text else None
    return text


def group_profile_path(workspace_dir: Path) -> Path:
    return Path(workspace_dir) / GROUP_PROFILE_FILENAME


def load_group_profile(workspace_dir: Path) -> dict[str, Any]:
    """读取单群独立覆盖项；文件不存在或损坏时安全回落空字典（全部跟随全局）。"""
    path = group_profile_path(workspace_dir)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, Any] = {}
    for name, (kind, _in_settings) in _SCHEMA_MAP.items():
        if name not in raw or raw[name] is None:
            continue
        try:
            coerced = _coerce_value(name, raw[name], kind)
        except (ValueError, TypeError):
            continue
        if coerced is not None:
            cleaned[name] = coerced
    return cleaned


def save_group_profile(
    workspace_dir: Path,
    payload: dict[str, Any],
    *,
    merge: bool = True,
) -> dict[str, Any]:
    """校验并持久化单群独立配置；值为 None 时清除该项覆盖（恢复跟随全局默认）。"""
    if not isinstance(payload, dict):
        raise ValueError("群配置请求体必须为对象")
    current = load_group_profile(workspace_dir) if merge else {}
    for name, (kind, _in_settings) in _SCHEMA_MAP.items():
        if name not in payload:
            continue
        coerced = _coerce_value(name, payload[name], kind)
        if coerced is None:
            current.pop(name, None)
        else:
            current[name] = coerced

    path = group_profile_path(workspace_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    if current:
        path.write_text(
            json.dumps(current, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    elif path.exists():
        path.unlink()
    return current


def apply_group_profile_to_settings(
    base_settings: Settings,
    overrides: dict[str, Any],
) -> Settings:
    """将单群覆盖项叠加到群级 Settings，未覆写字段保持继承全局。"""
    updates: dict[str, Any] = {}
    for name, (_kind, in_settings) in _SCHEMA_MAP.items():
        if in_settings and name in overrides and overrides[name] is not None:
            updates[name] = overrides[name]
    if not updates:
        return base_settings
    return base_settings.model_copy(update=updates)


def read_group_profile_payload(
    base_settings: Settings,
    group_workspace_dir: Path,
) -> dict[str, Any]:
    """返回前端展示所需的单群覆盖项、全局默认值与最终生效值。"""
    overrides = load_group_profile(group_workspace_dir)
    effective_settings = apply_group_profile_to_settings(base_settings, overrides)
    defaults: dict[str, Any] = {}
    effective: dict[str, Any] = {}
    for name, (_kind, in_settings) in _SCHEMA_MAP.items():
        if in_settings:
            defaults[name] = getattr(base_settings, name)
            effective[name] = getattr(effective_settings, name)
        else:
            defaults[name] = ""
            effective[name] = str(overrides.get(name) or "")
    return {
        "overrides": overrides,
        "defaults": defaults,
        "effective": effective,
    }


def apply_group_profile_live(
    ctx: GroupContext,
    global_settings: Settings,
    overrides: dict[str, Any],
) -> None:
    """运行期热更新单群内存配置（备注、影子模式、节律、同群机器人过滤、语音开关），无需重启。"""
    # 基于当前群路径配置，先还原全局默认值，再叠加新覆写
    base_for_group = ctx.settings.model_copy(
        update={
            name: getattr(global_settings, name)
            for name, (_kind, in_settings) in _SCHEMA_MAP.items()
            if in_settings
        }
    )
    eff = apply_group_profile_to_settings(base_for_group, overrides)
    for name, (_kind, in_settings) in _SCHEMA_MAP.items():
        if in_settings:
            setattr(ctx.settings, name, getattr(eff, name))

    ctx.group_alias = str(overrides.get("alias") or "").strip()
    ctx.rate_fuse.reconfigure(
        max_per_hour=ctx.settings.max_replies_per_hour,
        max_per_day=ctx.settings.max_replies_per_day,
        min_gap_seconds=ctx.settings.min_gap_seconds,
    )
    ctx.peer_guard.peer_bot_names = {
        n.strip().upper()
        for n in (ctx.settings.peer_bot_names | ctx.settings.silent_peer_bot_names)
        if n.strip()
    }
    ctx.peer_guard.peer_bot_ids = {
        u.strip()
        for u in (ctx.settings.peer_bot_ids | ctx.settings.silent_peer_bot_ids)
        if u.strip()
    }
    if ctx.voice is not None:
        ctx.voice.enabled = bool(
            ctx.settings.voice_enabled
            and ctx.settings.breeze_api_key.strip()
            and ctx.settings.breeze_voice_id.strip()
        )
