from __future__ import annotations

import random
import re
import time
from collections import deque
from pathlib import Path

import httpx

# 群友明确点名想听鲸鲸发语音时的轻量正则触发器（仍受长度与每日上限保护）
_VOICE_REQUEST_RE = re.compile(
    r"(发句语音|发个语音|说句语音|说个语音|来句语音|来段语音|听听声音|听一下声音|听你声音|语音听|语音说说|用语音|念一句|念一下)"
)


def is_voice_request(text: str) -> bool:
    """判断对方是否明确点名要求鲸鲸发一句语音条。"""
    return bool(_VOICE_REQUEST_RE.search(text or ""))


class BreezeVoiceSynthesizer:
    """
    极薄 BreezeBlue 云端语音条直连模块（零本地 GPU、零独立路由进程）：
    - 默认关闭（enabled=False），配好 api_key 与 voice_id 即可启用；
    - 严格遵守长度护栏（4–24 字防长文塌缩）、概率与日上限护栏（防烧光积分）；
    - 超时（默认 8 秒）或任何异常一律返回 None，由调用方无缝降级发送同一句文字。
    """

    def __init__(
        self,
        *,
        enabled: bool = False,
        api_key: str = "",
        voice_id: str = "",
        probability: float = 0.05,
        max_per_day: int = 3,
        max_chars: int = 24,
        timeout_seconds: float = 8.0,
        output_dir: Path = Path("data/tts"),
        keep_days: int = 7,
    ) -> None:
        self.enabled = enabled and bool(api_key.strip()) and bool(voice_id.strip())
        self.api_key = api_key.strip()
        self.voice_id = voice_id.strip()
        self.probability = max(0.0, min(1.0, probability))
        self.max_per_day = max_per_day
        self.max_chars = max_chars
        self.timeout_seconds = timeout_seconds
        self.output_dir = output_dir
        self.keep_days = keep_days
        self._sent_ts: deque[float] = deque()

    def _prune_sent(self, now: float) -> None:
        cutoff = now - 86400.0
        while self._sent_ts and self._sent_ts[0] < cutoff:
            self._sent_ts.popleft()

    def export_state(self, now: float | None = None) -> dict[str, object]:
        """导出近 24 小时语音发送时间戳，供跨重启恢复日配额。"""
        cur = now if now is not None else time.time()
        self._prune_sent(cur)
        return {"sent_ts": list(self._sent_ts)}

    def load_state(self, data: dict[str, object], now: float | None = None) -> None:
        """从持久化快照恢复近 24 小时语音发送记录。"""
        if not isinstance(data, dict):
            return
        cur = now if now is not None else time.time()
        cutoff = cur - 86400.0
        raw_list = data.get("sent_ts")
        parsed: list[float] = []
        if isinstance(raw_list, list):
            for item in raw_list:
                try:
                    ts = float(item)
                except (TypeError, ValueError):
                    continue
                if cutoff <= ts <= cur + 300.0:
                    parsed.append(ts)
        parsed.sort()
        self._sent_ts = deque(parsed)

    def should_synthesize(
        self,
        text: str,
        *,
        force: bool = False,
        now: float | None = None,
        rng_val: float | None = None,
    ) -> bool:
        if not self.enabled:
            return False
        clean = text.strip()
        if len(clean) < 4 or len(clean) > self.max_chars:
            return False
        if "http://" in clean or "https://" in clean:
            return False
        cur = now if now is not None else time.time()
        self._prune_sent(cur)
        if len(self._sent_ts) >= self.max_per_day:
            return False
        if force:
            return True
        roll = rng_val if rng_val is not None else random.random()
        return roll < self.probability

    def _cleanup_old_files(self, now: float) -> None:
        if not self.output_dir.exists():
            return
        expire_before = now - self.keep_days * 86400.0
        for p in self.output_dir.glob("voice_*.wav"):
            try:
                if p.stat().st_mtime < expire_before:
                    p.unlink()
            except OSError:
                pass

    async def synthesize(self, text: str) -> Path | None:
        if not self.enabled:
            return None
        url = (
            f"https://api.breeze.blue/v1/text-to-speech/{self.voice_id}"
            "?output_format=wav&delivery=sync"
        )
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout_seconds),
                trust_env=False,
            ) as client:
                resp = await client.post(
                    url,
                    json={
                        "text": text.strip(),
                        "model_id": "breeze-tts-2",
                        "language_code": "zh",
                    },
                    headers={
                        "xi-api-key": self.api_key,
                        "Content-Type": "application/json",
                    },
                )
                resp.raise_for_status()
                audio_bytes = resp.content
                if not audio_bytes:
                    return None
        except Exception:
            return None

        now = time.time()
        self.output_dir.mkdir(parents=True, exist_ok=True)
        out_path = self.output_dir / f"voice_{int(now * 1000)}.wav"
        out_path.write_bytes(audio_bytes)
        self._prune_sent(now)
        self._sent_ts.append(now)
        self._cleanup_old_files(now)
        return out_path
