from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable
from typing import TYPE_CHECKING

from whale2.brain.agent import WhaleAgent
from whale2.brain.planner import Planner
from whale2.brain.replyer import Replyer
from whale2.brain.single_hop import SingleHopBrain
from whale2.brain.sleep import SleepConsolidator
from whale2.channel.onebot11 import ChannelAdapter, OneBot11Client
from whale2.config import Settings, load_settings
from whale2.llm import OpenAICompatClient
from whale2.memory.life import LifeController
from whale2.memory.store import L0Store
from whale2.memory.workspace import MemoryWorkspace
from whale2.runtime.guards import PeerBotGuard
from whale2.runtime.lock import InstanceLockError, SingleInstanceLock
from whale2.tools.checkin import BreezeCheckinClient
from whale2.tools.link import LinkSummaryCache
from whale2.tools.lookup import LookupService
from whale2.tools.stickers import StickerPicker
from whale2.tools.vision import VisionCache
from whale2.tools.voice import BreezeVoiceSynthesizer

if TYPE_CHECKING:
    from whale2.runtime.runner import BrainProtocol, WhaleRuntime


def build_channel(settings: Settings) -> ChannelAdapter:
    return OneBot11Client(
        settings.onebot_ws_url,
        self_id=settings.self_id,
        access_token=settings.onebot_access_token,
        target_group_id=settings.group_id,
        target_group_ids=settings.all_group_ids,
    )


def build_runtime(
    settings: Settings,
    *,
    instance_lock: SingleInstanceLock | None = None,
) -> tuple[WhaleRuntime, OpenAICompatClient, L0Store, VisionCache]:
    """装配单进程全部组件并返回可运行的 WhaleRuntime 与待关闭资源句柄。"""
    from whale2.runtime.runner import WhaleRuntime

    settings = settings.for_group(settings.group_id) if settings.group_id else settings
    channel = build_channel(settings)
    workspace = MemoryWorkspace(settings.workspace_dir)
    workspace.ensure_initialized()
    life = LifeController(settings.workspace_dir / "life_state.json")
    l0 = L0Store(settings.l0_db_path)
    peers = PeerBotGuard(
        settings.peer_bot_names | settings.silent_peer_bot_names,
        settings.peer_bot_ids | settings.silent_peer_bot_ids,
    )
    lookup = LookupService(workspace, l0, web_enabled=settings.web_lookup_enabled, is_peer=peers.is_peer_bot)
    llm = OpenAICompatClient(
        base_url=settings.llm_base_url,
        api_key=settings.llm_api_key,
        default_model=settings.fast_model,
        timeout_seconds=settings.llm_timeout_seconds,
        max_retries=1,
    )
    voice = BreezeVoiceSynthesizer(
        enabled=settings.voice_enabled,
        api_key=settings.breeze_api_key,
        voice_id=settings.breeze_voice_id,
        probability=settings.voice_probability,
        max_per_day=settings.voice_max_per_day,
        max_chars=settings.voice_max_chars,
        timeout_seconds=settings.voice_timeout_seconds,
    )
    brain: BrainProtocol = (
        SingleHopBrain(
            llm,
            workspace,
            lookup,
            life,
            model=settings.fast_model,
            disable_thinking=settings.fast_disable_thinking,
        )
        if settings.single_hop
        else WhaleAgent(
            Planner(
                llm,
                workspace,
                model=settings.fast_model,
                disable_thinking=settings.fast_disable_thinking,
            ),
            Replyer(
                llm,
                workspace,
                model=settings.effective_reply_model,
                disable_thinking=settings.fast_disable_thinking,
            ),
            lookup,
            life,
            voice_enabled=voice.enabled,
        )
    )
    sleep_llm = llm.with_timeout(max(settings.llm_timeout_seconds, settings.sleep_timeout_seconds))
    sleeper = SleepConsolidator(
        sleep_llm,
        workspace,
        life,
        model=settings.sleep_model,
        disable_thinking=True,
        peer_bot_ids=peers.peer_bot_ids,
        peer_bot_names=peers.peer_bot_names,
        store=l0,
    )
    vision = VisionCache(
        settings.l0_db_path,
        llm_base_url=settings.llm_base_url,
        llm_api_key=settings.llm_api_key,
        vision_model=settings.vision_model,
        enabled=settings.vision_enabled,
    )
    checkin = (
        BreezeCheckinClient(settings.breeze_cookie_path)
        if settings.breeze_checkin_enabled
        else None
    )
    try:
        link_cache: LinkSummaryCache | None = LinkSummaryCache(settings.l0_db_path)
    except Exception as exc:
        print(f"[whale2] 链接标题缓存不可用（已降级为跳过）: {exc!r}", flush=True)
        link_cache = None
    sticker_picker = StickerPicker(
        settings.workspace_dir / "STICKERS",
        cooldown_seconds=300.0,
        probability=0.45,
    )
    runtime = WhaleRuntime(
        settings,
        channel,
        brain,
        l0,
        sleeper=sleeper,
        vision=vision,
        voice=voice,
        checkin=checkin,
        link_cache=link_cache,
        sticker_picker=sticker_picker,
        life=life,
        workspace=workspace,
        instance_lock=instance_lock,
    )
    return runtime, llm, l0, vision


def install_windows_proactor_exception_filter(loop: asyncio.AbstractEventLoop) -> None:
    """
    静默 Windows Python ProactorEventLoop 在远端先关闭 keep-alive 连接后清理 socket 时
    抛出的无害 ConnectionResetError(WinError 10054) 噪音堆栈；其余异常全部透传默认处理。
    """
    prev_handler = loop.get_exception_handler()

    def _handler(cur_loop: asyncio.AbstractEventLoop, context: dict[str, object]) -> None:
        exc = context.get("exception")
        if (
            isinstance(exc, ConnectionResetError)
            and getattr(exc, "winerror", None) == 10054
            and (
                "transport" in context
                or "connection_lost" in str(context.get("message") or "").lower()
                or "_call_connection_lost" in str(context.get("handle") or "")
            )
        ):
            return
        if prev_handler is not None:
            prev_handler(cur_loop, context)
        else:
            cur_loop.default_exception_handler(context)

    loop.set_exception_handler(_handler)


async def run_configured(settings: Settings, on_ready: Callable[[object], None] | None = None) -> None:
    install_windows_proactor_exception_filter(asyncio.get_running_loop())
    lock = SingleInstanceLock(settings.pid_lock_path)
    lock.acquire()
    if settings.extra_group_id_list:
        from whale2.runtime.multigroup import build_multigroup_runtime

        channel = build_channel(settings)
        multi = None
        llm = None
        vision = None
        try:
            multi, llm, vision = build_multigroup_runtime(
                settings, channel=channel, instance_lock=lock
            )
            if on_ready is not None:
                on_ready(multi)
            await multi.run_forever()
        finally:
            if multi is not None:
                await multi.aclose()
            if llm is not None:
                await llm.aclose()
            if vision is not None:
                vision.close()
            lock.release()
        return

    runtime: WhaleRuntime | None = None
    llm_single: OpenAICompatClient | None = None
    l0: L0Store | None = None
    vision_single: VisionCache | None = None
    try:
        runtime, llm_single, l0, vision_single = build_runtime(settings, instance_lock=lock)
        if on_ready is not None:
            on_ready(runtime)
        await runtime.run_forever()
    finally:
        if runtime is not None:
            await runtime.aclose()
        if llm_single is not None:
            await llm_single.aclose()
        if runtime is not None and runtime.link_cache is not None:
            runtime.link_cache.close()
        if vision_single is not None:
            vision_single.close()
        if l0 is not None:
            l0.close()
        lock.release()


def main() -> None:
    try:
        asyncio.run(run_configured(load_settings()))
    except InstanceLockError as exc:
        print(f"[whale2] {exc}", file=sys.stderr, flush=True)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n[whale2] 已收到停止信号，安全退出。", flush=True)
