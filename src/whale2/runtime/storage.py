from __future__ import annotations

import difflib
import json
import re
import shutil
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

CST = timezone(timedelta(hours=8))

_ARCHIVE_LOG_RE = re.compile(r"^shadow-(\d{4}-\d{2}-\d{2})\.jsonl$")
_ROOT_MANAGED_FILES = (
    "SOUL.md",
    "GROUP.md",
    "JARGON.md",
    "STYLE_EXAMPLES.md",
    "HABITS.md",
    "HABITS_PENDING.md",
    "FEEDBACK_LOG.md",
)
_SUBDIR_MANAGED_DIRS = ("PEOPLE", "DAILY")


def _to_cst(moment: datetime) -> datetime:
    return moment.replace(tzinfo=CST) if moment.tzinfo is None else moment.astimezone(CST)


def _extract_day_from_log_file(path: Path) -> str | None:
    """尝试从现有 shadow_log.jsonl 的最后一条有效记录读取北京时间日期，失败则退回文件修改时间。"""
    if not path.exists():
        return None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    for line in reversed(lines):
        text = line.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            continue
        ts_raw = obj.get("ts") if isinstance(obj, dict) else None
        if isinstance(ts_raw, str) and len(ts_raw) >= 10:
            try:
                parsed = datetime.fromisoformat(ts_raw)
                return _to_cst(parsed).strftime("%Y-%m-%d")
            except ValueError:
                pass
    try:
        mtime = path.stat().st_mtime
        return datetime.fromtimestamp(mtime, tz=CST).strftime("%Y-%m-%d")
    except OSError:
        return None


def iter_shadow_log_files(
    base_path: Path | str,
    *,
    archive_dir: Path | str | None = None,
) -> list[Path]:
    """按日期升序返回所有决策日志文件（历史按天归档分片 + 当前活跃 shadow_log.jsonl）。"""
    base = Path(base_path)
    arch = Path(archive_dir) if archive_dir is not None else (base.parent / "logs")
    files: list[Path] = []
    if arch.is_dir():
        dated: list[tuple[str, Path]] = []
        for p in arch.iterdir():
            if not p.is_file():
                continue
            m = _ARCHIVE_LOG_RE.match(p.name)
            if m:
                dated.append((m.group(1), p))
        dated.sort(key=lambda item: item[0])
        files.extend(p for _, p in dated)
    if base.is_file() and base not in files:
        files.append(base)
    return files


class DailyShadowLogWriter:
    """
    按北京时间日期自动轮转的决策日志写入器：
    - 当天始终写入 base_path（默认 data/shadow_log.jsonl），完全兼容现有脚本与单测；
    - 跨自然日写入新记录前，自动将昨日的 base_path 归档至 archive_dir/shadow-YYYY-MM-DD.jsonl；
    - 自动清理超过 keep_days 天的旧归档分片。
    """

    def __init__(
        self,
        base_path: Path | str,
        *,
        archive_dir: Path | str | None = None,
        keep_days: int = 30,
    ) -> None:
        self.base_path = Path(base_path)
        self.archive_dir = (
            Path(archive_dir) if archive_dir is not None else (self.base_path.parent / "logs")
        )
        self.keep_days = max(1, int(keep_days))

    def _entry_day(self, payload: dict[str, object], now: datetime | None = None) -> str:
        ts_raw = payload.get("ts")
        if isinstance(ts_raw, str) and ts_raw.strip():
            try:
                return _to_cst(datetime.fromisoformat(ts_raw.strip())).strftime("%Y-%m-%d")
            except ValueError:
                pass
        cur = _to_cst(now) if now is not None else datetime.now(tz=CST)
        return cur.strftime("%Y-%m-%d")

    def rotate_if_needed(self, current_day: str) -> Path | None:
        """若当前活跃文件属于过去某一天，将其归档到 archive_dir 并清空当前文件。"""
        if not self.base_path.exists():
            return None
        try:
            if self.base_path.stat().st_size == 0:
                return None
        except OSError:
            return None

        existing_day = _extract_day_from_log_file(self.base_path)
        if not existing_day or existing_day >= current_day:
            return None

        self.archive_dir.mkdir(parents=True, exist_ok=True)
        target = self.archive_dir / f"shadow-{existing_day}.jsonl"
        content = self.base_path.read_text(encoding="utf-8", errors="replace")
        if content and not content.endswith("\n"):
            content += "\n"
        with target.open("a", encoding="utf-8") as f:
            f.write(content)
        self.base_path.unlink(missing_ok=True)
        return target

    def cleanup_old_archives(self, now: datetime | None = None) -> int:
        """清理超过 keep_days 天的历史按天归档文件，返回删除数量。"""
        if not self.archive_dir.is_dir():
            return 0
        cur = _to_cst(now) if now is not None else datetime.now(tz=CST)
        cutoff_day = (cur.date() - timedelta(days=self.keep_days)).isoformat()
        removed = 0
        for p in list(self.archive_dir.iterdir()):
            if not p.is_file():
                continue
            m = _ARCHIVE_LOG_RE.match(p.name)
            if not m:
                continue
            if m.group(1) < cutoff_day:
                try:
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
        return removed

    def append(self, payload: dict[str, object], *, now: datetime | None = None) -> None:
        day_str = self._entry_day(payload, now=now)
        rotated = self.rotate_if_needed(day_str)
        if rotated is not None:
            ref_now = _to_cst(now) if now is not None else datetime.fromisoformat(f"{day_str}T12:00:00+08:00")
            self.cleanup_old_archives(now=ref_now)
        self.base_path.parent.mkdir(parents=True, exist_ok=True)
        with self.base_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False) + "\n")


def cleanup_old_tts_files(
    tts_dir: Path | str,
    *,
    keep_days: int = 7,
    now: float | None = None,
) -> int:
    """清理 data/tts/ 下超过 keep_days 天的语音缓存文件（*.wav / *.mp3），返回删除数量。"""
    root = Path(tts_dir)
    if not root.is_dir():
        return 0
    cur_ts = now if now is not None else time.time()
    expire_before = cur_ts - max(1, int(keep_days)) * 86400.0
    removed = 0
    for pattern in ("*.wav", "*.mp3"):
        for p in root.glob(pattern):
            if not p.is_file():
                continue
            try:
                if p.stat().st_mtime < expire_before:
                    p.unlink()
                    removed += 1
            except OSError:
                pass
    return removed


@dataclass(frozen=True)
class SnapshotInfo:
    snapshot_id: str
    created_at: str
    reason: str
    files: tuple[str, ...]


@dataclass(frozen=True)
class FileDiff:
    rel_path: str
    status: str  # "modified" | "added" | "deleted"
    diff_text: str


class WorkspaceSnapshotManager:
    """
    workspace/ 文本记忆快照与一键回滚管理器：
    - 仅快照轻量的 Markdown 文本记忆（不碰表情包图片与几十 MB SQLite 库）；
    - 每次睡眠整理前自动打点，超过 max_snapshots 自动淘汰最旧快照；
    - 支持对比任意快照与当前记忆台的 unified diff，以及单文件/整批回滚。
    """

    def __init__(
        self,
        workspace_dir: Path | str,
        snapshots_dir: Path | str,
        *,
        max_snapshots: int = 30,
    ) -> None:
        self.workspace_dir = Path(workspace_dir)
        self.snapshots_dir = Path(snapshots_dir)
        self.max_snapshots = max(1, int(max_snapshots))

    def _collect_managed_files(self, base: Path) -> dict[str, Path]:
        result: dict[str, Path] = {}
        for name in _ROOT_MANAGED_FILES:
            p = base / name
            if p.is_file():
                result[name] = p
        for sub in _SUBDIR_MANAGED_DIRS:
            sub_dir = base / sub
            if sub_dir.is_dir():
                for p in sorted(sub_dir.glob("*.md")):
                    if p.is_file():
                        result[f"{sub}/{p.name}"] = p
        return result

    @staticmethod
    def _validate_rel_path(rel_path: str) -> str:
        norm = rel_path.replace("\\", "/").strip("/")
        if not norm or ".." in norm.split("/") or not norm.endswith(".md"):
            raise ValueError(f"非法的记忆文件相对路径：{rel_path!r}")
        parts = norm.split("/")
        if len(parts) == 1 and parts[0] in _ROOT_MANAGED_FILES:
            return norm
        if len(parts) == 2 and parts[0] in _SUBDIR_MANAGED_DIRS:
            return norm
        raise ValueError(f"不在受管记忆台范围内的路径：{rel_path!r}")

    def create_snapshot(
        self,
        reason: str = "sleep",
        *,
        now: datetime | None = None,
    ) -> SnapshotInfo:
        cur = _to_cst(now) if now is not None else datetime.now(tz=CST)
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)
        base_id = cur.strftime("%Y%m%d-%H%M%S")
        snap_id = base_id
        suffix = 1
        while (self.snapshots_dir / snap_id).exists():
            snap_id = f"{base_id}-{suffix:02d}"
            suffix += 1

        snap_root = self.snapshots_dir / snap_id
        snap_root.mkdir(parents=True, exist_ok=True)
        managed = self._collect_managed_files(self.workspace_dir)
        saved_rel_paths: list[str] = []
        for rel, src in sorted(managed.items()):
            dst = snap_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            saved_rel_paths.append(rel)

        meta = {
            "snapshot_id": snap_id,
            "created_at": cur.isoformat(),
            "reason": reason,
            "files": saved_rel_paths,
        }
        (snap_root / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self._prune_old_snapshots()
        return SnapshotInfo(
            snapshot_id=snap_id,
            created_at=cur.isoformat(),
            reason=reason,
            files=tuple(saved_rel_paths),
        )

    def _prune_old_snapshots(self) -> None:
        snaps = self.list_snapshots()
        if len(snaps) <= self.max_snapshots:
            return
        for old in snaps[self.max_snapshots :]:
            shutil.rmtree(self.snapshots_dir / old.snapshot_id, ignore_errors=True)

    def list_snapshots(self) -> list[SnapshotInfo]:
        if not self.snapshots_dir.is_dir():
            return []
        items: list[SnapshotInfo] = []
        for p in self.snapshots_dir.iterdir():
            if not p.is_dir():
                continue
            meta_file = p / "meta.json"
            if meta_file.is_file():
                try:
                    data = json.loads(meta_file.read_text(encoding="utf-8"))
                    items.append(
                        SnapshotInfo(
                            snapshot_id=str(data.get("snapshot_id") or p.name),
                            created_at=str(data.get("created_at") or ""),
                            reason=str(data.get("reason") or ""),
                            files=tuple(str(f) for f in (data.get("files") or [])),
                        )
                    )
                    continue
                except Exception:
                    pass
            # 兼容无 meta.json 的目录
            managed = sorted(self._collect_managed_files(p).keys())
            items.append(
                SnapshotInfo(
                    snapshot_id=p.name,
                    created_at="",
                    reason="",
                    files=tuple(managed),
                )
            )
        items.sort(key=lambda info: info.snapshot_id, reverse=True)
        return items

    def diff_snapshot(self, snapshot_id: str) -> list[FileDiff]:
        """对比 snapshot_id 与当前 workspace/ 的差异（视角：从快照到当前的变化）。"""
        snap_root = self.snapshots_dir / snapshot_id
        if not snap_root.is_dir():
            raise FileNotFoundError(f"快照不存在：{snapshot_id}")
        snap_files = self._collect_managed_files(snap_root)
        cur_files = self._collect_managed_files(self.workspace_dir)
        all_keys = sorted(set(snap_files) | set(cur_files))
        diffs: list[FileDiff] = []
        for rel in all_keys:
            s_path = snap_files.get(rel)
            c_path = cur_files.get(rel)
            s_lines = (
                s_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
                if s_path is not None
                else []
            )
            c_lines = (
                c_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
                if c_path is not None
                else []
            )
            if s_lines == c_lines:
                continue
            if s_path is None:
                status = "added"
            elif c_path is None:
                status = "deleted"
            else:
                status = "modified"
            diff_text = "".join(
                difflib.unified_diff(
                    s_lines,
                    c_lines,
                    fromfile=f"snapshot/{snapshot_id}/{rel}",
                    tofile=f"workspace/{rel}",
                    n=2,
                )
            )
            diffs.append(FileDiff(rel_path=rel, status=status, diff_text=diff_text))
        return diffs

    def restore_snapshot(
        self,
        snapshot_id: str,
        rel_path: str | None = None,
        *,
        backup_before_restore: bool = True,
        now: datetime | None = None,
    ) -> list[str]:
        """回滚单个文件或整批记忆台到指定快照，默认回滚前先自动留一份 pre-restore 保护快照。"""
        snap_root = self.snapshots_dir / snapshot_id
        if not snap_root.is_dir():
            raise FileNotFoundError(f"快照不存在：{snapshot_id}")

        norm_target: str | None = (
            self._validate_rel_path(rel_path) if rel_path is not None else None
        )

        if backup_before_restore:
            self.create_snapshot(reason=f"pre-restore:{snapshot_id}", now=now)

        snap_files = self._collect_managed_files(snap_root)
        changed: list[str] = []

        if norm_target is not None:
            src = snap_files.get(norm_target)
            dst = self.workspace_dir / norm_target
            if src is None:
                if dst.exists():
                    dst.unlink()
                    changed.append(norm_target)
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                changed.append(norm_target)
            return changed

        cur_files = self._collect_managed_files(self.workspace_dir)
        for rel, src in sorted(snap_files.items()):
            dst = self.workspace_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            changed.append(rel)
        for rel, cur_path in sorted(cur_files.items()):
            if rel not in snap_files:
                cur_path.unlink(missing_ok=True)
                changed.append(rel)
        return changed
