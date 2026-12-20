"""单进程多群路由器：共享一条 OneBot 连接与模型客户端，每群物理隔离记忆、L0 数据库与节律。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

from whale2.brain.agent import WhaleAgent
from whale2.brain.planner import Planner
from whale2.brain.replyer import Replyer
from whale2.brain.single_hop import SingleHopBrain
from whale2.brain.sleep import SleepConsolidator
from whale2.channel.onebot11 import ChannelAdapter, IncomingMessage
from whale2.config import Settings
from whale2.llm import OpenAICompatClient
from whale2.memory.life import LifeController
from whale2.memory.store import L0Store
from whale2.memory.workspace import MemoryWorkspace
from whale2.runtime.context import GroupContext
from whale2.runtime.guards import PeerBotGuard
from whale2.runtime.lock import SingleInstanceLock
from whale2.tools.checkin import BreezeCheckinClient
from whale2.tools.link import LinkSummaryCache
from whale2.tools.lookup import LookupService
from whale2.tools.stickers import StickerPicker
from whale2.tools.vision import VisionCache
from whale2.tools.voice import BreezeVoiceSynthesizer
from whale2.web.server import LocalWebConsole

if TYPE_CHECKING:
    from whale2.runtime.runner import BrainProtocol, WhaleRuntime


def _build_single_group_runtime(
    group_settings: Settings,
    *,
    channel: ChannelAdapter,
    llm: OpenAICompatClient,
    vision: VisionCache,
    shared_soul_path: Path | None = None,
    instance_lock: SingleInstanceLock | None = None,
    enable_web_console: bool = False,
) -> tuple[WhaleRuntime, L0Store]:
    """为单个群构造完全物理隔离的 WhaleRuntime 与 L0Store。"""
    from whale2.runtime.runner import WhaleRuntime

    workspace = MemoryWorkspace(
        group_settings.workspace_dir,
        shared_soul_path=shared_soul_path,
    )
    workspace.ensure_initialized()
    life = LifeController(group_settings.workspace_dir / "life_state.json")
    l0 = L0Store(group_settings.l0_db_path)
    peers = PeerBotGuard(
        group_settings.peer_bot_names | group_settings.silent_peer_bot_names,
        group_settings.peer_bot_ids | group_settings.silent_peer_bot_ids,
    )
    lookup = LookupService(
        workspace,
        l0,
        web_enabled=group_settings.web_lookup_enabled,
        is_peer=peers.is_peer_bot,
    )
    voice = BreezeVoiceSynthesizer(
        enabled=group_settings.voice_enabled,
        api_key=group_settings.breeze_api_key,
        voice_id=group_settings.breeze_voice_id,
        probability=group_settings.voice_probability,
        max_per_day=group_settings.voice_max_per_day,
        max_chars=group_settings.voice_max_chars,
        timeout_seconds=group_settings.voice_timeout_seconds,
    )
    brain: BrainProtocol = (
        SingleHopBrain(
            llm,
            workspace,
            lookup,
            life,
            model=group_settings.fast_model,
            disable_thinking=group_settings.fast_disable_thinking,
        )
        if group_settings.single_hop
        else WhaleAgent(
            Planner(
                llm,
                workspace,
                model=group_settings.fast_model,
                disable_thinking=group_settings.fast_disable_thinking,
            ),
            Replyer(
                llm,
                workspace,
                model=group_settings.fast_model,
                disable_thinking=group_settings.fast_disable_thinking,
            ),
            lookup,
            life,
            voice_enabled=voice.enabled,
        )
    )
    sleep_llm = llm.with_timeout(
        max(group_settings.llm_timeout_seconds, group_settings.sleep_timeout_seconds)
    )
    sleeper = SleepConsolidator(
        sleep_llm,
        workspace,
        life,
        model=group_settings.sleep_model,
        disable_thinking=True,
        peer_bot_ids=peers.peer_bot_ids,
        peer_bot_names=peers.peer_bot_names,
        store=l0,
    )
    checkin = (
        BreezeCheckinClient(group_settings.breeze_cookie_path)
        if group_settings.breeze_checkin_enabled
        else None
    )
    try:
        link_cache: LinkSummaryCache | None = LinkSummaryCache(group_settings.l0_db_path)
    except Exception as exc:
        print(f"[whale2][{group_settings.group_id}] 链接缓存降级跳过: {exc!r}", flush=True)
        link_cache = None
    sticker_picker = StickerPicker(
        group_settings.workspace_dir / "STICKERS",
        cooldown_seconds=300.0,
        probability=0.45,
    )
    eff_settings = (
        group_settings
        if enable_web_console
        else group_settings.model_copy(update={"web_console_enabled": False})
    )
    runtime = WhaleRuntime(
        eff_settings,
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
    return runtime, l0


class MultiGroupRuntime:
    """
    单进程多群协调器：
    - 共用一条 OneBot 11 连接、同一个 LLM 与 VisionCache（按图片 sha256 去重）；
    - 按 group_id 将入站消息分发到各自独立的队列与 WhaleRuntime，每群记忆、L0 数据库、
      配额、冷场节奏与夜间整理完全物理隔离，绝不跨群串台泄密。
    """

    def __init__(
        self,
        settings: Settings,
        channel: ChannelAdapter,
        runtimes: dict[str, WhaleRuntime],
        stores: list[L0Store],
        *,
        web_console: LocalWebConsole | None = None,
    ) -> None:
        if not runtimes:
            raise ValueError("MultiGroupRuntime 至少需要一个目标群")
        self.settings = settings
        self.channel = channel
        self.runtimes = runtimes
        self._stores = stores
        self.primary_group_id = next(iter(runtimes))
        self.web_console = web_console
        self._bg_tasks: list[asyncio.Task[None]] = []
        self._closed = False

    @property
    def primary(self) -> WhaleRuntime:
        return self.runtimes[self.primary_group_id]

    @property
    def ctx(self) -> GroupContext:
        return self.primary.ctx

    @property
    def contexts(self) -> dict[str, GroupContext]:
        return {gid: rt.ctx for gid, rt in self.runtimes.items()}

    async def handle_incoming(self, inc: IncomingMessage) -> None:
        """测试与离线回放入口：按群号直接路由给对应群的独立运行时。"""
        if inc.is_private:
            await self.primary.handle_incoming(inc)
            return
        target = self.runtimes.get(inc.group_id)
        if target is not None:
            await target.handle_incoming(inc)

    async def run_forever(self) -> None:
        queues: dict[str, asyncio.Queue[IncomingMessage]] = {
            gid: asyncio.Queue() for gid in self.runtimes
        }

        async def _consume(gid: str, rt: WhaleRuntime, q: asyncio.Queue[IncomingMessage]) -> None:
            while True:
                inc = await q.get()
                try:
                    await rt.handle_incoming(inc)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    print(f"[whale2][群 {gid}] 处理消息异常: {exc!r}", flush=True)
                finally:
                    q.task_done()

        self._bg_tasks = []
        for gid, rt in self.runtimes.items():
            self._bg_tasks.append(asyncio.create_task(_consume(gid, rt, queues[gid])))
            self._bg_tasks.extend(rt.scheduler.spawn_tasks())

        if self.web_console is not None:
            self.web_console.start_safe()

        mode_str = "影子模式（只看不发）" if self.settings.shadow_mode else "正式发言模式"
        brain_str = "单跳极速" if self.settings.single_hop else "两跳分离"
        groups_str = ", ".join(self.runtimes.keys())
        print(
            f"[whale2] 多群启动完成 | 模式={mode_str} | 大脑={brain_str} | "
            f"已托管群=[{groups_str}]（每群记忆物理隔离）| WS={self.settings.onebot_ws_url}",
            flush=True,
        )
        try:
            async for inc in self.channel.events():
                if inc.is_private:
                    await queues[self.primary_group_id].put(inc)
                elif inc.group_id in queues:
                    await queues[inc.group_id].put(inc)
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        pending = [t for t in self._bg_tasks if not t.done()]
        for t in pending:
            t.cancel()
        self._bg_tasks.clear()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if self.web_console is not None:
            self.web_console.stop()
        for rt in self.runtimes.values():
            await rt.aclose()
            if rt.link_cache is not None:
                rt.link_cache.close()
        for store in self._stores:
            store.close()


def build_multigroup_runtime(
    settings: Settings,
    *,
    channel: ChannelAdapter,
    instance_lock: SingleInstanceLock | None = None,
) -> tuple[MultiGroupRuntime, OpenAICompatClient, VisionCache]:
    """装配单进程多群运行时：主群保原路径零迁移，副群自动落盘隔离目录并共享核心 SOUL。"""
    llm = OpenAICompatClient(
        base_url=settings.llm_base_url,
        api_key=settings.llm_api_key,
        default_model=settings.fast_model,
        timeout_seconds=settings.llm_timeout_seconds,
        max_retries=1,
    )
    vision = VisionCache(
        settings.l0_db_path,
        llm_base_url=settings.llm_base_url,
        llm_api_key=settings.llm_api_key,
        vision_model=settings.vision_model,
        enabled=settings.vision_enabled,
    )

    group_ids = settings.all_group_ids
    if not group_ids:
        raise ValueError("未配置目标 QQ 群号（WHALE2_GROUP_ID）")
    primary_gid = group_ids[0]
    primary_soul_path = settings.workspace_dir / "SOUL.md"

    runtimes: dict[str, WhaleRuntime] = {}
    stores: list[L0Store] = []
    for idx, gid in enumerate(group_ids):
        is_primary = idx == 0
        g_settings = settings if is_primary else settings.for_group(gid)
        rt, l0 = _build_single_group_runtime(
            g_settings,
            channel=channel,
            llm=llm,
            vision=vision,
            shared_soul_path=None if is_primary else primary_soul_path,
            instance_lock=instance_lock if is_primary else None,
            enable_web_console=False,
        )
        runtimes[gid] = rt
        stores.append(l0)

    extra_ctxs = {gid: rt.ctx for gid, rt in runtimes.items() if gid != primary_gid}
    web_console = (
        LocalWebConsole(runtimes[primary_gid].ctx, extra_contexts=extra_ctxs)
        if settings.web_console_enabled
        else None
    )
    multi = MultiGroupRuntime(
        settings,
        channel,
        runtimes,
        stores,
        web_console=web_console,
    )
    return multi, llm, vision
