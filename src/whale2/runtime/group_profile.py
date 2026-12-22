"""单群独立配置覆写（group_profile.json）：按群隔离备注、影子模式、节律、冷场、能力开关与结构化本群机器人列表。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from whale2.config import Settings
    from whale2.runtime.context import GroupContext

GROUP_PROFILE_FILENAME = "group_profile.json"

# (字段名, 类型, 是否映射到 Settings)
GROUP_PROFILE_SCHEMA: tuple[tuple[str, str, bool], ...] = (
    ("alias", "str", False),
    ("reply_model", "str", True),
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
    # 旧版逗号字段保留向后兼容；新版统一使用结构化 bots 列表（仅对本群生效，绝不跨群共享）
    ("bot_nicknames", "str", True),
    ("bot_user_ids", "str", True),
    ("silent_bot_nicknames", "str", True),
    ("silent_bot_user_ids", "str", True),
)
_SCHEMA_MAP: dict[str, tuple[str, bool]] = {
    name: (kind, in_settings) for name, kind, in_settings in GROUP_PROFILE_SCHEMA
}
_BOT_STRING_KEYS = (
    "bot_nicknames",
    "bot_user_ids",
    "silent_bot_nicknames",
    "silent_bot_user_ids",
)


def _split_csv(raw: str) -> list[str]:
    return [seg.strip() for seg in re.split(r"[,，\n]+", raw or "") if seg.strip()]


def normalize_bots_list(raw: Any) -> list[dict[str, str]]:
    """校验并去重结构化机器人列表：[{\"name\": \"...\", \"user_id\": \"...\", \"kind\": \"chat\"|\"silent\"}]。"""
    if not isinstance(raw, list):
        raise ValueError("bots 必须为列表")
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()[:40]
        user_id = str(item.get("user_id") or "").strip()[:32]
        if "\n" in name or "\r" in name or "\n" in user_id or "\r" in user_id:
            raise ValueError("机器人昵称或 QQ 号不允许包含换行符")
        if not name and not user_id:
            continue
        kind_raw = str(item.get("kind") or "chat").strip().lower()
        kind = "silent" if kind_raw == "silent" else "chat"
        key = (user_id, name.lower(), kind)
        if key in seen:
            continue
        seen.add(key)
        out.append({"name": name, "user_id": user_id, "kind": kind})
    return out


def bots_to_settings_fields(bots: list[dict[str, str]]) -> dict[str, str]:
    """将结构化本群机器人列表编译为 PeerBotGuard / Settings 使用的四个字符串字段。"""
    chat_names: list[str] = []
    chat_ids: list[str] = []
    silent_names: list[str] = []
    silent_ids: list[str] = []
    for bot in bots:
        name = str(bot.get("name") or "").strip()
        uid = str(bot.get("user_id") or "").strip()
        kind = str(bot.get("kind") or "chat").strip().lower()
        if kind == "silent":
            if name and name not in silent_names:
                silent_names.append(name)
            if uid and uid not in silent_ids:
                silent_ids.append(uid)
        else:
            if name and name not in chat_names:
                chat_names.append(name)
            if uid and uid not in chat_ids:
                chat_ids.append(uid)
    return {
        "bot_nicknames": ",".join(chat_names),
        "bot_user_ids": ",".join(chat_ids),
        "silent_bot_nicknames": ",".join(silent_names),
        "silent_bot_user_ids": ",".join(silent_ids),
    }


def bots_from_legacy_fields(
    *,
    bot_nicknames: str = "",
    bot_user_ids: str = "",
    silent_bot_nicknames: str = "",
    silent_bot_user_ids: str = "",
) -> list[dict[str, str]]:
    """把旧版 4 个逗号分隔字符串无损转成结构化机器人列表（供首次迁移展示）。"""
    out: list[dict[str, str]] = []
    s_names = _split_csv(silent_bot_nicknames)
    s_ids = _split_csv(silent_bot_user_ids)
    s_name_set = {n.lower() for n in s_names}
    s_id_set = set(s_ids)

    # 先收录静音工具机器人
    for idx in range(max(len(s_names), len(s_ids))):
        name = s_names[idx] if idx < len(s_names) else ""
        uid = s_ids[idx] if idx < len(s_ids) else ""
        if name or uid:
            out.append({"name": name, "user_id": uid, "kind": "silent"})

    # 再收录聊天类机器人（剔除已在 silent 中出现的重复项）
    c_names = [n for n in _split_csv(bot_nicknames) if n.lower() not in s_name_set]
    c_ids = [u for u in _split_csv(bot_user_ids) if u not in s_id_set]
    for idx in range(max(len(c_names), len(c_ids))):
        name = c_names[idx] if idx < len(c_names) else ""
        uid = c_ids[idx] if idx < len(c_ids) else ""
        if name or uid:
            out.append({"name": name, "user_id": uid, "kind": "chat"})
    return out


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
    if name == "reply_model":
        return text[:120] if text else None
    return text


def group_profile_path(workspace_dir: Path) -> Path:
    return Path(workspace_dir) / GROUP_PROFILE_FILENAME


def load_group_profile(workspace_dir: Path) -> dict[str, Any]:
    """读取单群独立覆盖项；文件不存在或损坏时安全回落空字典。"""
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
    if "bots" in raw and isinstance(raw["bots"], list):
        try:
            cleaned["bots"] = normalize_bots_list(raw["bots"])
        except ValueError:
            pass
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
    if "bots" in payload:
        if payload["bots"] is None:
            current.pop("bots", None)
        else:
            current["bots"] = normalize_bots_list(payload["bots"])
            # 切到结构化 bots 后清理旧版 4 个逗号残余字段，避免双源冲突
            for legacy_k in _BOT_STRING_KEYS:
                current.pop(legacy_k, None)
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
    if "bots" in overrides and isinstance(overrides["bots"], list):
        updates.update(bots_to_settings_fields(overrides["bots"]))
    if not updates:
        return base_settings
    return base_settings.model_copy(update=updates)


def resolve_group_bots(
    group_settings: Settings,
    overrides: dict[str, Any],
    *,
    is_root_group: bool,
) -> list[dict[str, str]]:
    """解析该群最终生效的结构化机器人列表（绝不跨群泄露）。"""
    if "bots" in overrides and isinstance(overrides["bots"], list):
        return list(overrides["bots"])
    if any(k in overrides for k in _BOT_STRING_KEYS):
        return bots_from_legacy_fields(
            bot_nicknames=str(overrides.get("bot_nicknames") or ""),
            bot_user_ids=str(overrides.get("bot_user_ids") or ""),
            silent_bot_nicknames=str(overrides.get("silent_bot_nicknames") or ""),
            silent_bot_user_ids=str(overrides.get("silent_bot_user_ids") or ""),
        )
    if is_root_group:
        return bots_from_legacy_fields(
            bot_nicknames=group_settings.bot_nicknames,
            bot_user_ids=group_settings.bot_user_ids,
            silent_bot_nicknames=group_settings.silent_bot_nicknames,
            silent_bot_user_ids=group_settings.silent_bot_user_ids,
        )
    return []


def read_group_profile_payload(
    base_settings: Settings,
    group_workspace_dir: Path,
    *,
    group_id: str = "",
) -> dict[str, Any]:
    """返回前端展示所需的单群覆盖项、全局默认值、结构化本群机器人与最终生效值。"""
    overrides = load_group_profile(group_workspace_dir)
    is_root = not group_id or group_id.strip() == base_settings.group_id.strip()
    scoped_base = (
        base_settings
        if is_root
        else base_settings.model_copy(update={k: "" for k in _BOT_STRING_KEYS})
    )
    effective_settings = apply_group_profile_to_settings(scoped_base, overrides)
    defaults: dict[str, Any] = {}
    effective: dict[str, Any] = {}
    for name, (_kind, in_settings) in _SCHEMA_MAP.items():
        if in_settings:
            defaults[name] = getattr(scoped_base, name)
            effective[name] = getattr(effective_settings, name)
        else:
            defaults[name] = ""
            effective[name] = str(overrides.get(name) or "")
    bots = resolve_group_bots(effective_settings, overrides, is_root_group=is_root)
    return {
        "overrides": overrides,
        "defaults": defaults,
        "effective": effective,
        "bots": bots,
    }


def apply_group_profile_live(
    ctx: GroupContext,
    global_settings: Settings,
    overrides: dict[str, Any],
) -> None:
    """运行期热更新单群内存配置（备注、影子模式、节律、本群机器人过滤、语音开关），无需重启。"""
    is_root = ctx.group_id.strip() == global_settings.group_id.strip()
    reset_fields: dict[str, Any] = {
        name: ("" if (name in _BOT_STRING_KEYS and not is_root) else getattr(global_settings, name))
        for name, (_kind, in_settings) in _SCHEMA_MAP.items()
        if in_settings
    }
    base_for_group = ctx.settings.model_copy(update=reset_fields)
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
