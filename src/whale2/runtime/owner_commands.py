from __future__ import annotations

from collections.abc import Awaitable, Callable

from whale2.channel.onebot11 import ChannelAdapter, IncomingMessage
from whale2.runtime.context import GroupContext
from whale2.runtime.telemetry import build_status_snapshot

# 零记忆负担的主人私聊遥控菜单：随便发什么（如「菜单」「？」「在吗」）立刻弹卡片，直接回数字或中文就行
OWNER_MENU_TEXT = (
    "🐋 鲸鲸遥控面板（直接回数字或中文，不用背命令）：\n"
    "1 / 状态  → 查看运行模式、今日发言与记忆台\n"
    "2 / 闭麦  → 临时静音（只记聊天，不发群消息）\n"
    "3 / 开麦  → 恢复群里发言\n"
    "4 / 影子  → 切到影子模式（只看不发）\n"
    "5 / 正式  → 切到正式发言模式\n"
    "6 / 整理  → 立刻做一次离线记忆整理\n"
    "7 / 待审  → 查看待审习惯（可回「采纳 h1」「驳回 h1」）\n"
    "记习惯 <内容> → 直接新增一条生效习惯"
)

_APPROVE_PREFIXES = ("/approve", "采纳", "通过", "同意")
_REJECT_PREFIXES = ("/reject", "驳回", "拒绝", "丢弃", "删除待审")
_MANUAL_HABIT_PREFIXES = ("/habit", "记习惯", "加习惯", "新增习惯")


def _extract_command_arg(text: str, prefixes: tuple[str, ...]) -> str | None:
    """若文本匹配任一指令前缀，返回其后的参数内容（保留参数内空格）；不匹配返回 None。"""
    stripped = text.strip()
    lowered = stripped.lower()
    for prefix in prefixes:
        if lowered == prefix:
            return ""
        if lowered.startswith(prefix):
            rest = stripped[len(prefix) :]
            if prefix.startswith("/"):
                if not rest[0].isspace():
                    continue
                return rest.strip()
            # 中文前缀支持空格、冒号或紧跟编号（如「采纳 h1」「采纳h1」「记习惯：xxx」）
            return rest.lstrip(" ：:\t").strip()
    return None


class OwnerCommandRouter:
    """
    主人私聊遥控路由器：
    - 仅白名单 owner_id_set 可触发；陌生人私聊完全静默不回包、不改状态；
    - 支持数字（1-6）、自然中文与传统斜杠命令，并提供统一的主人告警推送出口。
    """

    def __init__(
        self,
        ctx: GroupContext,
        channel: ChannelAdapter,
        *,
        run_manual_sleep: Callable[[], Awaitable[str]],
    ) -> None:
        self.ctx = ctx
        self.channel = channel
        self._run_manual_sleep = run_manual_sleep

    def status_text(self) -> str:
        snap = build_status_snapshot(self.ctx)
        mode = "SHADOW（只看不发）" if snap.shadow_mode else "LIVE（正式发言）"
        mute_text = "是（只记 L0 不发群）" if snap.muted else "否"
        llm_state = (
            "正常"
            if snap.health.get("llm_ok", True)
            else f"异常(连错{snap.health.get('llm_consecutive_failures', 0)}次)"
        )
        sleep_state = str(snap.health.get("last_sleep_status") or "尚未运行")
        checkin_state = str(snap.health.get("last_checkin_status") or "尚未检查")
        pending_habits = snap.memory.get("pending_habits_count", 0)
        habits_line = f"相处习惯：{snap.memory['habits_count']} 条"
        if pending_habits:
            habits_line += f"（待审 {pending_habits} 条）"
        qq_state = " / QQ已掉线" if snap.health.get("qq_online") is False else ""
        return "\n".join(
            [
                f"模式：{mode}",
                f"静音：{mute_text}",
                f"今日发言：{snap.quotas['sent_today']} 次",
                f"记忆台黑话：{snap.memory['jargon_count']} 条",
                f"群友卡：{snap.memory['people_count']} 张",
                habits_line,
                f"健康：模型{llm_state}{qq_state} / 睡眠：{sleep_state} / 签到：{checkin_state}",
            ]
        )

    async def reply_private(self, user_id: str, text: str) -> None:
        sender = getattr(self.channel, "send_private_message", None)
        if sender is None:
            return
        try:
            await sender(user_id, text)
        except Exception as exc:
            print(f"[owner] 私聊回包失败: {exc!r}", flush=True)

    async def notify_owners(self, alert_text: str | None) -> None:
        """向白名单主人发送私聊告警并同步打控制台日志。"""
        if not alert_text:
            return
        print(f"[alert] {alert_text}", flush=True)
        for owner_id in sorted(self.ctx.settings.owner_id_set):
            await self.reply_private(owner_id, alert_text)

    def _format_pending_habits_text(self) -> str:
        ws = self.ctx.workspace
        if ws is None:
            return "记忆台未挂载，无法查看待审习惯。"
        pending = ws.load_pending_habits()
        active_count = len(ws.load_habits())
        if not pending:
            return (
                f"当前没有待审习惯（已生效 {active_count} 条）。\n"
                "可用「记习惯 <内容>」直接新增一条生效习惯。"
            )
        lines = [f"📝 待审相处习惯（共 {len(pending)} 条，已生效 {active_count} 条）："]
        for item in pending:
            row = f"- [{item.habit_id}] {item.rule}"
            meta: list[str] = []
            if item.created_date:
                meta.append(item.created_date)
            if item.evidence:
                snippet = item.evidence[:48] + ("…" if len(item.evidence) > 48 else "")
                meta.append(f"证据：{snippet}")
            if meta:
                row += f"（{' | '.join(meta)}）"
            lines.append(row)
        lines.append("回「采纳 h1」合并生效，回「驳回 h1」丢弃。")
        return "\n".join(lines)

    def _resolve_pending_id(self, raw_id: str) -> str:
        cleaned = raw_id.strip().strip("[]#").strip()
        ws = self.ctx.workspace
        if not cleaned or ws is None:
            return cleaned
        pending_ids = {item.habit_id.lower() for item in ws.load_pending_habits()}
        if cleaned.lower() in pending_ids:
            return cleaned
        if cleaned.isdigit() and f"h{cleaned}" in pending_ids:
            return f"h{cleaned}"
        return cleaned

    def _handle_approve_habit(self, raw_arg: str) -> str:
        ws = self.ctx.workspace
        if ws is None:
            return "记忆台未挂载，无法审批习惯。"
        target_id = self._resolve_pending_id(raw_arg)
        if not target_id:
            return "请带上待审编号，例如「采纳 h1」（回「7 / 待审」查看编号）。"
        approved = ws.approve_pending_habit(target_id)
        if approved is None:
            return f"未找到待审习惯「{raw_arg}」，回「7 / 待审」查看当前编号。"
        return f"已采纳 [{approved.habit_id}] 并写入 HABITS.md：{approved.rule}"

    def _handle_reject_habit(self, raw_arg: str) -> str:
        ws = self.ctx.workspace
        if ws is None:
            return "记忆台未挂载，无法审批习惯。"
        target_id = self._resolve_pending_id(raw_arg)
        if not target_id:
            return "请带上待审编号，例如「驳回 h1」（回「7 / 待审」查看编号）。"
        rejected = ws.reject_pending_habit(target_id)
        if rejected is None:
            return f"未找到待审习惯「{raw_arg}」，回「7 / 待审」查看当前编号。"
        return f"已驳回并移除 [{rejected.habit_id}]：{rejected.rule}"

    def _handle_add_manual_habit(self, rule_text: str) -> str:
        ws = self.ctx.workspace
        if ws is None:
            return "记忆台未挂载，无法记录习惯。"
        clean = rule_text.strip()
        if not clean:
            return "请写上习惯内容，例如「记习惯 以后别整句重复群友开头」。"
        if ws.add_manual_habit(clean):
            return f"已记住新习惯并写入 HABITS.md：{clean}"
        return "这条习惯已存在或内容无效，未重复写入。"

    async def handle(self, inc: IncomingMessage) -> bool:
        if inc.user_id not in self.ctx.settings.owner_id_set:
            return False
        text = (inc.text or "").strip()
        if not text:
            return False
        parts = text.split()
        head = parts[0].lower()
        compact = "".join(parts).lower()

        if head in ("/status", "1", "状态", "查状态", "情况", "战报"):
            await self.reply_private(
                inc.user_id,
                self.status_text() + "\n（发「菜单」或「？」查看全部遥控选项）",
            )
        elif head in ("/mute", "2", "闭麦", "静音", "安静", "闭嘴"):
            self.ctx.muted = True
            await self.reply_private(
                inc.user_id, "已临时闭麦：只记聊天，不发群消息。回「3」或「开麦」恢复。"
            )
        elif head in ("/unmute", "3", "开麦", "解除静音", "恢复", "说话"):
            self.ctx.muted = False
            await self.reply_private(inc.user_id, "已恢复群里发言。")
        elif head in ("4", "影子", "影子模式", "只看不发") or compact in ("/shadowon", "shadowon"):
            self.ctx.settings.shadow_mode = True
            await self.reply_private(
                inc.user_id, "已切到影子模式：只看不发。回「5」或「正式」切回。"
            )
        elif head in ("5", "正式", "正式模式", "真发", "实发") or compact in (
            "/shadowoff",
            "shadowoff",
        ):
            self.ctx.settings.shadow_mode = False
            await self.reply_private(inc.user_id, "已切到正式发言模式。")
        elif head == "/shadow":
            arg = parts[1].lower() if len(parts) > 1 else ""
            if arg == "on":
                self.ctx.settings.shadow_mode = True
                await self.reply_private(inc.user_id, "已切到影子模式：只看不发。")
            elif arg == "off":
                self.ctx.settings.shadow_mode = False
                await self.reply_private(inc.user_id, "已切到正式发言模式。")
            else:
                await self.reply_private(inc.user_id, "直接回「4 / 影子」或「5 / 正式」就行～")
        elif head in ("/sleep", "6", "整理", "睡眠整理", "记忆整理", "记笔记"):
            await self.reply_private(inc.user_id, await self._run_manual_sleep())
        elif head in ("7", "待审", "待审习惯", "习惯", "/pending", "/habits"):
            await self.reply_private(inc.user_id, self._format_pending_habits_text())
        elif (approve_arg := _extract_command_arg(text, _APPROVE_PREFIXES)) is not None:
            await self.reply_private(inc.user_id, self._handle_approve_habit(approve_arg))
        elif (reject_arg := _extract_command_arg(text, _REJECT_PREFIXES)) is not None:
            await self.reply_private(inc.user_id, self._handle_reject_habit(reject_arg))
        elif (manual_arg := _extract_command_arg(text, _MANUAL_HABIT_PREFIXES)) is not None:
            await self.reply_private(inc.user_id, self._handle_add_manual_habit(manual_arg))
        else:
            await self.reply_private(inc.user_id, OWNER_MENU_TEXT)
        return True
