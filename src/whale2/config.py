from __future__ import annotations

import os
import re
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _default_breeze_cookie_path() -> Path:
    """1.0 现成 Cookie 文件默认位置：%LOCALAPPDATA%\\WhaleWhale\\breeze.cookie。"""
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        return Path(local_app_data) / "WhaleWhale" / "breeze.cookie"
    return Path.home() / "WhaleWhale" / "breeze.cookie"


class Settings(BaseSettings):
    """全局运行配置，从 .env 与环境变量读取。"""

    model_config = SettingsConfigDict(
        env_prefix="WHALE2_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 代理与模型（支持 DeepSeek 官方 / OpenAI 兼容接口 / 本地代理）
    llm_base_url: str = "http://127.0.0.1:3425/v1"
    llm_api_key: str = ""
    fast_model: str = "deepseek-chat"
    reply_model: str = ""  # 可选：群聊表达器（Replyer）独立模型，留空则沿用 fast_model
    sleep_model: str = "deepseek-chat"
    vision_model: str = "deepseek-chat"
    fast_disable_thinking: bool = True
    single_hop: bool = False  # False = 默认两跳分离（更灵动）；True = 单跳极速
    llm_timeout_seconds: float = 20.0
    sleep_timeout_seconds: float = 90.0  # 睡眠期离线整理长输出 JSON 独立超时，不拖慢热路径

    # QQ 协议端（无头 LLBot / OneBot 11 正向 WebSocket）
    onebot_ws_url: str = "ws://127.0.0.1:3001"
    onebot_access_token: str = ""
    shadow_mode: bool = True  # True = 只看不发，写入 data/shadow_log.jsonl；False = 真发群消息

    # 路径
    legacy_db_path: Path = Path("data/legacy/archive.db")
    workspace_dir: Path = Path("workspace")
    l0_db_path: Path = Path("data/v2_l0.db")
    shadow_log_path: Path = Path("data/shadow_log.jsonl")
    pid_lock_path: Path = Path("data/whale2.pid")
    snapshots_dir: Path = Path("data/snapshots")
    eval_output_dir: Path = Path("eval_data")
    shadow_log_keep_days: int = 30
    tts_keep_days: int = 7
    max_snapshots: int = 30
    alert_cooldown_seconds: float = 21600.0
    llm_failure_alert_threshold: int = 3

    # 群与身份（通过 .env 或「基础设置」页配置，源码绝不硬编码真实群号与 QQ 号）
    group_id: str = ""
    extra_group_ids: str = ""  # 逗号分隔的副群号（每群独立记忆台与数据库，绝不跨群串台）
    self_id: str = ""
    self_name: str = "鲸鲸"
    bot_nicknames: str = ""  # 逗号分隔的群内其他 bot 昵称关键词
    bot_user_ids: str = ""  # 逗号分隔的群内其他 bot QQ 号
    silent_bot_nicknames: str = ""  # 播报类工具 bot 昵称（过滤记忆但不触发礼让冷却）
    silent_bot_user_ids: str = ""  # 播报类工具 bot QQ 号
    owner_ids: str = ""  # 逗号分隔的主人 QQ 号白名单（私聊控制指令唯一入口）

    # 能力开关与硬保险丝
    web_lookup_enabled: bool = True
    vision_enabled: bool = True
    voice_enabled: bool = False  # 默认关闭；配好 BreezeBlue key 后可启用
    breeze_api_key: str = ""
    breeze_voice_id: str = ""
    voice_probability: float = 0.05
    voice_max_per_day: int = 3
    voice_max_chars: int = 24
    voice_timeout_seconds: float = 8.0

    # BreezeBlue 每日积分自动签到（可选，默认关闭）
    breeze_checkin_enabled: bool = False
    breeze_cookie_path: Path = Field(default_factory=_default_breeze_cookie_path)

    debounce_seconds: float = 6.0
    mention_debounce_seconds: float = 1.5
    wait_recheck_seconds: float = 8.0
    min_gap_seconds: float = 45.0
    max_replies_per_hour: int = 8
    max_replies_per_day: int = 70
    stale_cutoff_seconds: int = 120
    sleep_hour: int = 3
    sleep_minute: int = 30
    group_refresh_days: int = 14  # 每隔 N 天在夜间整理后温和刷新一次 GROUP.md（0=关闭，长周期兼顾缓存稳定与防过时）

    # 冷场低频冒泡（基于 v2_l0.db 白天真实静默分布校准为 20 分钟；日程仍与回复提示词物理隔离）
    proactive_enabled: bool = True
    proactive_silence_minutes: int = 20
    proactive_max_per_day: int = 2

    # 仅本机 127.0.0.1 轻量网页管理台（严禁暴露局域网/公网，设为 False 时零端口监听）
    web_console_enabled: bool = True
    web_console_host: str = "127.0.0.1"
    web_console_port: int = 18345

    # 一体化桌面宿主：原地静默托管无头 QQ 内核（LuckyLillia / LLBot）与可选本地代理
    magpie_exe_path: str = ""
    llbot_exe_path: str = ""
    llbot_webui_url: str = "http://127.0.0.1:3081"

    @property
    def effective_reply_model(self) -> str:
        """群聊表达器实际使用的模型：配置了 reply_model 用它，否则沿用 fast_model。"""
        return self.reply_model.strip() or self.fast_model

    @property
    def extra_group_id_list(self) -> list[str]:
        primary = self.group_id.strip()
        seen: set[str] = {primary} if primary else set()
        out: list[str] = []
        for raw in re.split(r"[,，\s]+", self.extra_group_ids):
            gid = raw.strip()
            if gid and gid not in seen:
                seen.add(gid)
                out.append(gid)
        return out

    @property
    def all_group_ids(self) -> list[str]:
        primary = self.group_id.strip()
        return ([primary] if primary else []) + self.extra_group_id_list

    def for_group(self, group_id: str) -> Settings:
        """为指定群生成物理隔离的路径配置并叠加该群独立的 group_profile.json 覆写。"""
        from whale2.runtime.group_profile import apply_group_profile_to_settings, load_group_profile

        gid = group_id.strip()
        if not gid or gid == self.group_id.strip():
            overrides = load_group_profile(self.workspace_dir)
            return apply_group_profile_to_settings(self, overrides) if overrides else self
        data_group_dir = self.l0_db_path.parent / "groups" / gid
        sub_ws = self.workspace_dir / "GROUPS" / gid
        # 重要：同群其他机器人天然按群归属，绝不把别的群的机器人名单继承给当前群（防过度保护）
        base = self.model_copy(
            update={
                "group_id": gid,
                "extra_group_ids": "",
                "workspace_dir": sub_ws,
                "l0_db_path": data_group_dir / "v2_l0.db",
                "shadow_log_path": data_group_dir / "shadow_log.jsonl",
                "snapshots_dir": data_group_dir / "snapshots",
                "bot_nicknames": "",
                "bot_user_ids": "",
                "silent_bot_nicknames": "",
                "silent_bot_user_ids": "",
                "web_console_enabled": False,
                "breeze_checkin_enabled": False,
            }
        )
        overrides = load_group_profile(sub_ws)
        return apply_group_profile_to_settings(base, overrides) if overrides else base

    @property
    def peer_bot_names(self) -> set[str]:
        return {n.strip().upper() for n in self.bot_nicknames.split(",") if n.strip()}

    @property
    def peer_bot_ids(self) -> set[str]:
        return {u.strip() for u in self.bot_user_ids.split(",") if u.strip()}

    @property
    def silent_peer_bot_names(self) -> set[str]:
        return {n.strip().upper() for n in self.silent_bot_nicknames.split(",") if n.strip()}

    @property
    def silent_peer_bot_ids(self) -> set[str]:
        return {u.strip() for u in self.silent_bot_user_ids.split(",") if u.strip()}

    @property
    def owner_id_set(self) -> set[str]:
        return {u.strip() for u in self.owner_ids.split(",") if u.strip()}


def load_settings() -> Settings:
    return Settings()
