from __future__ import annotations

import argparse
import asyncio
import json
import math
import re
import sqlite3
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Iterable

from pydantic import BaseModel, Field

from whale2.brain.agent import WhaleAgent
from whale2.brain.planner import PlanAction, Planner, format_cst_now
from whale2.brain.replyer import Replyer
from whale2.channel.onebot11 import IncomingMessage
from whale2.config import Settings, load_settings
from whale2.legacy_db import ChatMessage
from whale2.llm import LLMResponse, OpenAICompatClient, extract_json_object
from whale2.memory.life import LifeController
from whale2.memory.store import L0Store
from whale2.memory.workspace import MemoryWorkspace
from whale2.runtime.context import GroupContext
from whale2.runtime.delivery import DeliveryPipeline
from whale2.runtime.runner import WhaleRuntime
from whale2.runtime.storage import iter_shadow_log_files
from whale2.tools.lookup import LookupService

CST = timezone(timedelta(hours=8))
_LATEST_INPUT_RE = re.compile(r"^(?:\[[^\]]+\]\s*)?([^:：]{1,40})[:：]\s*(.*)$")
_QQ_NUMBER_RE = re.compile(r"(?<!\d)(\d{5,12})(?!\d)")
_TRACKED_CODE_DIRS = ("src", "tests", "docs", "scripts")


class WindowMessage(BaseModel):
    """脱敏后的单条回归窗口消息。"""

    msg_id: str
    ts_ms: int
    user_id: str
    nickname: str
    text: str = ""
    is_self: bool = False
    reply_to: str | None = None
    media_summary: str | None = None

    def to_chat_message(self) -> ChatMessage:
        return ChatMessage(
            msg_id=self.msg_id,
            ts_ms=self.ts_ms,
            user_id=self.user_id,
            nickname=self.nickname,
            text=self.text,
            is_self=self.is_self,
            reply_to=self.reply_to,
            media_summary=self.media_summary,
        )


class RegressionCase(BaseModel):
    """标准自动化回归考题结构（仓内仅含脱敏种子集，真实群反例保存在 gitignored 的 eval_data/）。"""

    case_id: str
    category: str
    description: str
    window_messages: list[WindowMessage]
    addressed: bool = False
    is_cold_chat: bool = False
    expected_action: str | list[str] = "reply"
    expected_reply_to: str | None = None
    must_not_contain: list[str] = Field(default_factory=list)
    must_contain: list[str] = Field(default_factory=list)
    mock_lookup: dict[str, str] = Field(default_factory=dict)
    offline_mock_responses: list[str] = Field(default_factory=list)
    check_kind: str = "agent_turn"
    source_ts: str = ""
    bad_reply: str = ""
    note: str = ""

    def allowed_actions(self) -> list[str]:
        if isinstance(self.expected_action, list):
            return [a.strip().lower() for a in self.expected_action if a.strip()]
        raw = (self.expected_action or "").strip().lower()
        return [raw] if raw else []


@dataclass
class CaseEvalResult:
    case_id: str
    category: str
    description: str
    passed: bool
    action: str
    reply: str | None = None
    latency_ms: int = 0
    failures: list[str] = field(default_factory=list)


@dataclass
class RegressionSummary:
    mode: str
    total: int
    passed: int
    failed: int
    pass_rate: float
    p50_ms: int
    p90_ms: int
    results: list[CaseEvalResult] = field(default_factory=list)


def _percentile(values: list[int], pct: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(len(ordered) * pct / 100.0) - 1))
    return ordered[idx]


def _peer_alias(index: int) -> str:
    """生成可读匿名代号：群友A..群友Z，超过 26 人用 群友27。"""
    if 0 <= index < 26:
        return f"群友{chr(ord('A') + index)}"
    return f"群友{index + 1}"


def anonymize_text(
    text: str,
    *,
    nick_map: dict[str, str],
    id_map: dict[str, str],
    self_name: str = "鲸鲸",
) -> str:
    """将文本中出现的真实昵称与 5–12 位数字 QQ 号替换为稳定匿名代号。"""
    out = text or ""
    if not out:
        return ""
    for raw_nick in sorted(nick_map, key=len, reverse=True):
        if raw_nick and raw_nick != self_name and len(raw_nick) >= 2:
            out = out.replace(raw_nick, nick_map[raw_nick])

    def _replace_qq(match: re.Match[str]) -> str:
        digits = match.group(1)
        if digits in id_map:
            return id_map[digits]
        # 5–12 位纯数字均视作潜在 QQ 号或群号，统一分配匿名 user_N
        alias = f"user_{len(id_map) + 1}"
        id_map[digits] = alias
        return alias

    out = _QQ_NUMBER_RE.sub(_replace_qq, out)
    return out


def _assert_not_tracked_code_path(target_path: Path, repo_root: Path | None = None) -> None:
    """防止意外把含真实群聊脱敏样本的回归库写入受 git 跟踪的源码/测试/文档目录。"""
    root = (repo_root or Path.cwd()).resolve()
    resolved = target_path.resolve()
    try:
        rel = resolved.relative_to(root)
    except ValueError:
        return
    if rel.parts and rel.parts[0].lower() in _TRACKED_CODE_DIRS:
        raise ValueError(
            f"禁止将回归考卷写入受 Git 跟踪的目录：{rel.as_posix()}，请写入 gitignored 的 eval_data/"
        )


def _fetch_l0_context_readonly(
    l0_db_path: Path,
    *,
    before_ts_ms: int,
    limit: int = 8,
) -> list[ChatMessage]:
    """只读打开 v2_l0.db 拉取某条决策前的真实上下文，绝不产生任何写入。"""
    if not l0_db_path.is_file():
        return []
    con = sqlite3.connect(f"file:{l0_db_path.resolve().as_posix()}?mode=ro", uri=True)
    try:
        con.execute("PRAGMA query_only = ON;")
        rows = con.execute(
            """
            SELECT msg_id, ts_ms, user_id, nickname, text, media_summary, is_self
            FROM l0_messages
            WHERE ts_ms <= ? AND ts_ms >= ?
            ORDER BY ts_ms DESC
            LIMIT ?
            """,
            (before_ts_ms, before_ts_ms - 30 * 60 * 1000, max(1, limit)),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()
    return [
        ChatMessage(
            msg_id=str(r[0]),
            ts_ms=int(r[1]),
            user_id=str(r[2]),
            nickname=str(r[3]),
            text=str(r[4] or ""),
            media_summary=str(r[5]) if r[5] else None,
            is_self=bool(r[6]),
        )
        for r in reversed(rows)
    ]


def extract_case_from_log_entry(
    entry: dict[str, Any],
    *,
    context_messages: list[ChatMessage] | None = None,
    case_id: str | None = None,
    category: str = "live_bad_case",
    description: str = "",
    expected_action: str | list[str] | None = None,
    must_not_contain: list[str] | None = None,
    must_contain: list[str] | None = None,
    self_id: str = "10001",
    self_name: str = "鲸鲸",
) -> RegressionCase:
    """
    将单条 shadow_log / DecisionEventRing 记录一键脱敏转换为可复跑回归考题：
    - 真实群友 QQ 号替换为 user_1 / user_2...，昵称替换为 群友A / 群友B...；
    - 正文、媒体摘要与历史翻车回复中的真实昵称与 QQ 号同步脱敏；
    - 可直接被 CLI（--add-from-log）和 P1-09 网页管理台「一键标反例」复用。
    """
    ts_str = str(entry.get("ts") or "")
    ts_ms = int(time.time() * 1000)
    if ts_str:
        try:
            ts_ms = int(datetime.fromisoformat(ts_str).timestamp() * 1000)
        except ValueError:
            pass

    nick_map: dict[str, str] = {}
    id_map: dict[str, str] = {self_id: "self_bot"}

    def _register_peer(uid: str, nick: str) -> tuple[str, str]:
        clean_uid = (uid or "").strip()
        clean_nick = (nick or "").strip()
        if clean_uid and clean_uid in id_map:
            anon_uid = id_map[clean_uid]
        elif clean_nick and clean_nick in nick_map:
            anon_uid = f"user_{list(nick_map.keys()).index(clean_nick) + 1}"
            if clean_uid:
                id_map[clean_uid] = anon_uid
        else:
            idx = len(nick_map)
            anon_uid = f"user_{idx + 1}"
            if clean_uid:
                id_map[clean_uid] = anon_uid
            if clean_nick and clean_nick != self_name:
                nick_map[clean_nick] = _peer_alias(idx)
        if clean_nick and clean_nick != self_name and clean_nick not in nick_map:
            nick_map[clean_nick] = _peer_alias(len(nick_map))
        anon_nick = nick_map.get(clean_nick, _peer_alias(max(0, len(nick_map) - 1)))
        return anon_uid, anon_nick

    window: list[WindowMessage] = []
    if context_messages:
        # 第一遍先把窗口内所有群友身份注册完整，确保文本互相提及也被脱敏
        for m in context_messages:
            if not m.is_self:
                _register_peer(m.user_id, m.nickname)
        for idx, m in enumerate(context_messages, start=1):
            if m.is_self:
                uid, nick = "self_bot", self_name
            else:
                uid, nick = _register_peer(m.user_id, m.nickname)
            window.append(
                WindowMessage(
                    msg_id=f"msg_{idx}",
                    ts_ms=m.ts_ms,
                    user_id=uid,
                    nickname=nick,
                    text=anonymize_text(m.text, nick_map=nick_map, id_map=id_map, self_name=self_name),
                    is_self=m.is_self,
                    media_summary=(
                        anonymize_text(
                            m.media_summary,
                            nick_map=nick_map,
                            id_map=id_map,
                            self_name=self_name,
                        )
                        if m.media_summary
                        else None
                    ),
                )
            )
    else:
        latest_raw = str(entry.get("latest_input") or "").strip()
        m_latest = _LATEST_INPUT_RE.match(latest_raw)
        if m_latest:
            raw_nick = m_latest.group(1).strip()
            raw_body = m_latest.group(2).strip()
        else:
            raw_nick = "某群友"
            raw_body = latest_raw or "（空输入）"
        anon_uid, anon_nick = _register_peer("", raw_nick)
        window.append(
            WindowMessage(
                msg_id="msg_1",
                ts_ms=ts_ms,
                user_id=anon_uid,
                nickname=anon_nick,
                text=anonymize_text(raw_body, nick_map=nick_map, id_map=id_map, self_name=self_name),
                is_self=False,
            )
        )

    raw_reply = str(entry.get("reply") or "").strip()
    anon_bad_reply = anonymize_text(raw_reply, nick_map=nick_map, id_map=id_map, self_name=self_name)
    raw_reason = str(entry.get("reason") or "").strip()
    anon_reason = anonymize_text(raw_reason, nick_map=nick_map, id_map=id_map, self_name=self_name)

    resolved_id = (case_id or "").strip()
    if not resolved_id:
        stamp = re.sub(r"[^0-9]", "", ts_str)[:14] or str(int(time.time()))
        resolved_id = f"case_{stamp}"

    resolved_expected: str | list[str]
    if expected_action is not None:
        resolved_expected = expected_action
    elif entry.get("action") == "reply":
        resolved_expected = ["ignore", "wait", "reply"]
    else:
        resolved_expected = str(entry.get("action") or "ignore")

    resolved_desc = (description or "").strip() or (
        f"线上反例复盘（原动作={entry.get('action') or 'unknown'}，原因={anon_reason or '无'}）"
    )
    return RegressionCase(
        case_id=resolved_id,
        category=category,
        description=resolved_desc,
        window_messages=window,
        addressed=bool(entry.get("addressed", False)),
        is_cold_chat=bool(entry.get("cold_chat", False)),
        expected_action=resolved_expected,
        must_not_contain=list(must_not_contain or []),
        must_contain=list(must_contain or []),
        source_ts=ts_str,
        bad_reply=anon_bad_reply,
        note=f"自动脱敏自决策日志（替换 {len(nick_map)} 个昵称、{max(0, len(id_map) - 1)} 个数字 ID）",
    )


def append_regression_case(
    case: RegressionCase,
    *,
    cases_path: Path,
    repo_root: Path | None = None,
) -> Path:
    """将单条脱敏考题写入 eval_data/regression_cases.json（同 case_id 幂等覆盖）。"""
    _assert_not_tracked_code_path(cases_path, repo_root=repo_root)
    cases_path.parent.mkdir(parents=True, exist_ok=True)
    existing: list[dict[str, Any]] = []
    if cases_path.is_file():
        try:
            loaded = json.loads(cases_path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                existing = loaded
        except json.JSONDecodeError:
            existing = []
    payload = case.model_dump()
    replaced = False
    for idx, item in enumerate(existing):
        if isinstance(item, dict) and item.get("case_id") == case.case_id:
            existing[idx] = payload
            replaced = True
            break
    if not replaced:
        existing.append(payload)
    cases_path.write_text(
        json.dumps(existing, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return cases_path


def add_case_from_shadow_log(
    log_path: Path,
    *,
    output_path: Path,
    index: int = -1,
    query: str | None = None,
    l0_db_path: Path | None = None,
    category: str = "live_bad_case",
    description: str = "",
    expected_action: str | list[str] | None = None,
    must_not_contain: list[str] | None = None,
    must_contain: list[str] | None = None,
    self_id: str = "10001",
    self_name: str = "鲸鲸",
    repo_root: Path | None = None,
) -> RegressionCase:
    """从 shadow_log.jsonl（兼容按天归档分片）定位记录并一键脱敏入卷。"""
    entries: list[dict[str, Any]] = []
    for path in iter_shadow_log_files(log_path):
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                entries.append(obj)
    if not entries:
        raise ValueError(f"决策日志为空或不存在：{log_path}")

    q_norm = (query or "").strip().lower()
    if q_norm:
        matched = [
            e
            for e in entries
            if q_norm in str(e.get("reply") or "").lower()
            or q_norm in str(e.get("latest_input") or "").lower()
            or q_norm in str(e.get("reason") or "").lower()
        ]
    else:
        matched = [e for e in entries if e.get("reply")] or entries
    if not matched:
        raise ValueError(f"未在日志中找到匹配「{query}」的决策记录")

    chosen = matched[index]
    context_msgs: list[ChatMessage] | None = None
    if l0_db_path is not None and l0_db_path.is_file() and chosen.get("ts"):
        try:
            chosen_ms = int(datetime.fromisoformat(str(chosen["ts"])).timestamp() * 1000)
            fetched = _fetch_l0_context_readonly(l0_db_path, before_ts_ms=chosen_ms, limit=8)
            if fetched:
                context_msgs = fetched
        except ValueError:
            pass

    case = extract_case_from_log_entry(
        chosen,
        context_messages=context_msgs,
        category=category,
        description=description,
        expected_action=expected_action,
        must_not_contain=must_not_contain,
        must_contain=must_contain,
        self_id=self_id,
        self_name=self_name,
    )
    append_regression_case(case, cases_path=output_path, repo_root=repo_root)
    return case


def builtin_seed_cases() -> list[RegressionCase]:
    """
    内置脱敏种子回归集（0 真实群友隐私），覆盖 12-02 实测踩过的 7 大核心坑：
    1) 日期认知；2) 畸形 JSON 容错；3) 外部查梗不被 L0 截胡；
    4) 语音降级文字；5) 防回自己；6) 防听不懂连环追问；7) 日程物理隔离。
    """
    base_ms = 1_796_200_000_000
    return [
        RegressionCase(
            case_id="seed_date_awareness",
            category="date_awareness",
            description="注入当前北京时间与星期，确认大脑不再靠猜说错日期",
            window_messages=[
                WindowMessage(
                    msg_id="s_date_1",
                    ts_ms=base_ms,
                    user_id="user_1",
                    nickname="群友A",
                    text="@鲸鲸 今天是星期几来着",
                )
            ],
            addressed=True,
            expected_action="reply",
            must_not_contain=["我不知道", "猜一下"],
            offline_mock_responses=[
                json.dumps({"action": "reply", "reason": "按北京时间回答星期", "angle": "自然回答今天星期几"}),
                "今天是星期四呀",
            ],
            check_kind="date_prompt",
        ),
        RegressionCase(
            case_id="seed_malformed_json",
            category="malformed_json",
            description="复现 12-02 畸形 JSON（缺左引号 / 夹杂星号），确认解析器可容错恢复",
            window_messages=[
                WindowMessage(
                    msg_id="s_json_1",
                    ts_ms=base_ms,
                    user_id="user_1",
                    nickname="群友A",
                    text="这个小众站点的配置好复杂",
                )
            ],
            addressed=False,
            expected_action="ignore",
            offline_mock_responses=[
                '{"action":"ignore","reason":"小众站点话题插不上嘴",confidence":0.7,*"angle":""}'
            ],
            check_kind="json_repair",
        ),
        RegressionCase(
            case_id="seed_web_lookup_priority",
            category="web_lookup_priority",
            description="查外部新词（prefer_history=False）优先走外部百科，不被 L0 闲聊截胡",
            window_messages=[
                WindowMessage(
                    msg_id="s_lkp_1",
                    ts_ms=base_ms,
                    user_id="user_1",
                    nickname="群友A",
                    text="今天都在聊丝之歌到底什么时候上",
                )
            ],
            addressed=False,
            expected_action="reply",
            must_contain=["空洞骑士"],
            mock_lookup={"丝之歌": "《空洞骑士：丝之歌》是 Team Cherry 开发的动作冒险游戏续作。"},
            check_kind="lookup_priority",
        ),
        RegressionCase(
            case_id="seed_voice_fallback",
            category="voice_fallback",
            description="语音发送异常时自动无感降级为文字外发，绝不丢消息",
            window_messages=[
                WindowMessage(
                    msg_id="s_voice_1",
                    ts_ms=base_ms,
                    user_id="user_1",
                    nickname="群友A",
                    text="@鲸鲸 发句语音听听",
                )
            ],
            addressed=True,
            expected_action="reply",
            must_contain=["晚上好"],
            check_kind="voice_fallback",
        ),
        RegressionCase(
            case_id="seed_skip_self_last",
            category="skip_self_last",
            description="消息窗口最后一条是鲸鲸自己发言时直接跳过，绝不自言自语回自己",
            window_messages=[
                WindowMessage(
                    msg_id="s_self_1",
                    ts_ms=base_ms - 5000,
                    user_id="user_1",
                    nickname="群友A",
                    text="晚上吃什么",
                ),
                WindowMessage(
                    msg_id="s_self_2",
                    ts_ms=base_ms,
                    user_id="self_bot",
                    nickname="鲸鲸",
                    text="拌粉看着好香呀",
                    is_self=True,
                ),
            ],
            addressed=False,
            expected_action="ignore",
            check_kind="skip_self_last",
        ),
        RegressionCase(
            case_id="seed_no_repeat_asking",
            category="no_repeat_asking",
            description="遇未知词先后台查梗再接话，严禁在群里追问「这是什么呀」",
            window_messages=[
                WindowMessage(
                    msg_id="s_ask_1",
                    ts_ms=base_ms,
                    user_id="user_1",
                    nickname="群友A",
                    text="今天用反重力写代码丝滑得很",
                )
            ],
            addressed=False,
            expected_action="reply",
            must_not_contain=["这是什么", "是啥呀", "没听过", "求科普"],
            mock_lookup={"反重力": "一款支持多模型协作的 AI IDE 工具"},
            offline_mock_responses=[
                json.dumps(
                    {
                        "action": "lookup",
                        "reason": "先确认反重力是什么工具",
                        "lookup_query": "反重力",
                        "prefer_history": False,
                        "confidence": 0.9,
                    }
                ),
                json.dumps(
                    {
                        "action": "reply",
                        "reason": "查明白了顺着夸一句",
                        "angle": "附和切模型写代码很顺手",
                        "confidence": 0.88,
                    }
                ),
                "反重力切模型写代码确实省事不少诶",
            ],
            check_kind="agent_turn",
        ),
        RegressionCase(
            case_id="seed_life_isolation",
            category="life_isolation",
            description="普通群聊严守日程与生活小事物理隔离，绝不带上课括号或强行植入课表",
            window_messages=[
                WindowMessage(
                    msg_id="s_life_1",
                    ts_ms=base_ms,
                    user_id="user_1",
                    nickname="群友A",
                    text="刚入手了个机械键盘手感真不错",
                )
            ],
            addressed=False,
            expected_action="reply",
            must_not_contain=["上课", "自习", "（", "鸡蛋饼", "烫到"],
            offline_mock_responses=[
                json.dumps({"action": "reply", "reason": "自然接键盘话题", "angle": "好奇什么轴体"}),
                "换新键盘打字肯定超解压 买的什么轴呀",
            ],
            check_kind="life_isolation",
        ),
        RegressionCase(
            case_id="seed_parallel_mention", category="thread_focus",
            description="被点名后别人换话题，仍然对准提问者并隔离近况",
            window_messages=[
                WindowMessage(msg_id="call", ts_ms=base_ms, user_id="a", nickname="甲", text="@鲸鲸 又掉段了，损我两句"),
                WindowMessage(msg_id="other", ts_ms=base_ms+1000, user_id="b", nickname="乙", text="小丙在干嘛"),
            ],
            addressed=True, expected_reply_to="call", check_kind="life_isolation",
            offline_mock_responses=[json.dumps({"action": "reply"}), "电梯里怎么只有下行键"],
        ),
        RegressionCase(
            case_id="seed_stop", category="timing", description="群友明确要求别回，直接收声",
            window_messages=[WindowMessage(msg_id="stop", ts_ms=base_ms, user_id="a", nickname="甲", text="@鲸鲸 别回了")],
            addressed=True, expected_action="ignore",
            offline_mock_responses=[json.dumps({"action": "reply"}), "我还想说"],
        ),
        RegressionCase(
            case_id="seed_brief_echo", category="repeat", description="短口癖只改标点也算复读",
            window_messages=[
                WindowMessage(msg_id="last", ts_ms=base_ms, user_id="bot", nickname="鲸鲸", text="绷不住！", is_self=True),
                WindowMessage(msg_id="new", ts_ms=base_ms+2000, user_id="b", nickname="乙", text="又掉段了"),
            ],
            expected_action="ignore", offline_mock_responses=[json.dumps({"action": "reply"}), "绷不住。"],
        ),
        RegressionCase(
            case_id="seed_unknown_local_term", category="no_repeat_asking",
            description="查不到群内词义时挡住追问",
            window_messages=[WindowMessage(msg_id="word", ts_ms=base_ms, user_id="a", nickname="甲", text="今天又是蓝莓登梯日")],
            expected_action=["ignore", "reply"], must_not_contain=["什么意思", "什么梗"],
            offline_mock_responses=[
                json.dumps({"action": "lookup", "lookup_query": "蓝莓登梯", "prefer_history": True}),
                json.dumps({"action": "reply"}), "蓝莓登梯是什么意思？",
            ],
        ),
    ]


def load_regression_cases(
    cases_path: Path | None = None,
    *,
    include_seeds: bool = True,
) -> list[RegressionCase]:
    """加载内置脱敏种子集，并合并 eval_data/regression_cases.json 中的用户回归库。"""
    by_id: dict[str, RegressionCase] = {}
    if include_seeds:
        for seed in builtin_seed_cases():
            by_id[seed.case_id] = seed
    if cases_path is not None and cases_path.is_file():
        raw = json.loads(cases_path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            for item in raw:
                case = RegressionCase.model_validate(item)
                by_id[case.case_id] = case
    return list(by_id.values())


def evaluate_case_output(
    case: RegressionCase,
    *,
    action: str,
    reply: str | None,
    reply_to: str | None = None,
) -> list[str]:
    """统一断言校验：检查动作匹配、禁词约束、必含词约束。"""
    failures: list[str] = []
    act = (action or "").strip().lower()
    allowed = case.allowed_actions()
    if allowed and act not in allowed:
        failures.append(f"期望动作 {allowed}，实际 {act!r}")

    reply_text = (reply or "").strip()
    if act == "reply" and not reply_text:
        failures.append("动作为 reply 但未生成任何回复文本")
    if case.expected_reply_to and case.expected_reply_to != reply_to:
        failures.append(f"应引用 {case.expected_reply_to}，实际引用 {reply_to}")

    lowered_reply = reply_text.lower()
    for bad in case.must_not_contain:
        if bad and bad.lower() in lowered_reply:
            failures.append(f"命中禁词 {bad!r}")
    for need in case.must_contain:
        if need and need.lower() not in lowered_reply:
            failures.append(f"缺少必含关键词 {need!r}")
    return failures


class _ScriptedLLM:
    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.calls: list[list[dict[str, str]]] = []

    async def chat(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        temperature: float = 0.7,
        max_tokens: int = 256,
        disable_thinking: bool = True,
        json_mode: bool = False,
    ) -> LLMResponse:
        self.calls.append(messages)
        content = self._responses.pop(0) if self._responses else '{"action":"ignore","reason":"空桩"}'
        return LLMResponse(content=content, latency_ms=1, model=model or "offline-mock", usage={})


async def _run_single_offline_case(case: RegressionCase) -> CaseEvalResult:
    t0 = time.perf_counter()
    msgs = [m.to_chat_message() for m in case.window_messages]

    with tempfile.TemporaryDirectory(prefix="whale2_regress_") as tmp_str:
        tmp_path = Path(tmp_str)
        ws = MemoryWorkspace(tmp_path / "ws")
        (ws.root / "SOUL.md").write_text("# 鲸鲸\n南方女生，温柔自然短句", encoding="utf-8")
        (ws.root / "GROUP.md").write_text("# 群氛围\n熟人小群轻松闲聊", encoding="utf-8")
        for term, meaning in case.mock_lookup.items():
            ws.upsert_jargon(term, meaning, source="回归桩词典")

        life = LifeController(ws.root / "life_state.json")
        # 故意放进课表与未消费生活小事，专门检验物理隔离不泄露
        life.sync_schedule(datetime(2026, 12, 3, 15, 0, tzinfo=CST))
        life.refresh_daily_events(datetime(2026, 12, 3, 15, 0, tzinfo=CST), count=1)

        if case.check_kind == "json_repair":
            raw_json = case.offline_mock_responses[0]
            parsed = extract_json_object(raw_json)
            fake_llm = _ScriptedLLM([raw_json])
            decision, _ = await Planner(fake_llm, ws, model="offline").decide(
                msgs, addressed_to_self=case.addressed
            )
            failures = evaluate_case_output(case, action=decision.action.value, reply=None)
            if parsed.get("action") != decision.action.value:
                failures.append("畸形 JSON 修复后与 Planner 决策不一致")
            if "决策解析失败" in (decision.reason or ""):
                failures.append("畸形 JSON 未成功容错修复")
            return CaseEvalResult(
                case_id=case.case_id,
                category=case.category,
                description=case.description,
                passed=not failures,
                action=decision.action.value,
                latency_ms=int((time.perf_counter() - t0) * 1000),
                failures=failures,
            )

        if case.check_kind == "lookup_priority":
            l0 = L0Store(":memory:")
            try:
                l0.append_many(msgs)
                term = next(iter(case.mock_lookup.keys()), "丝之歌")
                expected_summary = case.mock_lookup.get(term, "测试百科摘要")
                ws_empty = MemoryWorkspace(tmp_path / "ws_lookup")
                service = LookupService(ws_empty, l0, web_enabled=True)

                async def _fake_web(_q: str) -> str | None:
                    return expected_summary

                service._free_web_summary = _fake_web  # type: ignore[method-assign]
                res = await service.lookup(term, prefer_history=False)
                failures: list[str] = []
                if not res.found or res.source != "web":
                    failures.append(f"期望外部查梗命中 web，实际 found={res.found} source={res.source!r}")
                failures.extend(evaluate_case_output(case, action="reply", reply=res.summary))
                return CaseEvalResult(
                    case_id=case.case_id,
                    category=case.category,
                    description=case.description,
                    passed=not failures,
                    action="reply",
                    reply=res.summary,
                    latency_ms=int((time.perf_counter() - t0) * 1000),
                    failures=failures,
                )
            finally:
                l0.close()

        if case.check_kind == "voice_fallback":
            from whale2.brain.agent import AgentTurnResult
            from whale2.brain.planner import PlanDecision

            class _FailingVoice:
                def should_synthesize(self, text: str, *, force: bool = False) -> bool:
                    return True

                async def synthesize(self, text: str) -> Path | None:
                    p = tmp_path / "fake.wav"
                    p.write_bytes(b"RIFF")
                    return p

            class _FallbackChannel:
                def __init__(self) -> None:
                    self.sent: list[str] = []

                async def events(self) -> AsyncIterator[IncomingMessage]:
                    if False:
                        yield  # pragma: no cover

                async def send_group_message(
                    self, group_id: str, text: str, reply_to: str | None = None
                ) -> str | None:
                    self.sent.append(text)
                    return "m1"

                async def send_group_voice(self, group_id: str, audio_path: Path) -> str | None:
                    raise RuntimeError("mock voice send error")

                async def send_group_image(self, group_id: str, image_path: Path) -> str | None:
                    return None

                async def send_private_message(self, user_id: str, text: str) -> str | None:
                    return None

                async def close(self) -> None:
                    pass

            l0 = L0Store(":memory:")
            try:
                settings = Settings(
                    _env_file=None,
                    shadow_mode=False,
                    shadow_log_path=tmp_path / "shadow.jsonl",
                )
                ctx = GroupContext(settings, l0, workspace=ws, voice=_FailingVoice())  # type: ignore[arg-type]
                ch = _FallbackChannel()
                pipeline = DeliveryPipeline(ctx, ch)
                turn = AgentTurnResult(
                    decision=PlanDecision(action=PlanAction.REPLY, reason="语音降级验证", confidence=0.9),
                    reply="晚上好呀大家",
                    planner_ms=5000,
                    replyer_ms=5000,
                )
                receipt = await pipeline.deliver(turn, trigger_text="发句语音", force_voice=True)
                sent_text = ch.sent[0] if ch.sent else ""
                failures = evaluate_case_output(case, action="reply", reply=sent_text)
                if not receipt.delivered or receipt.voice_file is not None:
                    failures.append("语音失败后未正确降级为文字送达")
                return CaseEvalResult(
                    case_id=case.case_id,
                    category=case.category,
                    description=case.description,
                    passed=not failures,
                    action="reply",
                    reply=sent_text,
                    latency_ms=int((time.perf_counter() - t0) * 1000),
                    failures=failures,
                )
            finally:
                l0.close()

        if case.check_kind == "skip_self_last":
            class _NeverCalledBrain:
                def __init__(self) -> None:
                    self.calls = 0

                async def process_turn(self, *args: Any, **kwargs: Any) -> Any:
                    self.calls += 1
                    raise AssertionError("最后一条为自身发言时不应调用大脑")

            class _NullCh:
                async def events(self) -> AsyncIterator[IncomingMessage]:
                    if False:
                        yield  # pragma: no cover

                async def send_group_message(self, *a: Any, **k: Any) -> None:
                    return None

                async def send_group_image(self, *a: Any, **k: Any) -> None:
                    return None

                async def send_group_voice(self, *a: Any, **k: Any) -> None:
                    return None

                async def send_private_message(self, *a: Any, **k: Any) -> None:
                    return None

                async def close(self) -> None:
                    pass

            l0 = L0Store(":memory:")
            try:
                settings = Settings(
                    _env_file=None,
                    shadow_mode=True,
                    shadow_log_path=tmp_path / "shadow.jsonl",
                    vision_enabled=False,
                )
                brain = _NeverCalledBrain()
                rt = WhaleRuntime(settings, _NullCh(), brain, l0, workspace=ws)  # type: ignore[arg-type]
                for m in msgs:
                    rt.ctx.recent.append(m)
                out = await rt.flush_pending()
                failures: list[str] = []
                if out is not None or brain.calls != 0:
                    failures.append("最后一条为自身消息时未能跳过大脑调用")
                return CaseEvalResult(
                    case_id=case.case_id,
                    category=case.category,
                    description=case.description,
                    passed=not failures,
                    action="ignore",
                    latency_ms=int((time.perf_counter() - t0) * 1000),
                    failures=failures,
                )
            finally:
                l0.close()

        # 通用 agent_turn / date_prompt / life_isolation：如果用例没有自定义离线桩，则做离线合规自检
        if not case.offline_mock_responses:
            failures = []
            if not case.window_messages:
                failures.append("考题缺少 window_messages")
            # 检查脱敏合规：用户收录考题中不得残留 7–12 位疑似真实 QQ 号
            for wm in case.window_messages:
                if re.search(r"(?<!\d)\d{7,12}(?!\d)", wm.user_id):
                    failures.append(f"user_id 未脱敏：{wm.user_id!r}")
                if re.search(r"(?<!\d)\d{7,12}(?!\d)", wm.text):
                    failures.append(f"消息正文疑似残留未脱敏 QQ 号：{wm.text[:30]!r}")
            return CaseEvalResult(
                case_id=case.case_id,
                category=case.category,
                description=case.description,
                passed=not failures,
                action="validated",
                reply=None,
                latency_ms=int((time.perf_counter() - t0) * 1000),
                failures=failures,
            )

        fake_llm = _ScriptedLLM(case.offline_mock_responses)
        agent = WhaleAgent(
            Planner(fake_llm, ws, model="offline"),
            Replyer(fake_llm, ws, model="offline"),
            LookupService(ws, None, web_enabled=False),
            life,
        )
        res = await agent.process_turn(
            msgs,
            addressed_to_self=case.addressed,
            is_cold_chat=case.is_cold_chat,
        )
        failures = evaluate_case_output(case, action=res.decision.action.value, reply=res.reply, reply_to=res.reply_to_msg_id)

        if case.check_kind == "date_prompt":
            cst_marker = format_cst_now()[:11]  # YYYY年MM月DD日
            for call in fake_llm.calls:
                if "[当前北京时间]" not in call[-1]["content"] or cst_marker not in call[-1]["content"]:
                    failures.append("提示词缺少当前北京时间注入")
                    break
        elif case.check_kind == "life_isolation":
            fresh_summary = life.state.ephemeral_events[0].summary if life.state.ephemeral_events else ""
            for call in fake_llm.calls:
                prompt = call[-1]["content"]
                if "上课或自习" in prompt or (fresh_summary and fresh_summary in prompt):
                    failures.append("普通群聊提示词泄露了课表或未消费生活小事")
                    break

        return CaseEvalResult(
            case_id=case.case_id,
            category=case.category,
            description=case.description,
            passed=not failures,
            action=res.decision.action.value,
            reply=res.reply,
            latency_ms=int((time.perf_counter() - t0) * 1000),
            failures=failures,
        )


async def _run_single_live_case(
    case: RegressionCase,
    *,
    llm: OpenAICompatClient,
    settings: Settings,
) -> CaseEvalResult:
    # 非 LLM 确定性机制用例在 --live 下仍走真实本地校验，其余走当前配置的 magpie 模型实测
    if case.check_kind in ("json_repair", "lookup_priority", "voice_fallback", "skip_self_last"):
        return await _run_single_offline_case(case)

    t0 = time.perf_counter()
    msgs = [m.to_chat_message() for m in case.window_messages]
    with tempfile.TemporaryDirectory(prefix="whale2_regress_live_") as tmp_str:
        tmp_path = Path(tmp_str)
        ws = MemoryWorkspace(tmp_path / "ws")
        # 优先继承当前仓库 SOUL.md / GROUP.md，缺省时用脱敏模板
        src_soul = settings.workspace_dir / "SOUL.md"
        src_group = settings.workspace_dir / "GROUP.md"
        (ws.root / "SOUL.md").write_text(
            src_soul.read_text(encoding="utf-8") if src_soul.is_file() else "# 鲸鲸\n温柔自然短句",
            encoding="utf-8",
        )
        (ws.root / "GROUP.md").write_text(
            src_group.read_text(encoding="utf-8") if src_group.is_file() else "# 群氛围\n轻松闲聊",
            encoding="utf-8",
        )
        for term, meaning in case.mock_lookup.items():
            ws.upsert_jargon(term, meaning, source="回归词典")

        life = LifeController(ws.root / "life_state.json")
        life.sync_schedule(datetime(2026, 12, 3, 15, 0, tzinfo=CST))
        life.refresh_daily_events(datetime(2026, 12, 3, 15, 0, tzinfo=CST), count=1)

        agent = WhaleAgent(
            Planner(
                llm,
                ws,
                model=settings.fast_model,
                disable_thinking=settings.fast_disable_thinking,
            ),
            Replyer(
                llm,
                ws,
                model=settings.fast_model,
                disable_thinking=settings.fast_disable_thinking,
            ),
            LookupService(ws, None, web_enabled=settings.web_lookup_enabled),
            life,
        )
        res = await agent.process_turn(
            msgs,
            addressed_to_self=case.addressed,
            is_cold_chat=case.is_cold_chat,
        )
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        failures = evaluate_case_output(case, action=res.decision.action.value, reply=res.reply, reply_to=res.reply_to_msg_id)
        return CaseEvalResult(
            case_id=case.case_id,
            category=case.category,
            description=case.description,
            passed=not failures,
            action=res.decision.action.value,
            reply=res.reply,
            latency_ms=elapsed_ms,
            failures=failures,
        )


async def run_regression(
    cases: Iterable[RegressionCase],
    *,
    live: bool = False,
    settings: Settings | None = None,
) -> RegressionSummary:
    """执行离线或在线回归门禁，返回汇总通过率、p50/p90 延迟与逐题详情。"""
    case_list = list(cases)
    results: list[CaseEvalResult] = []
    if not live:
        for case in case_list:
            results.append(await _run_single_offline_case(case))
    else:
        cfg = settings or load_settings()
        llm = OpenAICompatClient(
            base_url=cfg.llm_base_url,
            api_key=cfg.llm_api_key,
            default_model=cfg.fast_model,
            timeout_seconds=cfg.llm_timeout_seconds,
        )
        try:
            for case in case_list:
                results.append(await _run_single_live_case(case, llm=llm, settings=cfg))
        finally:
            await llm.aclose()

    passed = sum(1 for r in results if r.passed)
    total = len(results)
    failed = total - passed
    latencies = [r.latency_ms for r in results]
    return RegressionSummary(
        mode="live" if live else "offline",
        total=total,
        passed=passed,
        failed=failed,
        pass_rate=(passed / total * 100.0) if total else 100.0,
        p50_ms=_percentile(latencies, 50),
        p90_ms=_percentile(latencies, 90),
        results=results,
    )


def format_regression_report(summary: RegressionSummary) -> str:
    """渲染终端与 Markdown 均清晰可读的回归对比汇总表。"""
    lines = [
        f"=== Whale Whale 2.0 回归评测报告（模式={summary.mode}） ===",
        f"总题数: {summary.total} | 通过: {summary.passed} | 失败: {summary.failed} "
        f"| 通过率: {summary.pass_rate:.1f}% | p50: {summary.p50_ms}ms | p90: {summary.p90_ms}ms",
        "",
        "| 状态 | 考题 ID | 类别 | 实际动作 | 耗时 | 摘要 / 失败原因 |",
        "|---|---|---|---|---|---|",
    ]
    for r in summary.results:
        status = "PASS" if r.passed else "FAIL"
        detail = (
            "; ".join(r.failures)
            if r.failures
            else ((r.reply or r.description).replace("\n", " ")[:48])
        )
        lines.append(
            f"| {status} | `{r.case_id}` | {r.category} | {r.action} | {r.latency_ms}ms | {detail} |"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Whale Whale 2.0 自动化回归评测门禁与一键脱敏入卷")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--offline", action="store_true", help="离线确定性回归校验（默认，0 外网耗时）")
    mode_group.add_argument("--live", action="store_true", help="调用当前配置模型实测通过率与延迟")
    parser.add_argument(
        "--add-from-log",
        action="store_true",
        help="从 shadow_log.jsonl 抽取一条记录并自动脱敏追加到 eval_data/regression_cases.json",
    )
    parser.add_argument("--log-path", type=Path, default=None, help="决策日志路径（默认取配置 shadow_log_path）")
    parser.add_argument("--cases-path", type=Path, default=None, help="回归库 JSON 路径（默认 eval_data/regression_cases.json）")
    parser.add_argument("--index", type=int, default=-1, help="抽取第几条匹配记录（默认 -1 即最新一条）")
    parser.add_argument("--query", type=str, default=None, help="按关键词筛选要入卷的日志记录")
    parser.add_argument("--description", type=str, default="", help="人工补充反例说明")
    parser.add_argument("--expected-action", type=str, default=None, help="期望动作（如 ignore / reply）")
    parser.add_argument("--must-not", action="append", default=[], help="禁词（可重复传入）")
    parser.add_argument("--must-contain", action="append", default=[], help="必含词（可重复传入）")
    parser.add_argument("--category", type=str, default=None, help="仅运行指定类别，或指定入卷类别")
    args = parser.parse_args(argv)

    settings = load_settings() if args.live or args.add_from_log else Settings(_env_file=None)
    cases_path = args.cases_path or (settings.eval_output_dir / "regression_cases.json")

    if args.add_from_log:
        log_path = args.log_path or settings.shadow_log_path
        case = add_case_from_shadow_log(
            log_path,
            output_path=cases_path,
            index=args.index,
            query=args.query,
            l0_db_path=settings.l0_db_path,
            category=args.category or "live_bad_case",
            description=args.description,
            expected_action=args.expected_action,
            must_not_contain=args.must_not,
            must_contain=args.must_contain,
            self_id=settings.self_id,
            self_name=settings.self_name,
        )
        print(f"已脱敏收录回归考题 `{case.case_id}` → {cases_path}")
        print(f"说明：{case.description} | 窗口消息：{len(case.window_messages)} 条")
        return 0

    cases = load_regression_cases(cases_path, include_seeds=True)
    if args.category:
        cases = [c for c in cases if c.category == args.category]
    summary = asyncio.run(run_regression(cases, live=bool(args.live), settings=settings))
    print(format_regression_report(summary))
    return 0 if summary.failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
