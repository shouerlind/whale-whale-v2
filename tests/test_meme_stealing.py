from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

from PIL import Image

from whale2.brain.conversation import ChatVibe
from whale2.channel.onebot11 import IncomingMessage
from whale2.runtime.media import MediaEnricher
from whale2.tools.stickers import StickerPicker, extract_meme_metadata


def _png_bytes(width: int = 240, height: int = 240, color: tuple[int, int, int] = (80, 160, 240)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def test_extract_meme_metadata_extracts_tags_vibes_and_quoted_caption() -> None:
    tags, vibes, mood = extract_meme_metadata("熊猫头表情包，配文「就这？」带着浓浓嘲讽和无语")
    assert "嘲讽" in tags and "无语" in tags
    assert "就这？" in tags
    assert ChatVibe.PLAYFUL.value in vibes
    assert mood in vibes


def test_sticker_picker_steals_valid_memes_dedupes_and_rejects_screenshots_and_private_photos(
    tmp_path: Path,
) -> None:
    stickers_dir = tmp_path / "STICKERS"
    # 预置一张用户手工表情包，确保偷图淘汰永不误删手工资产
    stickers_dir.mkdir(parents=True, exist_ok=True)
    manual_file = stickers_dir / "manual_cat.png"
    manual_file.write_bytes(_png_bytes(160, 160, (255, 200, 100)))
    (stickers_dir / "index.json").write_text(
        json.dumps([{"filename": "manual_cat.png", "tags": ["猫猫"], "mood": "cute"}], ensure_ascii=False),
        encoding="utf-8",
    )

    picker = StickerPicker(stickers_dir, cooldown_seconds=0.0, probability=1.0, max_stolen=10)
    assert len(picker) == 1

    # 1. 合法梗图：收录到 stolen/ 并持久化 index.json
    meme_bytes = _png_bytes(240, 240, (10, 20, 30))
    meme_hash = hashlib.sha256(meme_bytes).hexdigest()
    saved = picker.collect_meme(
        meme_bytes,
        mime="image/png",
        sha256_hex=meme_hash,
        summary="熊猫头表情包，配文「已老实」带点无语和嘲讽",
    )
    assert saved is not None and saved.is_file()
    assert saved.parent.name == "stolen"
    assert len(picker) == 2

    # 2. 群友再次发送同一张神图：不重复存文件，只递增 seen_count
    saved_again = picker.collect_meme(
        meme_bytes,
        mime="image/png",
        sha256_hex=meme_hash,
        summary="熊猫头表情包，配文「已老实」带点无语和嘲讽",
    )
    assert picker.last_collected_is_new is False
    assert saved_again == saved
    assert len(picker) == 2
    saved_index = json.loads((stickers_dir / "index.json").read_text(encoding="utf-8"))
    stolen_entry = next(row for row in saved_index if row.get("source") == "stolen")
    assert stolen_entry["seen_count"] == 2
    assert "已老实" in stolen_entry["tags"]

    # 3. 严拒隐私照 / 截图 / 真人视频截图 / 公告 / 二维码 / 超长手机截图 / 损坏字节
    for bad_idx, bad_summary in enumerate(
        (
            "镜头前，一位戴眼镜的年轻女生笑得很开心，字幕说感觉很被重视",
            "OpenAI事故报告称几十个AI不干活，反而写诗",
            "群聊笑称只因嫌贵，把 DeepSeek 绑起来抽了一上午",
            "门上告示因断句错乱把去世纪大厦误读成讣告",
        ),
        start=1,
    ):
        assert (
            picker.collect_meme(
                _png_bytes(240, 240, (50 + bad_idx, 50, 50)),
                mime="image/png",
                sha256_hex=f"badmeme{bad_idx:08d}",
                summary=bad_summary,
            )
            is None
        )
    tall_screenshot = _png_bytes(300, 1200, (250, 250, 250))
    assert (
        picker.collect_meme(
            tall_screenshot,
            mime="image/png",
            sha256_hex=hashlib.sha256(tall_screenshot).hexdigest(),
            summary="手机聊天记录截图，无语吐槽",
        )
        is None
    )
    assert (
        picker.collect_meme(
            _png_bytes(240, 240, (99, 99, 99)),
            mime="image/png",
            sha256_hex="deadbeef0001",
            summary="一张微信收款码二维码图片",
        )
        is None
    )
    assert (
        picker.collect_meme(
            _png_bytes(240, 240, (88, 88, 88)),
            mime="image/png",
            sha256_hex="deadbeef0002",
            summary="群友周末自拍实拍和晚饭美食照片",
        )
        is None
    )
    assert (
        picker.collect_meme(
            b"not-an-image",
            mime="image/png",
            sha256_hex="deadbeef0003",
            summary="搞笑表情包",
        )
        is None
    )
    assert len(picker) == 2
    assert manual_file.is_file()


def test_sticker_picker_counter_memes_by_vibe_and_blocks_mocking_in_warm_vibe(tmp_path: Path) -> None:
    stickers_dir = tmp_path / "STICKERS"
    picker = StickerPicker(stickers_dir, cooldown_seconds=0.0, probability=1.0)

    roast_bytes = _png_bytes(220, 220, (12, 34, 56))
    roast_path = picker.collect_meme(
        roast_bytes,
        mime="image/png",
        sha256_hex=hashlib.sha256(roast_bytes).hexdigest(),
        summary="狗头嘲讽表情包，配文「就这」阴阳怪气",
    )
    warm_bytes = _png_bytes(220, 220, (200, 180, 220))
    warm_path = picker.collect_meme(
        warm_bytes,
        mime="image/png",
        sha256_hex=hashlib.sha256(warm_bytes).hexdigest(),
        summary="可爱小猫抱抱表情包，温暖安慰摸摸头",
    )
    assert roast_path is not None and warm_path is not None

    # 1. playful 频道按 trigger + reply 反手丢出嘲讽偷图
    picked_roast = picker.pick(
        "嘴硬得挺快呀",
        vibe=ChatVibe.PLAYFUL,
        trigger_text="我这操作怎么了就这水平不行吗",
        now=100.0,
        rng_val=0.1,
    )
    assert picked_roast == roast_path

    # 2. warm 频道严格屏蔽嘲讽/抽象图，即使正文撞到「就这」也不发嘲讽图
    picked_blocked = picker.pick(
        "别太自责了，哪有什么就这不就这的",
        vibe=ChatVibe.WARM,
        trigger_text="感觉自己好菜",
        now=200.0,
        rng_val=0.1,
    )
    assert picked_blocked is None

    # 3. warm 频道命中温暖安慰类表情包时允许发出
    picked_warm = picker.pick(
        "先抱抱你，今晚早点歇歇吧",
        vibe=ChatVibe.WARM,
        trigger_text="好累啊想哭",
        now=300.0,
        rng_val=0.1,
    )
    assert picked_warm == warm_path


async def test_media_enricher_auto_steals_human_meme_and_skips_self_and_peer(tmp_path: Path) -> None:
    picker = StickerPicker(tmp_path / "STICKERS", cooldown_seconds=0.0, probability=1.0)
    meme_bytes = _png_bytes(200, 200, (42, 84, 126))
    meme_hash = hashlib.sha256(meme_bytes).hexdigest()

    class _FakeVision:
        async def describe_url(self, image_url: str, *, ts_ms: int, on_described=None) -> str | None:
            summary = "小猫震撼表情包，配文「离谱」"
            if on_described is not None:
                on_described(meme_bytes, "image/png", meme_hash, summary)
            return summary

    enricher = MediaEnricher(channel=None, vision=_FakeVision(), sticker_picker=picker)  # type: ignore[arg-type]

    # 1. 同行机器人发图 -> 跳过
    peer_inc = IncomingMessage(
        "m1", "g1", "bot1", "播报姬", "", 10_000, image_urls=["https://img.example.com/a.png"]
    )
    assert await enricher.enrich(peer_inc, is_peer=True) is None
    assert len(picker) == 0

    # 2. 鲸鲸自己发图 -> 返回描述但不偷自己的图
    self_inc = IncomingMessage(
        "m2", "g1", "self", "鲸鲸", "", 11_000, is_self=True, image_urls=["https://img.example.com/a.png"]
    )
    assert await enricher.enrich(self_inc, is_peer=False) is not None
    assert len(picker) == 0

    # 3. 真实群友发梗图 -> 既返回视觉摘要，又顺带零成本偷图收录！
    human_inc = IncomingMessage(
        "m3", "g1", "u1", "阿哲", "", 12_000, image_urls=["https://img.example.com/a.png"]
    )
    summary = await enricher.enrich(human_inc, is_peer=False)
    assert summary and "离谱" in summary
    assert len(picker) == 1


def test_sticker_picker_blocks_instant_echo_back_until_cooled_down(tmp_path: Path) -> None:
    picker = StickerPicker(
        tmp_path / "STICKERS",
        cooldown_seconds=300.0,
        probability=1.0,
        min_stolen_age_seconds=1800.0,
    )
    meme_bytes = _png_bytes(220, 220, (30, 60, 90))
    saved = picker.collect_meme(
        meme_bytes,
        mime="image/png",
        sha256_hex=hashlib.sha256(meme_bytes).hexdigest(),
        summary="熊猫头表情包，配文「笑死我了」沙雕搞笑",
    )
    assert saved is not None
    # 刚偷入库的图绝不在同一轮立刻反手原封不动扔回给群友
    assert (
        picker.pick(
            "这也太逗了笑死我了",
            vibe=ChatVibe.PLAYFUL,
            trigger_text="笑死我了",
            rng_val=0.0,
        )
        is None
    )
    # 沉淀超过 30 分钟后允许正常反手斗图
    picker._index[0]["last_seen_at"] = 1.0
    picker._index[0]["added_at"] = 1.0
    assert (
        picker.pick(
            "这也太逗了笑死我了",
            vibe=ChatVibe.PLAYFUL,
            trigger_text="笑死我了",
            rng_val=0.0,
        )
        == saved
    )


def test_sticker_filter_rejects_repo_wallpaper_cat_photo_and_avoids_explanatory_quote_tags(
    tmp_path: Path,
) -> None:
    from whale2.channel.onebot11 import parse_onebot_event
    from whale2.tools.vision import is_vision_refusal

    picker = StickerPicker(tmp_path / "STICKERS", cooldown_seconds=0.0, probability=1.0)
    for idx, summary in enumerate(
        (
            "GitHub“demo-arena”AI对抗仓库配呆萌橘猫头像，反差感拉满。",
            "樱花河畔长椅上的Q版橘发女孩低头看书接花瓣，配字“春在书页间”，清冷悠闲。",
            "粉色 Kitty 床单上，一只像小猫的奶猫正横躺着沉睡，软萌又好笑。",
        ),
        start=1,
    ):
        assert (
            picker.collect_meme(
                _png_bytes(220, 220, (20 * idx, 40, 60)),
                mime="image/png",
                sha256_hex=f"nonmeme{idx:08d}",
                summary=summary,
            )
            is None
        )

    # 仅抽取配文引号词，不把「谐音“饺子”」这类解释词抽成斗图标签
    tags, _, _ = extract_meme_metadata(
        "动漫角色端盘卖萌，配文“冬至要吃脚子哦～”，谐音“饺子”玩出恶趣味笑点。"
    )
    assert "冬至要吃脚子哦～" in tags
    assert "饺子" not in tags

    # 视觉敏感词拒答拦截
    assert is_vision_refusal("抱歉，系统检测到您当前输入的信息存在敏感内容，我无法响应您的请求。") is True
    assert is_vision_refusal("熊猫头配文已老实") is False

    # OneBot face 段保留可读表情名
    inc = parse_onebot_event(
        {
            "post_type": "message",
            "message_type": "group",
            "group_id": 100,
            "user_id": 200,
            "message_id": 300,
            "time": 1700000000,
            "sender": {"nickname": "阿哲"},
            "message": [
                {"type": "face", "data": {"id": "277", "raw": {"faceText": "/汪汪"}}},
                {"type": "text", "data": {"text": "笑死"}},
            ],
        },
        self_id="999",
    )
    assert inc is not None
    assert "[汪汪]" in inc.text and "笑死" in inc.text


def test_vision_category_tag_gates_sticker_stealing_and_strips_caption_prefix(tmp_path: Path) -> None:
    from whale2.tools.vision import parse_vision_summary

    assert parse_vision_summary("[表情包] 小猫瞪眼卖萌，配文「离谱」") == ("表情包", "小猫瞪眼卖萌，配文「离谱」")
    assert parse_vision_summary("【截图】 游戏服务器维护中双弹窗") == ("截图", "游戏服务器维护中双弹窗")
    assert parse_vision_summary("无标签旧缓存摘要") == (None, "无标签旧缓存摘要")

    picker = StickerPicker(tmp_path / "STICKERS", cooldown_seconds=0.0, probability=1.0)

    # 1. 视觉模型显式标为 [截图]/[照片]/[插画]/[其他]：即便文案带「滑稽/表情/搞笑」，一律一票否决
    for idx, tagged in enumerate(
        (
            "[截图] 游戏技能面板被绿点恶搞，画面莫名滑稽搞笑",
            "[截图] 群友连发五条表情回应，搞笑又离谱",
            "[照片] 台阶上晒太阳的影子被看成穿裙子，搞笑反差",
            "[插画] 炉石传说炫酷角色皮肤展示，配文帅气",
            "[其他] 软件报错弹窗提示应用程序已被禁用，崩溃搞笑",
        ),
        start=1,
    ):
        assert (
            picker.collect_meme(
                _png_bytes(240, 240, (10 * idx, 20, 30)),
                mime="image/png",
                sha256_hex=f"taggedbad{idx:06d}",
                summary=tagged,
            )
            is None
        )
    assert len(picker) == 0

    # 2. 视觉模型显式标为 [表情包]：顺利收录且入库 caption 自动剥离前缀标签
    saved = picker.collect_meme(
        _png_bytes(240, 240, (90, 120, 150)),
        mime="image/png",
        sha256_hex="taggedgood00001",
        summary="[表情包] 白发少女啃大馒头配字「哎吖吖～」，卖萌可爱",
    )
    assert saved is not None
    assert len(picker) == 1
    saved_index = json.loads((tmp_path / "STICKERS" / "index.json").read_text(encoding="utf-8"))
    assert saved_index[0]["caption"].startswith("白发少女")
    assert "[表情包]" not in saved_index[0]["caption"]
