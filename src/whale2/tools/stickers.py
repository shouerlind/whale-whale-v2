from __future__ import annotations

import io
import json
import random
import re
import time
from pathlib import Path
from typing import Any

from PIL import Image, UnidentifiedImageError

from whale2.brain.conversation import ChatVibe, parse_vibe
from whale2.memory.store import tokenize_for_fts
from whale2.tools.vision import parse_vision_summary

_MAX_STOLEN_BYTES = int(2.5 * 1024 * 1024)
_MIN_SIDE_PX = 64
_MAX_SIDE_PX = 1600
_MAX_ASPECT_RATIO = 2.4

_MIME_EXT: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}
_PIL_FMT_EXT: dict[str, str] = {
    "PNG": ".png",
    "JPEG": ".jpg",
    "GIF": ".gif",
    "WEBP": ".webp",
}

# 严格拒绝偷取隐私照、真人照/视频截图、聊天记录、新闻/公告、二维码、报错/代码图、网页仓库、插画壁纸与实拍宠物照
_NON_MEME_SUMMARY_RE = re.compile(
    r"截图|聊天记录|群聊|对话|二维码|收款码|付款码|账单|发票|身份证|证件|自拍|实拍|风景|美食|外卖|"
    r"代码|报错|终端|桌面|网页|主页|项目页|仓库|github|排行榜|成绩单|课表|订单|通知|海报|照片|合影|风景照|"
    r"壁纸|插画|立绘|风景画|床单|宠物照|真猫|奶猫|书页|樱花|银杏|大道|长椅|台阶|"
    r"镜头前|镜头|年轻女生|年轻男生|女生|男生|美女|帅哥|人脸|真人|字幕|视频|片段|"
    r"事故报告|报告|新闻|文章|告示|公告|牌匾|招牌|热力图|界面|屏幕|电脑|手机|表格|数据|榜单|"
    r"帖子|评论区|知乎|微博|朋友圈|小红书|抖音|推特|游戏画面|皮肤|技能面板|服务器维护|应用程序|弹窗|连发",
    re.IGNORECASE,
)
# 正向表情包/梗图线索（仅放行明确表情包/二次元/卡通/配字梗图；GIF 动图仍需过黑名单与尺寸校验）
_MEME_SUMMARY_RE = re.compile(
    r"表情包|梗图|熊猫头|狗头|柴犬|Q版|卡通|漫画|动漫|贴纸|萌妹|萌兽|小兽|"
    r"黄豆|像素风|沙雕|斗图|配文|配字|卖萌|表情|呆萌|滑稽|摆烂|破防|绷不住|阴暗|鬼畜|表情图"
)
# 仅提取明确标为图内配文的引号词，避免把视觉模型解释谐音/背景的「谐音“饺子”」错当成斗图标签
_QUOTED_CAPTION_RE = re.compile(
    r"(?:配文|配字|写着|大字|标着|字幕|文字|喊)\s*[：:]?\s*[「『“\"]([^」』”\"]{2,14})[」』”\"]"
)

# 从视觉摘要里零成本提炼结构化情绪标签与适配频道
_TAG_RULES: tuple[tuple[str, tuple[str, ...], tuple[ChatVibe, ...]], ...] = (
    ("无语", ("无语", "摊手", "翻白眼", "冷漠", "沉默", "嫌弃"), (ChatVibe.ABSURD, ChatVibe.PLAYFUL, ChatVibe.CASUAL)),
    ("嘲讽", ("嘲讽", "阴阳", "鄙视", "狗头", "欠揍", "看戏", "笑死", "滑稽"), (ChatVibe.PLAYFUL, ChatVibe.ABSURD)),
    ("破防", ("破防", "崩溃", "绷不住", "大哭", "裂开", "绝望", "头大"), (ChatVibe.ABSURD, ChatVibe.PLAYFUL)),
    ("吃瓜", ("吃瓜", "围观", "看戏", "好奇", "暗中观察"), (ChatVibe.CASUAL, ChatVibe.ABSURD)),
    ("摆烂", ("摆烂", "躺平", "摸鱼", "困", "不想上班", "熬夜", "累"), (ChatVibe.CASUAL, ChatVibe.ABSURD)),
    ("震惊", ("震惊", "离谱", "问号", "疑问", "懵", "呆住", "逆天"), (ChatVibe.ABSURD, ChatVibe.CASUAL)),
    ("哈哈", ("哈哈", "大笑", "爆笑", "笑喷", "搞笑", "开心", "沙雕"), (ChatVibe.ABSURD, ChatVibe.HYPE, ChatVibe.CASUAL)),
    ("委屈", ("委屈", "可怜", "泪目", "求饶", "认怂"), (ChatVibe.PLAYFUL, ChatVibe.CASUAL)),
    ("得意", ("得意", "嚣张", "叉腰", "酷", "帅", "牛", "点赞", "赞", "恭喜"), (ChatVibe.HYPE, ChatVibe.PLAYFUL)),
    ("抱抱", ("抱抱", "安慰", "摸摸头", "贴贴", "心疼", "加油", "温暖", "鼓励"), (ChatVibe.WARM, ChatVibe.CASUAL)),
    ("可爱", ("可爱", "卖萌", "猫猫", "小猫", "贴贴", "比心"), (ChatVibe.CASUAL, ChatVibe.PLAYFUL, ChatVibe.HYPE)),
)
_WARM_SAFE_TAGS = frozenset({"抱抱", "安慰", "摸摸头", "加油", "温暖", "鼓励", "心疼", "贴贴", "hug", "comfort", "warm"})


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


def extract_meme_metadata(summary: str) -> tuple[list[str], list[str], str]:
    """从视觉模型的一句话摘要零成本提取 (tags, vibes, mood)。"""
    clean = " ".join((summary or "").split()).strip()
    tags: list[str] = []
    vibes: list[str] = []

    for canonical_tag, cues, matched_vibes in _TAG_RULES:
        if any(cue in clean for cue in cues):
            if canonical_tag not in tags:
                tags.append(canonical_tag)
            for cue in cues:
                if cue in clean and cue not in tags and len(tags) < 10:
                    tags.append(cue)
            for v in matched_vibes:
                if v.value not in vibes:
                    vibes.append(v.value)

    # 提取图内被视觉模型引出的短配文（如配文「已老实」「就这？」）
    for m in _QUOTED_CAPTION_RE.finditer(clean):
        phrase = m.group(1).strip().lower()
        if 2 <= len(phrase) <= 10 and phrase not in tags and len(tags) < 12:
            tags.append(phrase)

    if not vibes:
        vibes = [ChatVibe.ABSURD.value, ChatVibe.CASUAL.value]
    mood = vibes[0]
    return tags, vibes, mood


def _validate_meme_image(raw_bytes: bytes, mime: str, summary: str) -> str | None:
    """
    严格判断一张群图是不是适合「偷图收录」的表情包/梗图：
    - 严禁收录隐私照片、截图、二维码、账单、代码报错、超大原图与长截图；
    - 通过校验后返回规范扩展名（.png/.jpg/.gif/.webp），否则返回 None。
    """
    if not raw_bytes or len(raw_bytes) > _MAX_STOLEN_BYTES:
        return None
    category, clean_summary = parse_vision_summary(summary)
    # 视觉模型已显式判为非表情包（[截图]/[照片]/[插画]/[其他]）时直接一票否决
    if category is not None and category != "表情包":
        return None
    if not clean_summary or _NON_MEME_SUMMARY_RE.search(clean_summary):
        return None
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            fmt = (img.format or "").upper()
            width, height = img.size
            is_animated = bool(getattr(img, "is_animated", False))
    except (UnidentifiedImageError, OSError, ValueError):
        return None

    ext = _PIL_FMT_EXT.get(fmt) or _MIME_EXT.get((mime or "").lower())
    if not ext:
        return None
    if min(width, height) < _MIN_SIDE_PX or max(width, height) > _MAX_SIDE_PX:
        return None
    if (max(width, height) / max(1, min(width, height))) > _MAX_ASPECT_RATIO:
        return None
    if category != "表情包" and not is_animated and fmt != "GIF" and not _MEME_SUMMARY_RE.search(clean_summary):
        return None
    return ext


class StickerPicker:
    """
    轻量本地表情包库 + 群内偷图斗图引擎：
    - 读写 workspace/STICKERS/index.json（完全兼容手工条目，同时支持自动偷图归档到 stolen/）；
    - 按关键词 + 氛围频道（ChatVibe）+ 梗义摘要 + 群内高频度打分反手斗图；
    - 走心频道（WARM）严格禁发嘲讽/抽象图；带冷却与概率开关，绝不刷图。
    """

    def __init__(
        self,
        stickers_dir: Path,
        cooldown_seconds: float = 300.0,
        *,
        probability: float = 1.0,
        max_stolen: int = 80,
        min_stolen_age_seconds: float | None = None,
    ) -> None:
        self.stickers_dir = Path(stickers_dir)
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self.probability = max(0.0, min(1.0, float(probability)))
        self.max_stolen = max(10, int(max_stolen))
        # 偷图冷却防「现偷现发」：生产模式默认沉淀 30 分钟后才允许反手发出，单测 cooldown=0 时默认 0
        self.min_stolen_age_seconds = (
            max(0.0, float(min_stolen_age_seconds))
            if min_stolen_age_seconds is not None
            else (0.0 if self.cooldown_seconds <= 0.0 else 1800.0)
        )
        self._index: list[dict[str, Any]] = []
        self._last_sent_at: float | None = None
        self._last_picked_path: Path | None = None
        self.last_collected_is_new: bool = False
        self._load_index()

    def _load_index(self) -> None:
        self._index.clear()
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
            raw_vibes = item.get("vibes") or []
            if isinstance(raw_vibes, str):
                raw_vibes = [raw_vibes]
            vibes = [parse_vibe(v).value for v in raw_vibes if str(v).strip()]
            self._index.append(
                {
                    "filename": filename.replace("\\", "/"),
                    "path": path,
                    "tags": clean_tags,
                    "mood": mood,
                    "vibes": vibes,
                    "caption": str(item.get("caption") or "").strip(),
                    "source": str(item.get("source") or "manual").strip(),
                    "sha256": str(item.get("sha256") or "").strip(),
                    "seen_count": max(1, int(item.get("seen_count") or 1)),
                    "added_at": float(item.get("added_at") or 0.0),
                    "last_seen_at": float(item.get("last_seen_at") or item.get("added_at") or 0.0),
                }
            )

    def _save_index(self) -> None:
        self.stickers_dir.mkdir(parents=True, exist_ok=True)
        serialized: list[dict[str, Any]] = []
        for item in self._index:
            row: dict[str, Any] = {
                "filename": item["filename"],
                "tags": list(item["tags"]),
                "mood": item["mood"],
            }
            if item.get("vibes"):
                row["vibes"] = list(item["vibes"])
            if item.get("caption"):
                row["caption"] = item["caption"]
            if item.get("source") and item["source"] != "manual":
                row["source"] = item["source"]
            if item.get("sha256"):
                row["sha256"] = item["sha256"]
            if int(item.get("seen_count") or 1) > 1:
                row["seen_count"] = int(item["seen_count"])
            if item.get("added_at"):
                row["added_at"] = round(float(item["added_at"]), 1)
            serialized.append(row)
        index_path = self.stickers_dir / "index.json"
        index_path.write_text(
            json.dumps(serialized, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def _prune_stolen(self) -> None:
        stolen = [it for it in self._index if it.get("source") == "stolen"]
        if len(stolen) <= self.max_stolen:
            return
        # 优先淘汰出现次数少且最久远的偷图，绝不碰用户手工收藏的表情包
        stolen_sorted = sorted(
            stolen,
            key=lambda it: (int(it.get("seen_count") or 1), float(it.get("added_at") or 0.0)),
        )
        to_drop = stolen_sorted[: len(stolen) - self.max_stolen]
        drop_ids = {id(it) for it in to_drop}
        for it in to_drop:
            try:
                Path(it["path"]).unlink(missing_ok=True)
            except OSError:
                pass
        self._index = [it for it in self._index if id(it) not in drop_ids]

    def collect_meme(
        self,
        raw_bytes: bytes,
        *,
        mime: str,
        sha256_hex: str,
        summary: str,
    ) -> Path | None:
        """
        自动偷图并记下梗义：
        - 通过安全尺寸与非隐私摘要校验后，按内容哈希归档到 workspace/STICKERS/stolen/；
        - 群友重复发同一张神图时只递增 seen_count，不重复落盘。
        """
        self.last_collected_is_new = False
        ext = _validate_meme_image(raw_bytes, mime, summary)
        if ext is None:
            return None
        _, clean_summary = parse_vision_summary(summary)
        tags, vibes, mood = extract_meme_metadata(clean_summary)
        if not tags:
            return None

        short_hash = (sha256_hex or "")[:16].lower()
        now_ts = time.time()
        for item in self._index:
            if short_hash and item.get("sha256") == short_hash:
                item["seen_count"] = int(item.get("seen_count") or 1) + 1
                item["last_seen_at"] = now_ts
                self._save_index()
                return item["path"]

        rel_name = f"stolen/meme_{short_hash or int(now_ts * 1000)}{ext}"
        target = self.stickers_dir / rel_name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw_bytes)

        self._index.append(
            {
                "filename": rel_name,
                "path": target,
                "tags": [t.lower() for t in tags],
                "mood": mood,
                "vibes": vibes,
                "caption": clean_summary[:100],
                "source": "stolen",
                "sha256": short_hash,
                "seen_count": 1,
                "added_at": now_ts,
                "last_seen_at": now_ts,
            }
        )
        self._prune_stolen()
        self._save_index()
        self.last_collected_is_new = True
        return target

    def __len__(self) -> int:
        return len(self._index)

    @staticmethod
    def _is_warm_safe(item: dict[str, Any]) -> bool:
        vibes = set(item.get("vibes") or [])
        if ChatVibe.WARM.value in vibes:
            return True
        mood = str(item.get("mood") or "").lower()
        tags = {str(t).lower() for t in (item.get("tags") or [])}
        return mood in _WARM_SAFE_TAGS or bool(tags & _WARM_SAFE_TAGS)

    def pick(
        self,
        context_text: str,
        *,
        vibe: ChatVibe | str | None = None,
        trigger_text: str = "",
        now: float | None = None,
        rng_val: float | None = None,
    ) -> Path | None:
        """按标签、频道与群内高频度打分选图；冷却期内、未命中或未中概率一律返回 None。"""
        if not self._index:
            return None
        current = time.monotonic() if now is None else now
        if self._last_sent_at is not None and (current - self._last_sent_at) < self.cooldown_seconds:
            return None
        combined = " ".join(part for part in (context_text or "", trigger_text or "") if part).strip()
        lowered = combined.lower()
        if not lowered:
            return None

        active_vibe = parse_vibe(vibe) if vibe is not None else None
        q_tokens = set(tokenize_for_fts(combined, max_tokens=32).split()) if combined else set()

        best_score = 0.0
        best_paths: list[Path] = []
        wall_now = time.time()
        for item in self._index:
            # 严防「现偷现发」：群友刚发过或刚偷入库的图，必须沉淀满 min_stolen_age_seconds 才允许发出
            if item.get("source") == "stolen" and self.min_stolen_age_seconds > 0.0:
                last_seen = float(item.get("last_seen_at") or item.get("added_at") or 0.0)
                if last_seen > 0.0 and (wall_now - last_seen) < self.min_stolen_age_seconds:
                    continue
            # 走心频道严格禁发嘲讽/抽象表情包
            if active_vibe == ChatVibe.WARM and not self._is_warm_safe(item):
                continue

            tags = [str(tag) for tag in item["tags"]]
            mood = str(item["mood"])
            # mood 仅作内部情绪分类，只有未配置任何 tags 时才兜底参与匹配，避免英文 mood 误伤正文
            candidates = list(dict.fromkeys(tags)) if tags else ([mood] if mood else [])
            hits = [c for c in candidates if _keyword_matches(c, lowered)]

            caption = str(item.get("caption") or "")
            caption_bonus = 0.0
            if not hits and caption and q_tokens:
                c_tokens = set(tokenize_for_fts(caption, max_tokens=24).split())
                shared = len(q_tokens & c_tokens)
                if shared >= 2:
                    caption_bonus = float(shared) * 1.2

            if not hits and caption_bonus <= 0.0:
                continue

            # 命中越多、关键词越具体（字数越长），优先级越高
            score = float(sum(max(1, len(h)) for h in hits)) + caption_bonus
            vibes = set(item.get("vibes") or [])
            if active_vibe is not None and active_vibe.value in vibes:
                score += 2.5
            seen_count = int(item.get("seen_count") or 1)
            if seen_count > 1:
                score += min(2.0, 0.5 * (seen_count - 1))

            path: Path = item["path"]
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
