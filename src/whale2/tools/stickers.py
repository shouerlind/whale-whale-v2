from __future__ import annotations

import json
import random
import re
import time
from pathlib import Path


def _keyword_matches(keyword: str, lowered_text: str) -> bool:
    """
    关键词命中判定：
    - 纯 ASCII 英文/数字词（如 ciallo / ok / ai）必须满足 ASCII 词边界，
      避免 "me" 撞上 "oh-my-rime"、"ai" 撞上 "wait"/"main"；
      同时不用 \\b，避免中文紧贴英文（如 "哈哈ciallo呀"）匹配失败。
    - 中文/混合词直接做子串匹配。
    """
    if not keyword:
        return False
    if keyword.isascii():
        pattern = rf"(?<![a-z0-9_]){re.escape(keyword)}(?![a-z0-9_])"
        return re.search(pattern, lowered_text) is not None
    return keyword in lowered_text


class StickerPicker:
    """
    轻量本地表情包库：只读 workspace/STICKERS/ 目录与 index.json，
    按关键词 / 情绪标签打分匹配并在高分候选中随机抽一张（避免每次发同一张）；
    带冷却与可选触发概率，绝不刷图。
    """

    def __init__(
        self,
        stickers_dir: Path,
        cooldown_seconds: float = 300.0,
        *,
        probability: float = 1.0,
    ) -> None:
        self.stickers_dir = Path(stickers_dir)
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self.probability = max(0.0, min(1.0, float(probability)))
        self._index: list[dict[str, object]] = []
        self._last_sent_at: float | None = None
        self._last_picked_path: Path | None = None
        self._load_index()

    def _load_index(self) -> None:
        index_path = self.stickers_dir / "index.json"
        if not index_path.exists():
            return
        try:
            data = json.loads(index_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return
        if isinstance(data, dict):
            data = data.get("stickers") or data.get("items") or []
        if not isinstance(data, list):
            return
        base_dir = self.stickers_dir.resolve()
        for item in data:
            if not isinstance(item, dict):
                continue
            filename = str(item.get("filename") or "").strip()
            if not filename:
                continue
            path = self.stickers_dir / filename
            try:
                if not path.resolve().is_relative_to(base_dir):
                    continue
            except OSError:
                continue
            if not path.is_file():
                continue
            tags = item.get("tags") or []
            if isinstance(tags, str):
                tags = [tags]
            mood = str(item.get("mood") or "").strip().lower()
            clean_tags = [str(tag).strip().lower() for tag in tags if str(tag).strip()]
            self._index.append({"path": path, "tags": clean_tags, "mood": mood})

    def __len__(self) -> int:
        return len(self._index)

    def pick(
        self,
        context_text: str,
        *,
        now: float | None = None,
        rng_val: float | None = None,
    ) -> Path | None:
        """按标签命中打分随机选图；冷却期内、未命中或未中概率一律返回 None。"""
        if not self._index:
            return None
        current = time.monotonic() if now is None else now
        if self._last_sent_at is not None and (current - self._last_sent_at) < self.cooldown_seconds:
            return None
        lowered = (context_text or "").lower()
        if not lowered:
            return None

        best_score = 0
        best_paths: list[Path] = []
        for item in self._index:
            tags = [str(tag) for tag in item["tags"]]  # type: ignore[index]
            mood = str(item["mood"])
            # mood 仅作内部情绪分类，只有未配置任何 tags 时才兜底参与匹配，避免英文 mood 误伤正文
            candidates = list(dict.fromkeys(tags)) if tags else ([mood] if mood else [])
            hits = [c for c in candidates if _keyword_matches(c, lowered)]
            if not hits:
                continue
            # 命中越多、关键词越具体（字数越长），优先级越高
            score = sum(max(1, len(h)) for h in hits)
            path: Path = item["path"]  # type: ignore[assignment]
            if score > best_score:
                best_score = score
                best_paths = [path]
            elif score == best_score:
                best_paths.append(path)

        if not best_paths:
            return None
        roll = rng_val if rng_val is not None else random.random()
        if roll >= self.probability:
            return None

        pool = [p for p in best_paths if p != self._last_picked_path] or best_paths
        chosen = random.choice(pool)
        self._last_sent_at = current
        self._last_picked_path = chosen
        return chosen

    def reset_cooldown(self) -> None:
        self._last_sent_at = None
        self._last_picked_path = None
