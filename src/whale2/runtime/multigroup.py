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
from whale2.runtime.owner_commands import (
    OWNER_MENU_TEXT,
    _APPROVE_PREFIXES,
    _MANUAL_HABIT_PREFIXES,
    _REJECT_PREFIXES,
    _extract_command_arg,
)
from whale2.runtime.telemetry import build_status_snapshot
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
                model=group_settings.effective_reply_model,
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
    sleep_llm.max_retries = max(2, int(getattr(sleep_llm, "max_retries", 1)))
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

    def _target_runtimes(self, maybe_group_id: str | None = None) -> list[tuple[str, WhaleRuntime]]:
        gid = (maybe_group_id or "").strip()
        if gid and gid in self.runtimes:
            return [(gid, self.runtimes[gid])]
        return list(self.runtimes.items())

    async def _reply_private(self, user_id: str, text: str) -> None:
        sender = getattr(self.channel, "send_private_message", None)
        if sender is None:
            return
        try:
            await sender(user_id, text)
        except Exception as exc:
            print(f"[owner] 私聊回包失败: {exc!r}", flush=True)

    def _format_multi_status(self, target_gid: str | None = None) -> str:
        targets = self._target_runtimes(target_gid)
        lines: list[str] = [f"🐋 已同时托管 {len(self.runtimes)} 个独立群聊："]
        for gid, rt in targets:
            snap = build_status_snapshot(rt.ctx)
            mode = "SHADOW（只看不发）" if snap.shadow_mode else "LIVE（正式发言）"
            mute_str = "已闭麦" if snap.muted else "正常开麦"
            pending = snap.memory.get("pending_habits_count", 0)
            habit_str = f"{snap.memory['habits_count']}条" + (f"(待审{pending})" if pending else "")
            lines.append(
                f"- 群 {gid}｜{mode}｜{mute_str}｜今日发言 {snap.quotas['sent_today']} 次｜"
                f"黑话 {snap.memory['jargon_count']} / 群友卡 {snap.memory['people_count']} / 习惯 {habit_str}"
            )
        first_snap = build_status_snapshot(targets[0][1].ctx)
        llm_state = (
            "正常"
            if first_snap.health.get("llm_ok", True)
            else f"异常(连错{first_snap.health.get('llm_consecutive_failures', 0)}次)"
        )
        qq_state = " / QQ已掉线" if first_snap.health.get("qq_online") is False else ""
        lines.append(f"健康：模型{llm_state}{qq_state}")
        lines.append("（指令默认同步作用于所有群；指令后加群号可单独控制某个群，发「？」看菜单）")
        return "\n".join(lines)

    async def _handle_private_command(self, inc: IncomingMessage) -> None:
        """平等管理所有已托管群的主人私聊遥控：不区分主次，默认全群生效，也可加群号单控。"""
        if inc.is_self:
            return
        if len(self.runtimes) <= 1:
            await self.primary.handle_incoming(inc)
            return
        if inc.user_id not in self.settings.owner_id_set:
            return
        text = (inc.text or "").strip()
        if not text:
            return
        parts = text.split()
        head = parts[0].lower()
        compact = "".join(parts).lower()
        opt_gid = parts[1].strip() if len(parts) > 1 and parts[1].strip() in self.runtimes else None

        if head in ("/status", "1", "状态", "查状态", "情况", "战报"):
            await self._reply_private(inc.user_id, self._format_multi_status(opt_gid))
            return

        if head in ("/mute", "2", "闭麦", "静音", "安静", "闭嘴"):
            targets = self._target_runtimes(opt_gid)
            for _gid, rt in targets:
                rt.ctx.muted = True
            scope = f"群 {opt_gid}" if opt_gid else f"全部 {len(targets)} 个群"
            await self._reply_private(
                inc.user_id, f"已将 {scope} 临时闭麦：只记聊天，不发群消息。回「3」或「开麦」恢复。"
            )
            return

        if head in ("/unmute", "3", "开麦", "解除静音", "恢复", "说话"):
            targets = self._target_runtimes(opt_gid)
            for _gid, rt in targets:
                rt.ctx.muted = False
            scope = f"群 {opt_gid}" if opt_gid else f"全部 {len(targets)} 个群"
            await self._reply_private(inc.user_id, f"已恢复 {scope} 的群里发言。")
            return

        if head in ("4", "影子", "影子模式", "只看不发") or compact in ("/shadowon", "shadowon"):
            targets = self._target_runtimes(opt_gid)
            if not opt_gid:
                self.settings.shadow_mode = True
            for _gid, rt in targets:
                rt.ctx.settings.shadow_mode = True
            scope = f"群 {opt_gid}" if opt_gid else f"全部 {len(targets)} 个群"
            await self._reply_private(
                inc.user_id, f"已将 {scope} 切到影子模式：只看不发。回「5」或「正式」切回。"
            )
            return

        if head in ("5", "正式", "正式模式", "真发", "实发") or compact in ("/shadowoff", "shadowoff"):
            targets = self._target_runtimes(opt_gid)
            if not opt_gid:
                self.settings.shadow_mode = False
            for _gid, rt in targets:
                rt.ctx.settings.shadow_mode = False
            scope = f"群 {opt_gid}" if opt_gid else f"全部 {len(targets)} 个群"
            await self._reply_private(inc.user_id, f"已将 {scope} 切到正式发言模式。")
            return

        if head == "/shadow":
            arg = parts[1].lower() if len(parts) > 1 else ""
            if arg in ("on", "off"):
                flag = arg == "on"
                self.settings.shadow_mode = flag
                for rt in self.runtimes.values():
                    rt.ctx.settings.shadow_mode = flag
                label = "影子模式：只看不发" if flag else "正式发言模式"
                await self._reply_private(inc.user_id, f"已将全部 {len(self.runtimes)} 个群切到{label}。")
            else:
                await self._reply_private(inc.user_id, "直接回「4 / 影子」或「5 / 正式」就行～")
            return

        if head in ("/sleep", "6", "整理", "睡眠整理", "记忆整理", "记笔记"):
            targets = self._target_runtimes(opt_gid)
            summaries: list[str] = []
            for gid, rt in targets:
                res = await rt.scheduler.run_manual_sleep()
                summaries.append(f"[群 {gid}] {res}")
            await self._reply_private(inc.user_id, "\n".join(summaries))
            return

        if head in ("7", "待审", "待审习惯", "习惯", "/pending", "/habits"):
            targets = self._target_runtimes(opt_gid)
            blocks: list[str] = []
            for gid, rt in targets:
                blocks.append(f"【群 {gid}】\n{rt.owner_router._format_pending_habits_text()}")
            await self._reply_private(inc.user_id, "\n\n".join(blocks))
            return

        if (approve_arg := _extract_command_arg(text, _APPROVE_PREFIXES)) is not None:
            await self._reply_private(inc.user_id, self._handle_multi_habit_decision(approve_arg, approve=True))
            return

        if (reject_arg := _extract_command_arg(text, _REJECT_PREFIXES)) is not None:
            await self._reply_private(inc.user_id, self._handle_multi_habit_decision(reject_arg, approve=False))
            return

        if (manual_arg := _extract_command_arg(text, _MANUAL_HABIT_PREFIXES)) is not None:
            tokens = manual_arg.split(maxsplit=1)
            if len(tokens) == 2 and tokens[0] in self.runtimes:
                gid, rule = tokens[0], tokens[1].strip()
                res = self.runtimes[gid].owner_router._handle_add_manual_habit(rule)
                await self._reply_private(inc.user_id, f"[群 {gid}] {res}")
            else:
                added_groups: list[str] = []
                for gid, rt in self.runtimes.items():
                    ws = rt.ctx.workspace
                    if ws is not None and ws.add_manual_habit(manual_arg.strip()):
                        added_groups.append(gid)
                if added_groups:
                    await self._reply_private(
                        inc.user_id,
                        f"已为 {len(added_groups)} 个群记住新习惯（{', '.join(added_groups)}）：{manual_arg.strip()}",
                    )
                else:
                    await self._reply_private(inc.user_id, "这条习惯已存在或内容无效，未重复写入。")
            return

        await self._reply_private(
            inc.user_id,
            OWNER_MENU_TEXT
            + f"\n\n（当前已同时托管 {len(self.runtimes)} 个平等群聊，指令默认对全部群生效；指令后加群号可单独控制）",
        )

    def _handle_multi_habit_decision(self, raw_arg: str, *, approve: bool) -> str:
        tokens = raw_arg.split(maxsplit=1)
        if len(tokens) == 2 and tokens[0] in self.runtimes:
            gid, hid = tokens[0], tokens[1]
            router = self.runtimes[gid].owner_router
            msg = router._handle_approve_habit(hid) if approve else router._handle_reject_habit(hid)
            return f"[群 {gid}] {msg}"
        for gid, rt in self.runtimes.items():
            ws = rt.ctx.workspace
            if ws is None:
                continue
            resolved = rt.owner_router._resolve_pending_id(raw_arg)
            if not resolved:
                continue
            item = ws.approve_pending_habit(resolved) if approve else ws.reject_pending_habit(resolved)
            if item is not None:
                verb = "已采纳并写入 HABITS.md" if approve else "已驳回并移除"
                return f"[群 {gid}] {verb} [{item.habit_id}]：{item.rule}"
        return f"所有群中都未找到待审习惯「{raw_arg}」，回「7 / 待审」查看编号。"

    async def handle_incoming(self, inc: IncomingMessage) -> None:
        """测试与离线回放入口：按群号直接路由给对应群的独立运行时。"""
        if inc.is_private:
            await self._handle_private_command(inc)
            return
        target = self.runtimes.get(inc.group_id)
        if target is not None:
            await target.handle_incoming(inc)

    async def run_forever(self) -> None:
        queues: dict[str, asyncio.Queue[IncomingMessage]] = {
            gid: asyncio.Queue() for gid in self.runtimes
        }
        private_q: asyncio.Queue[IncomingMessage] = asyncio.Queue()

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

        async def _consume_private() -> None:
            while True:
                inc = await private_q.get()
                try:
                    await self._handle_private_command(inc)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    print(f"[whale2][私聊遥控] 处理异常: {exc!r}", flush=True)
                finally:
                    private_q.task_done()

        self._bg_tasks = [asyncio.create_task(_consume_private())]
        primary_rt = self.primary
        primary_rt.scheduler.peer_health_monitors = [
            rt.ctx.health for gid, rt in self.runtimes.items() if gid != self.primary_group_id
        ]
        for gid, rt in self.runtimes.items():
            self._bg_tasks.append(asyncio.create_task(_consume(gid, rt, queues[gid])))
            self._bg_tasks.extend(
                rt.scheduler.spawn_tasks(enable_health_probe=(gid == self.primary_group_id))
            )

        if self.web_console is not None:
            self.web_console.start_safe()

        mode_str = "影子模式（只看不发）" if self.settings.shadow_mode else "正式发言模式"
        brain_str = "单跳极速" if self.settings.single_hop else "两跳分离"
        groups_str = ", ".join(self.runtimes.keys())
        print(
            f"[whale2] 多群启动完成 | 模式={mode_str} | 大脑={brain_str} | "
            f"已托管群=[{groups_str}]（所有群平等在线、记忆物理隔离）| WS={self.settings.onebot_ws_url}",
            flush=True,
        )
        try:
            async for inc in self.channel.events():
                if inc.is_private:
                    await private_q.put(inc)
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
        g_settings = settings.for_group(gid)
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
