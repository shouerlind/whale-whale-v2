from __future__ import annotations

import asyncio

from whale2.channel.onebot11 import ChannelAdapter, IncomingMessage
from whale2.tools.link import LinkSummaryCache
from whale2.tools.stickers import StickerPicker
from whale2.tools.vision import VisionCache, parse_vision_summary


class MediaEnricher:
    """
    富媒体入站摘要补全器：
    - 同行/播报机器人一律跳过，省额度且防播报图被当成群友梗图；
    - 优先级：图片视觉描述（顺带按安全规则自动偷图记梗）> 分享卡片摘要 > 合并转发摘要 > 正文网页/B 站链接标题。
    """

    def __init__(
        self,
        channel: ChannelAdapter,
        *,
        vision: VisionCache | None = None,
        link_cache: LinkSummaryCache | None = None,
        sticker_picker: StickerPicker | None = None,
    ) -> None:
        self.channel = channel
        self.vision = vision
        self.link_cache = link_cache
        self.sticker_picker = sticker_picker

    def _collect_meme_safe(self, raw_bytes: bytes, mime: str, sha256_hex: str, summary: str) -> None:
        if self.sticker_picker is None:
            return
        try:
            saved = self.sticker_picker.collect_meme(
                raw_bytes,
                mime=mime,
                sha256_hex=sha256_hex,
                summary=summary,
            )
            if saved is not None and self.sticker_picker.last_collected_is_new:
                _, clean_summary = parse_vision_summary(summary)
                print(f"[sticker] 已收录群友梗图：{saved.name} ({clean_summary[:24]})", flush=True)
        except Exception:
            pass

    async def enrich(self, inc: IncomingMessage, *, is_peer: bool) -> str | None:
        if is_peer:
            return None
        if inc.image_urls and self.vision is not None:
            if not inc.is_self and self.sticker_picker is not None:
                media_summary = await self.vision.describe_url(
                    inc.image_urls[0],
                    ts_ms=inc.ts_ms,
                    on_described=self._collect_meme_safe,
                )
            else:
                media_summary = await self.vision.describe_url(inc.image_urls[0], ts_ms=inc.ts_ms)
            if media_summary is not None:
                return media_summary
        if inc.card_summary:
            return inc.card_summary[:160]
        if inc.forward_ids:
            getter = getattr(self.channel, "get_forward_summary", None)
            if callable(getter):
                try:
                    summary = await getter(inc.forward_ids[0], max_nodes=5)
                except Exception:
                    summary = None
                if summary:
                    return f"合并转发：{summary}"[:160]
        if inc.text and self.link_cache is not None:
            try:
                title = await asyncio.to_thread(self.link_cache.summary_for_text, inc.text)
            except Exception:
                title = None
            if title:
                return f"链接：{title}"[:160]
        return None
