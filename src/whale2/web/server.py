from __future__ import annotations

import ipaddress
import json
import re
import socket
import threading
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

from whale2.desktop.settings_store import get_assets_status, resolve_asset_path
from whale2.eval.stats import compute_stats
from whale2.memory.store import L0Store
from whale2.memory.workspace import MemoryWorkspace
from whale2.runtime.context import GroupContext
from whale2.runtime.group_profile import (
    apply_group_profile_live,
    load_group_profile,
    read_group_profile_payload,
    save_group_profile,
)
from whale2.runtime.storage import WorkspaceSnapshotManager, iter_shadow_log_files
from whale2.runtime.telemetry import build_status_snapshot

CST = timezone(timedelta(hours=8))
_STATIC_DIR = Path(__file__).resolve().parent / "static"
_MAX_BODY_BYTES = 1024 * 1024
_MAX_UPLOAD_BODY_BYTES = 12 * 1024 * 1024
_CORE_MEMORY_FILES = (
    "SOUL.md",
    "GROUP.md",
    "JARGON.md",
    "STYLE_EXAMPLES.md",
    "HABITS.md",
    "HABITS_PENDING.md",
    "FEEDBACK_LOG.md",
)
_CORE_MEMORY_LABELS = {
    "SOUL.md": "人设与性格",
    "GROUP.md": "群聊背景",
    "JARGON.md": "黑话与群梗词典",
    "STYLE_EXAMPLES.md": "真人神回复范例库",
    "HABITS.md": "已生效相处习惯",
    "HABITS_PENDING.md": "待审习惯草稿",
    "FEEDBACK_LOG.md": "原始反馈队列",
}
_MANAGED_SUBDIRS = ("PEOPLE", "DAILY")
_SAFE_FILENAME_RE = re.compile(r"^[a-zA-Z0-9_\-\u4e00-\u9fff]+\.md$")
_SAFE_SNAPSHOT_ID_RE = re.compile(r"^[a-zA-Z0-9_\-]+$")
_PERSON_HEADER_RE = re.compile(r"^#\s*(.+?)\s*[（(][^）)]+[）)]\s*$")


def _extract_person_display_name(file_path: Path) -> str:
    """从 PEOPLE/<qq>.md 首行 `# 昵称（QQ号）` 提取群友真实昵称，便于管理台一眼认人。"""
    try:
        with file_path.open("r", encoding="utf-8", errors="replace") as f:
            first_line = f.readline().strip()
    except OSError:
        return file_path.stem
    if not first_line:
        return file_path.stem
    match = _PERSON_HEADER_RE.match(first_line)
    if match and match.group(1).strip():
        return match.group(1).strip()
    if first_line.startswith("#"):
        cleaned = first_line.lstrip("#").strip()
        if cleaned:
            return cleaned
    return file_path.stem


def validate_memory_rel_path(rel_path: str) -> str:
    """严格白名单校验记忆台相对路径：仅允许 workspace/ 下受管 .md 文件，严防路径穿越。"""
    raw = (rel_path or "").strip()
    if not raw or "\\" in raw or raw.startswith("/") or ":" in raw or "\x00" in raw:
        raise ValueError(f"非法的记忆文件路径：{rel_path!r}")
    parts = raw.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"禁止路径穿越或空路径段：{rel_path!r}")
    if len(parts) == 1:
        if parts[0] not in _CORE_MEMORY_FILES:
            raise ValueError(f"文件不在受管记忆白名单内：{rel_path!r}")
        return parts[0]
    if len(parts) == 2:
        subdir, filename = parts
        if subdir not in _MANAGED_SUBDIRS or not _SAFE_FILENAME_RE.match(filename):
            raise ValueError(f"子目录记忆文件不合法：{rel_path!r}")
        return f"{subdir}/{filename}"
    raise ValueError(f"不支持多级嵌套记忆路径：{rel_path!r}")


def _resolve_memory_path(workspace_root: Path, rel_path: str) -> tuple[str, Path]:
    norm = validate_memory_rel_path(rel_path)
    root_resolved = workspace_root.resolve()
    target = (root_resolved / norm).resolve()
    try:
        target.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError(f"路径越界拒绝访问：{rel_path!r}") from exc
    return norm, target


def _validate_snapshot_id(snapshot_id: str) -> str:
    clean = unquote(snapshot_id or "").strip()
    if not clean or not _SAFE_SNAPSHOT_ID_RE.match(clean):
        raise ValueError(f"非法的快照编号：{snapshot_id!r}")
    return clean


def _parse_keyword_list(raw: object) -> list[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str):
        return [seg.strip() for seg in re.split(r"[,，\n]+", raw) if seg.strip()]
    return []


def validate_loopback_host(host: str) -> str:
    """强制仅允许绑定本机回环地址（127.0.0.1 / localhost / ::1），严禁暴露局域网或公网。"""
    cleaned = (host or "").strip()
    if not cleaned:
        raise ValueError("网页管理台绑定地址不能为空，仅允许本机回环地址（如 127.0.0.1）")
    if cleaned.lower() == "localhost":
        return "127.0.0.1"
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError as exc:
        raise ValueError(
            f"网页管理台仅允许绑定本机回环地址（如 127.0.0.1），拒绝地址：{host!r}"
        ) from exc
    if not ip.is_loopback:
        raise ValueError(
            f"网页管理台严禁绑定非本机回环地址（禁止 0.0.0.0 或局域网/公网 IP）：{host!r}"
        )
    return str(ip)


def _probe_tcp(host: str, port: int, timeout: float = 0.15) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _parse_host_port(url: str, default_host: str, default_port: int) -> tuple[str, int]:
    try:
        parsed = urlparse(url)
        host = parsed.hostname or default_host
        port = parsed.port or default_port
        return host, int(port)
    except Exception:
        return default_host, default_port


def _parse_cst_ts(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    return dt.replace(tzinfo=CST) if dt.tzinfo is None else dt.astimezone(CST)


def build_daily_trend(
    shadow_log_path: Path | str,
    *,
    days: int = 7,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """从按天归档的决策日志计算近 N 天趋势（总决策、reply、wait、ignore、实际发出、查梗、冷场）。"""
    cur = now or datetime.now(tz=CST)
    cur = cur.replace(tzinfo=CST) if cur.tzinfo is None else cur.astimezone(CST)
    window_days = max(1, min(30, int(days)))
    day_keys = [
        (cur.date() - timedelta(days=offset)).isoformat()
        for offset in range(window_days - 1, -1, -1)
    ]
    buckets: dict[str, dict[str, Any]] = {
        d: {
            "date": d,
            "total": 0,
            "reply": 0,
            "wait": 0,
            "ignore": 0,
            "delivered": 0,
            "lookup": 0,
            "cold_chat": 0,
        }
        for d in day_keys
    }
    valid_days = set(day_keys)

    for log_file in iter_shadow_log_files(shadow_log_path):
        try:
            lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            text = line.strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            dt = _parse_cst_ts(obj.get("ts"))
            if dt is None:
                continue
            d_key = dt.strftime("%Y-%m-%d")
            if d_key not in valid_days:
                continue
            row = buckets[d_key]
            row["total"] += 1
            act = str(obj.get("action") or "").lower()
            if act in ("reply", "wait", "ignore"):
                row[act] += 1
            if (
                obj.get("shadow_mode") is False
                and obj.get("muted") is not True
                and obj.get("delivered") is not False
                and not obj.get("blocked_by")
                and bool(obj.get("reply"))
                and obj.get("stale_dropped") is not True
            ):
                row["delivered"] += 1
            if isinstance(obj.get("lookup"), dict):
                row["lookup"] += 1
            if obj.get("cold_chat") is True:
                row["cold_chat"] += 1

    return [buckets[d] for d in day_keys]


def _matches_decision_filter(
    item: dict[str, Any],
    *,
    action: str,
    only_errors: bool,
    query: str,
) -> bool:
    if action:
        if action == "lookup":
            if not isinstance(item.get("lookup"), dict):
                return False
        elif action in ("cold", "cold_chat"):
            if item.get("cold_chat") is not True:
                return False
        elif str(item.get("action") or "").lower() != action:
            return False

    if only_errors:
        reason = str(item.get("reason") or "")
        has_err = bool(item.get("error")) or ("失败" in reason) or ("异常" in reason)
        if not has_err:
            return False

    if query:
        lookup_obj = item.get("lookup")
        lookup_q = str(lookup_obj.get("query") or "") if isinstance(lookup_obj, dict) else ""
        haystack = " ".join(
            [
                str(item.get("latest_input") or ""),
                str(item.get("reply") or ""),
                str(item.get("reason") or ""),
                str(item.get("blocked_by") or ""),
                lookup_q,
            ]
        ).lower()
        if query not in haystack:
            return False
    return True


def query_merged_decisions(
    ctx: GroupContext,
    *,
    action: str = "",
    only_errors: bool = False,
    query: str = "",
    limit: int = 100,
) -> list[dict[str, Any]]:
    """先读内存实时事件环，不足时自动从历史 shadow_log 分片补足并去重，倒序返回。"""
    max_items = max(1, min(300, int(limit)))
    act_norm = (action or "").strip().lower()
    q_norm = (query or "").strip().lower()

    results = ctx.decision_ring.query(
        action=act_norm or None,
        only_errors=only_errors,
        query=q_norm or None,
        limit=max_items,
    )
    if len(results) >= max_items:
        return results

    seen_keys = {
        (
            str(e.get("ts") or ""),
            str(e.get("latest_input") or ""),
            str(e.get("reply") or ""),
            str(e.get("action") or ""),
        )
        for e in results
    }

    log_files = list(reversed(iter_shadow_log_files(ctx.settings.shadow_log_path)))
    for log_file in log_files:
        try:
            lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            text = line.strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if not _matches_decision_filter(
                obj, action=act_norm, only_errors=only_errors, query=q_norm
            ):
                continue
            dedup_key = (
                str(obj.get("ts") or ""),
                str(obj.get("latest_input") or ""),
                str(obj.get("reply") or ""),
                str(obj.get("action") or ""),
            )
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            results.append(obj)
            if len(results) >= max_items:
                return results
    return results


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class LocalWebConsole:
    """
    仅绑定本机回环地址（127.0.0.1）的零依赖轻量网页管理台：
    - 标准库 ThreadingHTTPServer 后台守护线程，不引入 Node.js / FastAPI / uvicorn；
    - 强制校验回环地址，绝不暴露局域网/公网，绝不透出 API Key 或 Cookie 明文；
    - 本票提供只读观测 API（/api/status、/api/stats、/api/decisions）与浅色卡片单页首页。
    """

    def __init__(
        self,
        ctx: GroupContext,
        *,
        extra_contexts: dict[str, GroupContext] | None = None,
        host: str | None = None,
        port: int | None = None,
        enabled: bool | None = None,
        service_probe: Callable[[str, int], bool] | None = None,
        regression_cases_path: Path | None = None,
        app_controller: Any | None = None,
    ) -> None:
        self._ctx = ctx
        self._extra_contexts: dict[str, GroupContext] = dict(extra_contexts or {})
        self._lazy_contexts: dict[str, tuple[GroupContext, L0Store]] = {}
        self.enabled = ctx.settings.web_console_enabled if enabled is None else bool(enabled)
        raw_host = ctx.settings.web_console_host if host is None else host
        self.host = validate_loopback_host(raw_host)
        self.port = int(ctx.settings.web_console_port if port is None else port)
        self._service_probe = service_probe or _probe_tcp
        self._regression_cases_path = regression_cases_path or (
            ctx.settings.eval_output_dir / "regression_cases.json"
        )
        self._app_controller = app_controller
        self._server: _ReusableThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._bound_port: int | None = None

    @property
    def ctx(self) -> GroupContext:
        return getattr(self._app_controller, "embedded_context", None) or self._ctx

    def _all_contexts(self) -> dict[str, GroupContext]:
        primary = self.ctx
        result: dict[str, GroupContext] = {}
        if primary.group_id:
            result[primary.group_id] = primary
        for gid, gctx in self._extra_contexts.items():
            if gid and gid not in result:
                result[gid] = gctx
        live = getattr(self._app_controller, "embedded_contexts", None)
        if isinstance(live, dict):
            for gid, gctx in live.items():
                if gid:
                    result[gid] = gctx
        # 停机或刚在设置页新增副群时，按需懒建只读上下文以便直接编辑副群记忆
        primary_soul = self._ctx.settings.workspace_dir / "SOUL.md"
        for gid in self._ctx.settings.extra_group_id_list:
            if gid in result:
                continue
            cached = self._lazy_contexts.get(gid)
            if cached is None:
                gs = self._ctx.settings.for_group(gid)
                ws = MemoryWorkspace(gs.workspace_dir, shared_soul_path=primary_soul)
                ws.ensure_initialized()
                l0 = L0Store(gs.l0_db_path)
                gctx = GroupContext(gs, l0, workspace=ws)
                self._lazy_contexts[gid] = (gctx, l0)
                cached = (gctx, l0)
            result[gid] = cached[0]
        return result

    def _ctx_for(self, group_id: str | None = None) -> GroupContext:
        gid = (group_id or "").strip()
        if not gid:
            return self.ctx
        return self._all_contexts().get(gid, self.ctx)

    def _workspace(self, group_id: str | None = None) -> MemoryWorkspace:
        target_ctx = self._ctx_for(group_id)
        if target_ctx.workspace is not None:
            return target_ctx.workspace
        return MemoryWorkspace(target_ctx.settings.workspace_dir)

    def _snapshot_manager(self, group_id: str | None = None) -> WorkspaceSnapshotManager:
        target_ctx = self._ctx_for(group_id)
        if target_ctx.snapshots is not None:
            return target_ctx.snapshots
        ws = self._workspace(group_id)
        return WorkspaceSnapshotManager(
            ws.root,
            target_ctx.settings.snapshots_dir,
            max_snapshots=target_ctx.settings.max_snapshots,
        )

    def _list_memory_files(self, group_id: str | None = None) -> list[dict[str, Any]]:
        ws = self._workspace(group_id)
        items: list[dict[str, Any]] = []
        for name in _CORE_MEMORY_FILES:
            p = ws.root / name
            exists = p.is_file()
            inherited = (
                not exists
                and name == "SOUL.md"
                and ws.shared_soul_path is not None
                and ws.shared_soul_path.is_file()
            )
            stat = (
                p.stat()
                if exists
                else (ws.shared_soul_path.stat() if inherited and ws.shared_soul_path else None)
            )
            items.append(
                {
                    "path": name,
                    "display_name": _CORE_MEMORY_LABELS.get(name, name),
                    "subtitle": "SOUL.md（共用人设）" if inherited else name,
                    "group": "core",
                    "exists": exists or inherited,
                    "inherited": inherited,
                    "size": stat.st_size if stat else 0,
                    "updated_at": (
                        datetime.fromtimestamp(stat.st_mtime, tz=CST).isoformat() if stat else ""
                    ),
                }
            )
        if ws.people_dir.is_dir():
            for p in sorted(ws.people_dir.glob("*.md")):
                if p.is_file() and _SAFE_FILENAME_RE.match(p.name):
                    stat = p.stat()
                    nick = _extract_person_display_name(p)
                    items.append(
                        {
                            "path": f"PEOPLE/{p.name}",
                            "display_name": nick,
                            "subtitle": f"QQ {p.stem}",
                            "group": "people",
                            "exists": True,
                            "size": stat.st_size,
                            "updated_at": datetime.fromtimestamp(stat.st_mtime, tz=CST).isoformat(),
                        }
                    )
        if ws.daily_dir.is_dir():
            for p in sorted(ws.daily_dir.glob("*.md"), reverse=True):
                if p.is_file() and _SAFE_FILENAME_RE.match(p.name):
                    stat = p.stat()
                    items.append(
                        {
                            "path": f"DAILY/{p.name}",
                            "display_name": f"{p.stem} 大事记",
                            "subtitle": f"DAILY/{p.name}",
                            "group": "daily",
                            "exists": True,
                            "size": stat.st_size,
                            "updated_at": datetime.fromtimestamp(stat.st_mtime, tz=CST).isoformat(),
                        }
                    )
        return items

    def _read_memory_file(self, rel_path: str, group_id: str | None = None) -> dict[str, Any]:
        ws = self._workspace(group_id)
        norm, target = _resolve_memory_path(ws.root, rel_path)
        if not target.is_file():
            if norm == "SOUL.md" and ws.shared_soul_path is not None and ws.shared_soul_path.is_file():
                return {
                    "path": norm,
                    "exists": False,
                    "inherited": True,
                    "content": ws.soul,
                }
            if norm in _CORE_MEMORY_FILES:
                return {"path": norm, "exists": False, "content": ""}
            raise FileNotFoundError(f"记忆文件不存在：{norm}")
        return {
            "path": norm,
            "exists": True,
            "content": target.read_text(encoding="utf-8", errors="replace"),
        }

    def _save_memory_file(
        self, rel_path: str, content: object, group_id: str | None = None
    ) -> dict[str, Any]:
        ws = self._workspace(group_id)
        norm, target = _resolve_memory_path(ws.root, rel_path)
        if not isinstance(content, str) or not content.strip():
            raise ValueError("保存内容必须为非空文本")
        snap = self._snapshot_manager(group_id).create_snapshot(reason=f"web-edit:{norm}")
        target.parent.mkdir(parents=True, exist_ok=True)
        normalized_text = content.rstrip() + "\n"
        target.write_text(normalized_text, encoding="utf-8")
        return {
            "ok": True,
            "path": norm,
            "snapshot_id": snap.snapshot_id,
            "bytes": len(normalized_text.encode("utf-8")),
        }

    def _list_snapshots_payload(self, group_id: str | None = None) -> dict[str, Any]:
        snaps = self._snapshot_manager(group_id).list_snapshots()
        return {
            "count": len(snaps),
            "items": [
                {
                    "snapshot_id": s.snapshot_id,
                    "created_at": s.created_at,
                    "reason": s.reason,
                    "files": list(s.files),
                    "file_count": len(s.files),
                }
                for s in snaps
            ],
        }

    def _diff_snapshot_payload(self, snapshot_id: str, group_id: str | None = None) -> dict[str, Any]:
        clean_id = _validate_snapshot_id(snapshot_id)
        diffs = self._snapshot_manager(group_id).diff_snapshot(clean_id)
        return {
            "snapshot_id": clean_id,
            "count": len(diffs),
            "diffs": [asdict(d) for d in diffs],
        }

    def _restore_snapshot_payload(
        self, snapshot_id: str, rel_path: str | None, group_id: str | None = None
    ) -> dict[str, Any]:
        clean_id = _validate_snapshot_id(snapshot_id)
        norm_rel: str | None = None
        if rel_path is not None and str(rel_path).strip():
            norm_rel = validate_memory_rel_path(str(rel_path))
        changed = self._snapshot_manager(group_id).restore_snapshot(
            clean_id,
            rel_path=norm_rel,
            backup_before_restore=True,
        )
        return {
            "ok": True,
            "snapshot_id": clean_id,
            "rel_path": norm_rel,
            "changed": changed,
        }

    def _habits_payload(self, group_id: str | None = None) -> dict[str, Any]:
        ws = self._workspace(group_id)
        return {
            "pending": [asdict(item) for item in ws.load_pending_habits()],
            "active": ws.load_habits(),
        }

    def _mark_bad_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
        from whale2.eval.regression import (
            _fetch_l0_context_readonly,
            append_regression_case,
            extract_case_from_log_entry,
        )

        entry = payload.get("entry")
        if not isinstance(entry, dict):
            raise ValueError("缺少合法的决策记录 entry 对象")
        description = str(payload.get("description") or "").strip()
        category = str(payload.get("category") or "live_bad_case").strip() or "live_bad_case"
        expected_raw = payload.get("expected_action")
        expected_action: str | list[str] | None = None
        if isinstance(expected_raw, list):
            expected_action = [str(x).strip() for x in expected_raw if str(x).strip()] or None
        elif isinstance(expected_raw, str) and expected_raw.strip():
            expected_action = expected_raw.strip()
        must_not = _parse_keyword_list(payload.get("must_not_contain"))
        must_contain = _parse_keyword_list(payload.get("must_contain"))
        record_feedback = bool(payload.get("record_feedback", False))
        group_id = str(payload.get("group") or "").strip() or None
        target_ctx = self._ctx_for(group_id)

        context_msgs = None
        l0_path = target_ctx.settings.l0_db_path
        if l0_path.is_file() and entry.get("ts"):
            try:
                ts_ms = int(datetime.fromisoformat(str(entry["ts"])).timestamp() * 1000)
                fetched = _fetch_l0_context_readonly(l0_path, before_ts_ms=ts_ms, limit=8)
                if fetched:
                    context_msgs = fetched
            except ValueError:
                pass

        case = extract_case_from_log_entry(
            entry,
            context_messages=context_msgs,
            category=category,
            description=description,
            expected_action=expected_action,
            must_not_contain=must_not,
            must_contain=must_contain,
            self_id=target_ctx.self_id,
            self_name=target_ctx.self_name,
        )
        saved_path = append_regression_case(case, cases_path=self._regression_cases_path)

        feedback_recorded = False
        if record_feedback:
            ws = self._workspace(group_id)
            fb_text = description or f"线上反例复盘（期望动作：{expected_action or '更自然克制'}）"
            ts_label = datetime.now(tz=CST).strftime("%Y-%m-%d %H:%M")
            ws.append_feedback(
                ts_label=ts_label,
                speaker="主人(网页标反例)",
                feedback_text=fb_text,
                self_reply=str(entry.get("reply") or ""),
            )
            feedback_recorded = True

        return {
            "ok": True,
            "case_id": case.case_id,
            "cases_path": str(saved_path),
            "case": case.model_dump(),
            "feedback_recorded": feedback_recorded,
        }

    @property
    def is_running(self) -> bool:
        return self._server is not None and self._thread is not None and self._thread.is_alive()

    @property
    def bound_port(self) -> int | None:
        return self._bound_port

    @property
    def url(self) -> str:
        port = self._bound_port if self._bound_port is not None else self.port
        return f"http://{self.host}:{port}"

    def _groups_meta_list(self, all_ctxs: dict[str, GroupContext]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for gid, gctx in all_ctxs.items():
            snap = build_status_snapshot(gctx)
            ws_dir = gctx.workspace.root if gctx.workspace is not None else gctx.settings.workspace_dir
            overrides = load_group_profile(ws_dir)
            alias = str(overrides.get("alias") or gctx.group_alias or "").strip()
            gctx.group_alias = alias
            items.append(
                {
                    "group_id": gid,
                    "alias": alias,
                    "display_name": f"{alias} ({gid})" if alias else f"群 {gid}",
                    "shadow_mode": bool(snap.shadow_mode),
                    "muted": bool(snap.muted),
                    "sent_today": int(snap.quotas.get("sent_today", 0)),
                    "proactive_hour_used": int(snap.quotas.get("proactive_hour_used", 0)),
                    "proactive_hour_limit": int(snap.quotas.get("proactive_hour_limit", 0)),
                    "pending_habits_count": int(snap.memory.get("pending_habits_count", 0)),
                    "people_count": int(snap.memory.get("people_count", 0)),
                    "has_overrides": bool({k: v for k, v in overrides.items() if k != "alias"}),
                }
            )
        return items

    def _get_group_profile_payload(self, group_id: str | None = None) -> dict[str, Any]:
        target_ctx = self._ctx_for(group_id)
        ws_dir = (
            target_ctx.workspace.root
            if target_ctx.workspace is not None
            else target_ctx.settings.workspace_dir
        )
        global_settings = (
            self._app_controller.settings
            if self._app_controller is not None and hasattr(self._app_controller, "settings")
            else self._ctx.settings
        )
        data = read_group_profile_payload(global_settings, ws_dir, group_id=target_ctx.group_id)
        data["group_id"] = target_ctx.group_id
        data["muted"] = bool(target_ctx.muted)
        return data

    def _save_group_profile_payload(self, body: dict[str, Any], group_id: str | None = None) -> dict[str, Any]:
        gid = str(body.get("group") or "").strip() or group_id
        target_ctx = self._ctx_for(gid)
        ws_dir = (
            target_ctx.workspace.root
            if target_ctx.workspace is not None
            else target_ctx.settings.workspace_dir
        )
        overrides_in = body.get("overrides") if isinstance(body.get("overrides"), dict) else body
        replace = bool(body.get("replace", False))
        saved = save_group_profile(ws_dir, overrides_in, merge=not replace)
        global_settings = (
            self._app_controller.settings
            if self._app_controller is not None and hasattr(self._app_controller, "settings")
            else self._ctx.settings
        )
        apply_group_profile_live(target_ctx, global_settings, saved)
        out = self._get_group_profile_payload(target_ctx.group_id)
        out["ok"] = True
        return out

    def _set_group_mode(self, body: dict[str, Any], group_id: str | None = None) -> dict[str, Any]:
        if "shadow_mode" not in body:
            raise ValueError("缺少 shadow_mode 参数")
        gid = str(body.get("group") or "").strip() or group_id
        target_ctx = self._ctx_for(gid)
        ws_dir = (
            target_ctx.workspace.root
            if target_ctx.workspace is not None
            else target_ctx.settings.workspace_dir
        )
        val = body["shadow_mode"]
        saved = save_group_profile(ws_dir, {"shadow_mode": None if val is None else bool(val)}, merge=True)
        global_settings = (
            self._app_controller.settings
            if self._app_controller is not None and hasattr(self._app_controller, "settings")
            else self._ctx.settings
        )
        apply_group_profile_live(target_ctx, global_settings, saved)
        return {
            "ok": True,
            "group_id": target_ctx.group_id,
            "shadow_mode": bool(target_ctx.settings.shadow_mode),
        }

    def _set_group_mute(self, body: dict[str, Any], group_id: str | None = None) -> dict[str, Any]:
        if "muted" not in body:
            raise ValueError("缺少 muted 布尔参数")
        gid = str(body.get("group") or "").strip() or group_id
        target_ctx = self._ctx_for(gid)
        target_ctx.muted = bool(body["muted"])
        return {
            "ok": True,
            "group_id": target_ctx.group_id,
            "muted": bool(target_ctx.muted),
        }

    def _build_status_payload(self, group_id: str | None = None) -> dict[str, Any]:
        ctrl = self._app_controller
        if ctrl is not None:
            q_suffix = f"?group={group_id}" if group_id else ""
            proxied = ctrl.proxy_runtime_json(f"/api/status{q_suffix}")
            if isinstance(proxied, dict):
                proxied["console_url"] = self.url
                return proxied
            if "shadow_mode" not in load_group_profile(self._ctx.settings.workspace_dir):
                self._ctx.settings.shadow_mode = bool(ctrl.get_shadow_mode())
        all_ctxs = self._all_contexts()
        ctx = all_ctxs.get((group_id or "").strip(), self.ctx)
        snap = build_status_snapshot(ctx).to_dict()
        llbot_host, llbot_port = _parse_host_port(ctx.settings.onebot_ws_url, "127.0.0.1", 3001)
        magpie_host, magpie_port = _parse_host_port(ctx.settings.llm_base_url, "127.0.0.1", 3425)
        local_llm = magpie_host.lower() in {"localhost", "127.0.0.1", "::1"}
        llbot_port_ok = bool(self._service_probe(llbot_host, llbot_port))
        qq_online = snap.get("health", {}).get("qq_online")
        snap["services"] = {
            "llbot": {
                "ok": llbot_port_ok and (qq_online is not False),
                "port_ok": llbot_port_ok,
                "qq_online": qq_online,
                "target": f"{llbot_host}:{llbot_port}",
            },
            "magpie": {
                "local": local_llm,
                "ok": bool(self._service_probe(magpie_host, magpie_port)) if local_llm else snap["health"]["llm_ok"],
                "target": f"{magpie_host}:{magpie_port}" if local_llm else magpie_host,
            },
        }
        snap["console_url"] = self.url
        snap["groups"] = list(all_ctxs.keys())
        snap["groups_meta"] = self._groups_meta_list(all_ctxs)
        snap["active_group"] = ctx.group_id
        snap["group_alias"] = ctx.group_alias
        snap["assets"] = get_assets_status(self._workspace().root)
        return snap

    def _build_stats_payload(self, days: int, group_id: str | None = None) -> dict[str, Any]:
        window_days = max(1, min(30, int(days)))
        target_ctx = self._ctx_for(group_id)
        ws_dir = (
            target_ctx.workspace.root
            if target_ctx.workspace is not None
            else target_ctx.settings.workspace_dir
        )
        summary = compute_stats(
            target_ctx.settings.shadow_log_path,
            target_ctx.settings.l0_db_path,
            ws_dir,
            days=window_days,
        )
        summary["daily_trend"] = build_daily_trend(
            target_ctx.settings.shadow_log_path,
            days=window_days,
        )
        return summary

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        console = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                # 避免每次轮询把终端日志刷屏
                return

            def _send_bytes(
                self,
                status: int,
                body: bytes,
                content_type: str,
            ) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)

            def _send_json(self, status: int, payload: object) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self._send_bytes(status, raw, "application/json; charset=utf-8")

            def _read_json_body(self, *, max_bytes: int = _MAX_BODY_BYTES) -> dict[str, Any]:
                length_raw = self.headers.get("Content-Length") or "0"
                try:
                    length = int(length_raw)
                except ValueError as exc:
                    raise ValueError("无效的 Content-Length") from exc
                if length < 0 or length > max_bytes:
                    raise ValueError("请求体过大或非法")
                if length == 0:
                    return {}
                raw = self.rfile.read(length)
                try:
                    data = json.loads(raw.decode("utf-8"))
                except Exception as exc:
                    raise ValueError("请求体必须为合法 UTF-8 JSON") from exc
                if not isinstance(data, dict):
                    raise ValueError("请求体 JSON 顶层必须为对象")
                return data

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                path = parsed.path or "/"
                qs = parse_qs(parsed.query)

                try:
                    if path in ("/", "/index.html"):
                        html_file = _STATIC_DIR / "index.html"
                        body = html_file.read_bytes()
                        self._send_bytes(HTTPStatus.OK, body, "text/html; charset=utf-8")
                        return

                    if path == "/favicon.ico":
                        ico_file = resolve_asset_path(console._workspace().root, "icon")
                        if ico_file is not None and ico_file.is_file():
                            self._send_bytes(HTTPStatus.OK, ico_file.read_bytes(), "image/x-icon")
                            return
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                        return

                    if path == "/whale_avatar.png":
                        avatar_file = resolve_asset_path(console._workspace().root, "avatar")
                        if avatar_file is not None and avatar_file.is_file():
                            self._send_bytes(HTTPStatus.OK, avatar_file.read_bytes(), "image/png")
                            return
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                        return

                    if path == "/whale_mascot.png":
                        mascot_file = resolve_asset_path(console._workspace().root, "mascot")
                        if mascot_file is not None and mascot_file.is_file():
                            self._send_bytes(HTTPStatus.OK, mascot_file.read_bytes(), "image/png")
                            return
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                        return

                    if path == "/api/app/state":
                        ctrl = console._app_controller
                        if ctrl is None:
                            self._send_json(HTTPStatus.OK, {"desktop_mode": False})
                            return
                        self._send_json(HTTPStatus.OK, ctrl.get_state())
                        return

                    if path == "/api/app/settings":
                        ctrl = console._app_controller
                        if ctrl is None:
                            self._send_json(
                                HTTPStatus.BAD_REQUEST,
                                {"error": "desktop_disabled", "detail": "当前非一体化桌面宿主模式"},
                            )
                            return
                        self._send_json(HTTPStatus.OK, ctrl.get_settings_payload())
                        return

                    if path == "/api/app/qq-groups":
                        ctrl = console._app_controller
                        if ctrl is None or not hasattr(ctrl, "get_qq_groups"):
                            self._send_json(HTTPStatus.OK, {"ok": True, "available": False, "items": []})
                            return
                        self._send_json(HTTPStatus.OK, ctrl.get_qq_groups())
                        return

                    if path == "/api/app/qq-login":
                        ctrl = console._app_controller
                        if ctrl is None:
                            self._send_json(
                                HTTPStatus.BAD_REQUEST,
                                {"error": "desktop_disabled", "detail": "当前非一体化桌面宿主模式"},
                            )
                            return
                        raw_qr = (qs.get("qr") or ["1"])[0].strip().lower()
                        include_qr = raw_qr not in ("0", "false", "no", "off")
                        self._send_json(HTTPStatus.OK, ctrl.get_qq_login_state(include_qr=include_qr))
                        return

                    if path == "/api/app/logs":
                        ctrl = console._app_controller
                        if ctrl is None:
                            self._send_json(HTTPStatus.OK, {"next_seq": 0, "count": 0, "items": []})
                            return
                        try:
                            since = int((qs.get("since") or ["0"])[0])
                        except ValueError:
                            since = 0
                        try:
                            limit = int((qs.get("limit") or ["250"])[0])
                        except ValueError:
                            limit = 250
                        self._send_json(HTTPStatus.OK, ctrl.get_logs(since=since, limit=limit))
                        return

                    group_q = (qs.get("group") or [""])[0].strip() or None

                    if path == "/api/groups":
                        self._send_json(
                            HTTPStatus.OK,
                            {"items": console._groups_meta_list(console._all_contexts())},
                        )
                        return

                    if path == "/api/group/members":
                        ctrl = console._app_controller
                        gid = group_q or console._ctx_for(None).group_id
                        if ctrl is None or not hasattr(ctrl, "get_group_members"):
                            self._send_json(HTTPStatus.OK, {"ok": True, "available": False, "items": []})
                            return
                        self._send_json(HTTPStatus.OK, ctrl.get_group_members(gid))
                        return

                    if path == "/api/group/profile":
                        self._send_json(HTTPStatus.OK, console._get_group_profile_payload(group_q))
                        return

                    if path == "/api/status":
                        self._send_json(HTTPStatus.OK, console._build_status_payload(group_q))
                        return

                    if path == "/api/stats":
                        raw_days = (qs.get("days") or ["7"])[0]
                        try:
                            days = int(raw_days)
                        except ValueError:
                            days = 7
                        self._send_json(HTTPStatus.OK, console._build_stats_payload(days, group_q))
                        return

                    if path == "/api/decisions":
                        ctrl = console._app_controller
                        if ctrl is not None:
                            proxied = ctrl.proxy_runtime_json(self.path)
                            if isinstance(proxied, dict) and isinstance(proxied.get("items"), list):
                                self._send_json(HTTPStatus.OK, proxied)
                                return
                        action = (qs.get("action") or [""])[0]
                        query = (qs.get("q") or [""])[0]
                        only_errors_raw = (qs.get("only_errors") or [""])[0].strip().lower()
                        only_errors = only_errors_raw in ("1", "true", "yes", "on")
                        raw_limit = (qs.get("limit") or ["100"])[0]
                        try:
                            limit = int(raw_limit)
                        except ValueError:
                            limit = 100
                        items = query_merged_decisions(
                            console._ctx_for(group_q),
                            action=action,
                            only_errors=only_errors,
                            query=query,
                            limit=limit,
                        )
                        self._send_json(
                            HTTPStatus.OK,
                            {"count": len(items), "items": items},
                        )
                        return

                    if path == "/api/memory/files":
                        files = console._list_memory_files(group_q)
                        self._send_json(HTTPStatus.OK, {"count": len(files), "items": files})
                        return

                    if path == "/api/group/members":
                        ctrl = console._app_controller
                        gid = group_q or console._ctx_for(None).group_id
                        if ctrl is None or not hasattr(ctrl, "get_group_members"):
                            self._send_json(HTTPStatus.OK, {"ok": True, "available": False, "items": []})
                            return
                        self._send_json(HTTPStatus.OK, ctrl.get_group_members(gid))
                        return

                    if path == "/api/group/profile":
                        body = self._read_json_body()
                        self._send_json(HTTPStatus.OK, console._save_group_profile_payload(body, group_q))
                        return
                    if path == "/api/memory/file":
                        rel = (qs.get("path") or [""])[0]
                        self._send_json(HTTPStatus.OK, console._read_memory_file(rel, group_q))
                        return

                    if path == "/api/snapshots":
                        self._send_json(HTTPStatus.OK, console._list_snapshots_payload(group_q))
                        return

                    if path.startswith("/api/snapshots/") and path.endswith("/diff"):
                        snap_id = path[len("/api/snapshots/") : -len("/diff")]
                        self._send_json(HTTPStatus.OK, console._diff_snapshot_payload(snap_id, group_q))
                        return

                    if path == "/api/habits/pending":
                        self._send_json(HTTPStatus.OK, console._habits_payload(group_q))
                        return

                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found", "path": path})
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "bad_request", "detail": str(exc)})
                except FileNotFoundError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found", "detail": str(exc)})
                except Exception as exc:
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": "internal_error", "detail": str(exc)},
                    )

            def do_PUT(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                path = parsed.path or "/"
                qs = parse_qs(parsed.query)
                group_q = (qs.get("group") or [""])[0].strip() or None
                try:
                    if path == "/api/group/members":
                        ctrl = console._app_controller
                        gid = group_q or console._ctx_for(None).group_id
                        if ctrl is None or not hasattr(ctrl, "get_group_members"):
                            self._send_json(HTTPStatus.OK, {"ok": True, "available": False, "items": []})
                            return
                        self._send_json(HTTPStatus.OK, ctrl.get_group_members(gid))
                        return

                    if path == "/api/group/profile":
                        body = self._read_json_body()
                        self._send_json(HTTPStatus.OK, console._save_group_profile_payload(body, group_q))
                        return
                    if path == "/api/memory/file":
                        body = self._read_json_body()
                        rel = str(body.get("path") or "")
                        gid = str(body.get("group") or "").strip() or group_q
                        result = console._save_memory_file(rel, body.get("content"), gid)
                        self._send_json(HTTPStatus.OK, result)
                        return
                    if path == "/api/app/settings":
                        ctrl = console._app_controller
                        if ctrl is None:
                            self._send_json(
                                HTTPStatus.BAD_REQUEST,
                                {"error": "desktop_disabled", "detail": "当前非一体化桌面宿主模式"},
                            )
                            return
                        body = self._read_json_body()
                        self._send_json(HTTPStatus.OK, ctrl.update_settings(body))
                        return
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found", "path": path})
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "bad_request", "detail": str(exc)})
                except Exception as exc:
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": "internal_error", "detail": str(exc)},
                    )

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                path = parsed.path or "/"
                qs = parse_qs(parsed.query)
                group_q = (qs.get("group") or [""])[0].strip() or None
                try:
                    if path.startswith("/api/snapshots/") and path.endswith("/restore"):
                        snap_id = path[len("/api/snapshots/") : -len("/restore")]
                        body = self._read_json_body()
                        rel = body.get("rel_path")
                        gid = str(body.get("group") or "").strip() or group_q
                        self._send_json(
                            HTTPStatus.OK,
                            console._restore_snapshot_payload(
                                snap_id, str(rel) if rel is not None else None, gid
                            ),
                        )
                        return

                    if path.startswith("/api/habits/pending/") and path.endswith("/approve"):
                        habit_id = unquote(path[len("/api/habits/pending/") : -len("/approve")]).strip()
                        ws = console._workspace(group_q)
                        approved = ws.approve_pending_habit(habit_id)
                        if approved is None:
                            self._send_json(
                                HTTPStatus.NOT_FOUND,
                                {"error": "not_found", "detail": f"待审习惯不存在：{habit_id}"},
                            )
                            return
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "ok": True,
                                "approved": asdict(approved),
                                "active": ws.load_habits(),
                            },
                        )
                        return

                    if path.startswith("/api/habits/pending/") and path.endswith("/reject"):
                        habit_id = unquote(path[len("/api/habits/pending/") : -len("/reject")]).strip()
                        ws = console._workspace(group_q)
                        rejected = ws.reject_pending_habit(habit_id)
                        if rejected is None:
                            self._send_json(
                                HTTPStatus.NOT_FOUND,
                                {"error": "not_found", "detail": f"待审习惯不存在：{habit_id}"},
                            )
                            return
                        self._send_json(
                            HTTPStatus.OK,
                            {"ok": True, "rejected": asdict(rejected)},
                        )
                        return

                    if path == "/api/habits/manual":
                        body = self._read_json_body()
                        rule = str(body.get("rule") or "").strip()
                        gid = str(body.get("group") or "").strip() or group_q
                        if not rule:
                            raise ValueError("习惯内容不能为空")
                        ws = console._workspace(gid)
                        added = ws.add_manual_habit(rule)
                        self._send_json(
                            HTTPStatus.OK,
                            {"ok": True, "added": added, "active": ws.load_habits()},
                        )
                        return

                    if path == "/api/group/mode":
                        body = self._read_json_body()
                        self._send_json(HTTPStatus.OK, console._set_group_mode(body, group_q))
                        return

                    if path == "/api/group/mute":
                        body = self._read_json_body()
                        self._send_json(HTTPStatus.OK, console._set_group_mute(body, group_q))
                        return

                    if path == "/api/decisions/mark-bad":
                        body = self._read_json_body()
                        if group_q and "group" not in body:
                            body["group"] = group_q
                        self._send_json(HTTPStatus.OK, console._mark_bad_decision(body))
                        return

                    if path.startswith("/api/app/"):
                        ctrl = console._app_controller
                        if ctrl is None:
                            self._send_json(
                                HTTPStatus.BAD_REQUEST,
                                {"error": "desktop_disabled", "detail": "当前非一体化桌面宿主模式"},
                            )
                            return
                        if path == "/api/app/start":
                            body = self._read_json_body()
                            launch_deps = bool(body.get("launch_deps", True))
                            self._send_json(
                                HTTPStatus.OK,
                                ctrl.start_bootstrap_async(launch_deps=launch_deps),
                            )
                            return
                        if path == "/api/app/stop":
                            self._send_json(HTTPStatus.OK, ctrl.stop_whale())
                            return
                        if path == "/api/app/restart":
                            self._send_json(HTTPStatus.OK, ctrl.restart_whale())
                            return
                        if path == "/api/app/reload":
                            self._send_json(HTTPStatus.OK, ctrl.request_reload_process())
                            return
                        if path == "/api/app/mode":
                            body = self._read_json_body()
                            if "shadow_mode" not in body:
                                raise ValueError("缺少 shadow_mode 布尔参数")
                            self._send_json(
                                HTTPStatus.OK,
                                ctrl.set_shadow_mode(
                                    bool(body["shadow_mode"]),
                                    restart_if_running=bool(body.get("restart_if_running", False)),
                                ),
                            )
                            return
                        if path == "/api/app/logs/clear":
                            self._send_json(HTTPStatus.OK, ctrl.clear_logs())
                            return
                        if path == "/api/app/groups/add":
                            body = self._read_json_body()
                            self._send_json(
                                HTTPStatus.OK,
                                ctrl.add_managed_group(
                                    str(body.get("group_id") or ""),
                                    alias=str(body.get("alias") or ""),
                                    restart_if_running=bool(body.get("restart_if_running", False)),
                                ),
                            )
                            return
                        if path == "/api/app/groups/remove":
                            body = self._read_json_body()
                            self._send_json(
                                HTTPStatus.OK,
                                ctrl.remove_managed_group(
                                    str(body.get("group_id") or ""),
                                    restart_if_running=bool(body.get("restart_if_running", False)),
                                ),
                            )
                            return
                        if path == "/api/app/open-folder":
                            body = self._read_json_body()
                            gid = str(body.get("group") or "").strip() or group_q
                            self._send_json(HTTPStatus.OK, ctrl.open_memory_folder(group_id=gid))
                            return
                        if path == "/api/app/restart-llbot":
                            self._send_json(HTTPStatus.OK, ctrl.restart_managed_llbot())
                            return
                        if path == "/api/app/open-llbot":
                            self._send_json(HTTPStatus.OK, ctrl.open_llbot())
                            return
                        if path == "/api/app/qq-login/quick":
                            body = self._read_json_body()
                            uin = str(body.get("uin") or "").strip()
                            self._send_json(HTTPStatus.OK, ctrl.qq_quick_login(uin))
                            return
                        if path == "/api/app/qq-login/refresh-qr":
                            self._send_json(HTTPStatus.OK, ctrl.qq_refresh_qr())
                            return
                        if path == "/api/app/qq-login/logout":
                            self._send_json(HTTPStatus.OK, ctrl.qq_logout())
                            return
                        if path == "/api/app/assets":
                            body = self._read_json_body(max_bytes=_MAX_UPLOAD_BODY_BYTES)
                            kind = str(body.get("kind") or "").strip().lower()
                            data_b64 = str(body.get("data") or "")
                            self._send_json(HTTPStatus.OK, ctrl.upload_asset(kind, data_b64))
                            return
                        if path == "/api/app/assets/reset":
                            body = self._read_json_body()
                            kind = str(body.get("kind") or "").strip().lower()
                            self._send_json(HTTPStatus.OK, ctrl.reset_asset(kind))
                            return
                        if path == "/api/app/shortcuts":
                            self._send_json(HTTPStatus.OK, ctrl.refresh_shortcuts())
                            return
                        if path == "/api/app/shutdown":
                            self._send_json(HTTPStatus.OK, ctrl.request_shutdown())
                            return

                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found", "path": path})
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "bad_request", "detail": str(exc)})
                except FileNotFoundError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found", "detail": str(exc)})
                except Exception as exc:
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": "internal_error", "detail": str(exc)},
                    )

        return _Handler

    def start(self) -> bool:
        """启动本机 HTTP 监听；未启用时直接返回 False 且零端口监听。"""
        if not self.enabled:
            return False
        if self.is_running:
            return True
        safe_host = validate_loopback_host(self.host)
        server = _ReusableThreadingHTTPServer((safe_host, self.port), self._make_handler())
        self._server = server
        self._bound_port = int(server.server_address[1])
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="whale2-web-console",
            daemon=True,
        )
        thread.start()
        self._thread = thread
        return True

    def start_safe(self) -> bool:
        """运行期容错启动：成功打印本机地址；端口冲突时打告警但不拖崩主进程。"""
        try:
            if self.start():
                print(f"[whale2] 本机观测管理台已就绪：{self.url}", flush=True)
                return True
        except OSError as exc:
            print(f"[whale2] 本机管理台启动失败（不影响聊天主循环）: {exc!r}", flush=True)
        return False

    def stop(self) -> None:
        """幂等停止本机管理台并立刻释放端口。"""
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        self._bound_port = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        for _gctx, l0 in list(self._lazy_contexts.values()):
            try:
                l0.close()
            except Exception:
                pass
        self._lazy_contexts.clear()

    async def aclose(self) -> None:
        self.stop()
