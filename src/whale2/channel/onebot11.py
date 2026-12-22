from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Iterable, Protocol

import websockets

_CQ_AT_RE = re.compile(r"\[CQ:at,qq=(\d+)[^\]]*\]")
_CQ_REPLY_RE = re.compile(r"\[CQ:reply,id=([^,\]]+)[^\]]*\]")
_CQ_IMAGE_URL_RE = re.compile(r"\[CQ:image,[^\]]*url=([^,\]]+)[^\]]*\]")
_CQ_FORWARD_RE = re.compile(r"\[CQ:forward,id=([^,\]]+)[^\]]*\]")
_CQ_ANY_RE = re.compile(r"\[CQ:[^\]]+\]")
_SPACE_RE = re.compile(r"\s+")


def _clean_card_text(value: object) -> str:
    if value is None:
        return ""
    return _SPACE_RE.sub(" ", str(value)).strip()


def _summarize_json_card(raw_json: str) -> str | None:
    """
    容错解析 OneBot 11 ``type == "json"`` 段的 ``data.data``，提取 B 站/音乐/
    小程序分享卡片摘要；任何坏 JSON 或空内容静默返回 None。
    """
    try:
        payload = json.loads(raw_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None

    prompt = _clean_card_text(payload.get("prompt"))
    title = desc = tag = ""
    meta = payload.get("meta")
    if isinstance(meta, dict):
        for item in meta.values():
            if not isinstance(item, dict):
                continue
            title = title or _clean_card_text(item.get("title"))
            desc = desc or _clean_card_text(item.get("desc") or item.get("description"))
            tag = tag or _clean_card_text(item.get("tag") or item.get("source"))
            if title or desc:
                break

    if not (prompt or title or desc):
        return None
    body = title or desc or prompt
    if tag and tag not in body:
        body = f"{tag}：{body}"
    if desc and desc != body and desc not in body and len(body) < 100:
        body = f"{body}（{desc}）"
    return f"[分享卡片] {body}"[:120]


@dataclass
class IncomingMessage:
    """平台无关的统一入群消息模型（可无缝适配 OneBot 11 / Milky / Satori）。"""

    msg_id: str
    group_id: str
    user_id: str
    nickname: str
    text: str
    ts_ms: int
    is_self: bool = False
    mentions: list[str] = field(default_factory=list)
    reply_to: str | None = None
    image_urls: list[str] = field(default_factory=list)
    forward_ids: list[str] = field(default_factory=list)
    card_summary: str | None = None
    is_private: bool = False


class ChannelAdapter(Protocol):
    def events(self) -> AsyncIterator[IncomingMessage]: ...
    async def send_group_message(
        self,
        group_id: str,
        text: str,
        *,
        reply_to: str | None = None,
    ) -> str | None: ...
    async def send_group_voice(
        self,
        group_id: str,
        audio_path: Path,
    ) -> str | None: ...
    async def send_group_image(
        self,
        group_id: str,
        image_path: Path,
    ) -> str | None: ...
    async def send_private_message(self, user_id: str, text: str) -> str | None: ...
    async def close(self) -> None: ...


class _MessageDeduper:
    """30 分钟内存去重器（继承 1.0 精华，防止协议端断线重推同一条消息）。"""

    def __init__(self, ttl_seconds: float = 1800.0, max_size: int = 4096) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_size = max_size
        self._seen: OrderedDict[str, float] = OrderedDict()

    def seen_or_add(self, key: str) -> bool:
        now = time.monotonic()
        while self._seen:
            oldest_k, oldest_t = next(iter(self._seen.items()))
            if now - oldest_t > self.ttl_seconds or len(self._seen) > self.max_size:
                self._seen.popitem(last=False)
            else:
                break
        if key in self._seen:
            return True
        self._seen[key] = now
        return False


def parse_onebot_event(raw: dict[str, Any], *, self_id: str) -> IncomingMessage | None:
    """将 OneBot 11 群聊 / 私聊消息事件（兼容数组段与 CQ 码字符串）转为 IncomingMessage。"""
    if raw.get("post_type") != "message":
        return None
    message_type = str(raw.get("message_type") or "").strip()
    if message_type not in ("group", "private"):
        return None
    is_private = message_type == "private"

    group_id = "" if is_private else str(raw.get("group_id") or "").strip()
    user_id = str(raw.get("user_id") or "").strip()
    msg_id = str(raw.get("message_id") or "").strip()
    if not user_id or not msg_id:
        return None
    if not is_private and not group_id:
        return None

    sender = raw.get("sender") or {}
    nickname = str(sender.get("card") or sender.get("nickname") or user_id).strip()
    ts_sec = raw.get("time")
    ts_ms = int(ts_sec * 1000) if isinstance(ts_sec, (int, float)) else int(time.time() * 1000)

    mentions: list[str] = []
    reply_to: str | None = None
    image_urls: list[str] = []
    forward_ids: list[str] = []
    card_summary: str | None = None
    text_parts: list[str] = []

    message_field = raw.get("message")
    if isinstance(message_field, list):
        for seg in message_field:
            if not isinstance(seg, dict):
                continue
            seg_type = seg.get("type")
            seg_data = seg.get("data") or {}
            if seg_type == "text":
                text_parts.append(str(seg_data.get("text") or ""))
            elif seg_type == "at":
                qq = str(seg_data.get("qq") or "").strip()
                if qq:
                    mentions.append(qq)
            elif seg_type == "reply":
                rid = str(seg_data.get("id") or "").strip()
                if rid:
                    reply_to = rid
            elif seg_type == "image":
                url = str(seg_data.get("url") or seg_data.get("file") or "").strip()
                if url:
                    image_urls.append(url)
            elif seg_type == "forward":
                fid = str(seg_data.get("id") or "").strip()
                if fid:
                    forward_ids.append(fid)
            elif seg_type == "json":
                raw_card = seg_data.get("data")
                if isinstance(raw_card, dict):
                    raw_card = json.dumps(raw_card, ensure_ascii=False)
                if isinstance(raw_card, str):
                    card_summary = card_summary or _summarize_json_card(raw_card)
            elif seg_type == "mface":
                mface_summary = _clean_card_text(seg_data.get("summary"))
                if mface_summary:
                    text_parts.append(mface_summary)
            elif seg_type == "face":
                raw_face = seg_data.get("raw")
                face_label = ""
                if isinstance(raw_face, dict):
                    face_label = _clean_card_text(raw_face.get("faceText") or raw_face.get("text"))
                if not face_label:
                    face_label = _clean_card_text(seg_data.get("text"))
                if face_label:
                    cleaned_face = face_label.lstrip("/")
                    if cleaned_face:
                        text_parts.append(f"[{cleaned_face}]")
        clean_text = "".join(text_parts).strip()
    else:
        raw_str = str(raw.get("raw_message") or message_field or "")
        mentions.extend(_CQ_AT_RE.findall(raw_str))
        rm = _CQ_REPLY_RE.search(raw_str)
        if rm:
            reply_to = rm.group(1)
        image_urls.extend(_CQ_IMAGE_URL_RE.findall(raw_str))
        forward_ids.extend(_CQ_FORWARD_RE.findall(raw_str))
        clean_text = _CQ_ANY_RE.sub("", raw_str).strip()

    return IncomingMessage(
        msg_id=msg_id,
        group_id=group_id,
        user_id=user_id,
        nickname=nickname,
        text=clean_text,
        ts_ms=ts_ms,
        is_self=(user_id == self_id),
        mentions=mentions,
        reply_to=reply_to,
        image_urls=image_urls,
        forward_ids=forward_ids,
        card_summary=card_summary,
        is_private=is_private,
    )


def _extract_node_text(node: dict[str, Any]) -> str:
    """从合并转发节点抽取纯文本，兼容数组段 / CQ 码 / 嵌套 data 三种形态。"""
    content = node.get("content")
    if content is None:
        content = node.get("message")
    if content is None:
        content = node.get("data")
    if isinstance(content, str):
        return _CQ_ANY_RE.sub("", content).strip()
    if isinstance(content, list):
        chunks: list[str] = []
        for seg in content:
            if not isinstance(seg, dict):
                continue
            if seg.get("type") == "text":
                chunks.append(str((seg.get("data") or {}).get("text") or ""))
        return "".join(chunks).strip()
    if isinstance(content, dict):
        return _extract_node_text(content)
    return ""


class OneBot11Client:
    """
    极薄 OneBot 11 正向 WebSocket 客户端（兼容 LLBot / SnowLuma 等所有 OB11 实现）：
    - 自动断线重连（2s → 5s → 15s → 30s 退避）
    - 30 分钟消息去重
    - 仅关心群消息事件与 send_group_msg 动作
    """

    def __init__(
        self,
        ws_url: str,
        *,
        self_id: str,
        access_token: str = "",
        target_group_id: str | None = None,
        target_group_ids: Iterable[str] | None = None,
    ) -> None:
        self.ws_url = ws_url
        self.self_id = self_id
        self.access_token = access_token
        self.target_group_id = target_group_id
        allowed: set[str] = set()
        if target_group_id and str(target_group_id).strip():
            allowed.add(str(target_group_id).strip())
        if target_group_ids is not None:
            for gid in target_group_ids:
                cleaned = str(gid or "").strip()
                if cleaned:
                    allowed.add(cleaned)
        self.target_group_ids = allowed
        self._deduper = _MessageDeduper()
        self._ws: Any = None
        self._closed = False
        self._send_lock = asyncio.Lock()
        self._pending_calls: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._echo_seq = 0

    @property
    def is_connected(self) -> bool:
        return self._ws is not None

    def _fail_pending_calls(self, reason: str) -> None:
        for fut in list(self._pending_calls.values()):
            if not fut.done():
                fut.set_exception(RuntimeError(reason))
        self._pending_calls.clear()

    async def close(self) -> None:
        self._closed = True
        self._fail_pending_calls("OneBot 11 client closed")
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None

    async def events(self) -> AsyncIterator[IncomingMessage]:
        backoffs = (2.0, 5.0, 15.0, 30.0)
        attempt = 0
        headers = (
            {"Authorization": f"Bearer {self.access_token}"}
            if self.access_token
            else None
        )

        while not self._closed:
            try:
                async with websockets.connect(
                    self.ws_url,
                    additional_headers=headers,
                    ping_interval=20,
                    ping_timeout=20,
                ) as ws:
                    self._ws = ws
                    attempt = 0
                    print(f"[channel] 已连接 OneBot 11: {self.ws_url}", flush=True)
                    async for raw_frame in ws:
                        if self._closed:
                            break
                        if not isinstance(raw_frame, str):
                            continue
                        try:
                            payload = json.loads(raw_frame)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(payload, dict):
                            continue
                        # 先处理动作回包：带 echo 的帧唤醒对应 Future，绝不当作消息事件
                        echo = payload.get("echo")
                        if echo is not None:
                            pending = self._pending_calls.get(str(echo))
                            if pending is not None and not pending.done():
                                pending.set_result(payload)
                            continue
                        msg = parse_onebot_event(payload, self_id=self.self_id)
                        if msg is None:
                            continue
                        # 私聊一律放行（由运行时做主人白名单校验）；群聊按目标群白名单过滤
                        if (
                            self.target_group_ids
                            and not msg.is_private
                            and msg.group_id not in self.target_group_ids
                        ):
                            continue
                        dedup_key = (
                            f"p:{msg.user_id}:{msg.msg_id}"
                            if msg.is_private
                            else f"g:{msg.group_id}:{msg.msg_id}"
                        )
                        if self._deduper.seen_or_add(dedup_key):
                            continue
                        yield msg
                    self._ws = None
                    self._fail_pending_calls("OneBot 11 disconnected")
                    if not self._closed:
                        await asyncio.sleep(backoffs[0])
            except asyncio.CancelledError:
                self._fail_pending_calls("OneBot 11 event loop cancelled")
                break
            except Exception as exc:
                self._ws = None
                self._fail_pending_calls(f"OneBot 11 disconnected: {exc!r}")
                if self._closed:
                    break
                delay = backoffs[min(attempt, len(backoffs) - 1)]
                attempt += 1
                print(
                    f"[channel] 连接断开({exc!r})，{delay:.0f}s 后重连 {self.ws_url}",
                    flush=True,
                )
                await asyncio.sleep(delay)

    async def call_action(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 4.0,
    ) -> dict[str, Any] | None:
        """发送 OneBot 11 动作并等待同 echo 回包；未连接或超时一律静默返回 None。"""
        if self._ws is None:
            return None
        self._echo_seq += 1
        echo = f"whale2_call_{int(time.time() * 1000)}_{self._echo_seq}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_calls[echo] = fut
        try:
            async with self._send_lock:
                await self._ws.send(
                    json.dumps(
                        {"action": action, "params": params or {}, "echo": echo},
                        ensure_ascii=False,
                    )
                )
            return await asyncio.wait_for(fut, timeout=timeout)
        except Exception:
            return None
        finally:
            self._pending_calls.pop(echo, None)

    async def get_forward_summary(
        self,
        forward_id: str,
        *,
        max_nodes: int = 5,
    ) -> str | None:
        """拉取合并转发前 max_nodes 个节点，压成 ≤160 字一行摘要；失败静默 None。"""
        if not forward_id:
            return None
        resp = await self.call_action(
            "get_forward_msg",
            {"message_id": str(forward_id), "id": str(forward_id)},
            timeout=4.0,
        )
        if not resp:
            return None
        data = resp.get("data")
        if not isinstance(data, dict):
            return None
        nodes = data.get("messages") or data.get("message") or []
        if not isinstance(nodes, list):
            return None
        parts: list[str] = []
        for node in nodes[:max_nodes]:
            if not isinstance(node, dict):
                continue
            text = _extract_node_text(node)
            if not text:
                continue
            sender = node.get("sender") or {}
            name = str(sender.get("card") or sender.get("nickname") or "").strip()
            parts.append(f"{name}：{text}" if name else text)
        if not parts:
            return None
        return " / ".join(parts)[:160]

    @staticmethod
    def _assert_send_ok(resp: dict[str, Any] | None, *, kind: str) -> str | None:
        if resp is None:
            raise RuntimeError(f"{kind}发送等待协议端回包超时")
        retcode = resp.get("retcode")
        status = str(resp.get("status") or "").lower()
        if status == "failed" or retcode != 0:
            wording = resp.get("wording") or resp.get("msg") or resp
            raise RuntimeError(f"协议端拒绝{kind}发送(retcode={retcode}): {wording}")
        # echo 只标识请求。只有平台返回的 message_id 能被后续群友引用。
        data = resp.get("data")
        msg_id = data.get("message_id") if isinstance(data, dict) else None
        return str(msg_id).strip() if msg_id is not None else None

    async def get_online_status(self, *, timeout: float = 4.0) -> tuple[bool | None, str | None]:
        """主动探测 OneBot 11 get_status，识别「端口通但 QQ 已掉线(online=false)」的假绿灯。"""
        if self._ws is None:
            return None, "OneBot 11 WebSocket 未连接"
        resp = await self.call_action("get_status", {}, timeout=timeout)
        if resp is None:
            return None, "OneBot get_status 等待回包超时"
        data = resp.get("data")
        if isinstance(data, dict) and "online" in data:
            if bool(data.get("online")):
                return True, None
            return False, "QQ 已离线（OneBot get_status online=false）"
        retcode = resp.get("retcode")
        status = str(resp.get("status") or "").lower()
        if status == "failed" or (retcode is not None and retcode != 0):
            wording = resp.get("wording") or resp.get("msg") or resp
            return False, f"OneBot 状态异常(retcode={retcode}): {wording}"
        return True, None

    async def get_group_list(self, *, timeout: float = 5.0) -> list[dict[str, Any]]:
        """拉取机器人当前已加入的 QQ 群列表（供管理台点选添加群聊，无需手抄群号）。"""
        if self._ws is None:
            return []
        resp = await self.call_action("get_group_list", {}, timeout=timeout)
        if not isinstance(resp, dict):
            return []
        raw = resp.get("data")
        if not isinstance(raw, list):
            return []
        groups: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            gid = str(item.get("group_id") or "").strip()
            if not gid:
                continue
            groups.append(
                {
                    "group_id": gid,
                    "group_name": str(item.get("group_name") or "").strip(),
                    "member_count": int(item.get("member_count") or 0),
                }
            )
        return groups

    async def get_group_member_list(
        self,
        group_id: str,
        *,
        timeout: float = 6.0,
    ) -> list[dict[str, str]]:
        """拉取指定群成员列表（供管理台一键挑选同群其他机器人，避免手抄 QQ 号与昵称）。"""
        if self._ws is None or not str(group_id or "").strip():
            return []
        gid = str(group_id).strip()
        params = {"group_id": int(gid) if gid.isdigit() else gid}
        resp = await self.call_action("get_group_member_list", params, timeout=timeout)
        if not isinstance(resp, dict):
            return []
        raw = resp.get("data")
        if not isinstance(raw, list):
            return []
        members: list[dict[str, str]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            uid = str(item.get("user_id") or "").strip()
            if not uid or uid == self.self_id:
                continue
            card = str(item.get("card") or "").strip()
            nick = str(item.get("nickname") or "").strip()
            members.append(
                {
                    "user_id": uid,
                    "name": card or nick or uid,
                    "nickname": nick,
                    "card": card,
                }
            )
        return members

    async def send_group_message(
        self,
        group_id: str,
        text: str,
        *,
        reply_to: str | None = None,
    ) -> str | None:
        if self._ws is None:
            raise RuntimeError("OneBot 11 WebSocket 未连接，无法发送消息")
        segments: list[dict[str, Any]] = []
        if reply_to:
            segments.append({"type": "reply", "data": {"id": str(reply_to)}})
        segments.append({"type": "text", "data": {"text": text}})

        params = {
            "group_id": int(group_id) if group_id.isdigit() else group_id,
            "message": segments,
        }
        resp = await self.call_action("send_group_msg", params, timeout=8.0)
        return self._assert_send_ok(resp, kind="文字")

    async def send_group_image(
        self,
        group_id: str,
        image_path: Path,
    ) -> str | None:
        if self._ws is None:
            raise RuntimeError("OneBot 11 WebSocket 未连接，无法发送图片")
        # 优先使用 base64:// 直传图片字节，兼容 Docker / WSL2 / 远程协议端等跨容器沙箱环境
        file_ref = image_path.resolve().as_uri()
        if image_path.is_file():
            b64 = base64.b64encode(image_path.read_bytes()).decode("ascii")
            file_ref = f"base64://{b64}"
        params = {
            "group_id": int(group_id) if group_id.isdigit() else group_id,
            "message": [
                {
                    "type": "image",
                    "data": {"file": file_ref},
                }
            ],
        }
        resp = await self.call_action("send_group_msg", params, timeout=8.0)
        return self._assert_send_ok(resp, kind="图片")

    async def send_private_message(self, user_id: str, text: str) -> str | None:
        if self._ws is None:
            raise RuntimeError("OneBot 11 WebSocket 未连接，无法发送私聊消息")
        echo = f"whale2_private_{int(time.time() * 1000)}"
        action = {
            "action": "send_private_msg",
            "params": {
                "user_id": int(user_id) if user_id.isdigit() else user_id,
                "message": [{"type": "text", "data": {"text": text}}],
            },
            "echo": echo,
        }
        async with self._send_lock:
            await self._ws.send(json.dumps(action, ensure_ascii=False))
        return echo

    async def send_group_voice(
        self,
        group_id: str,
        audio_path: Path,
    ) -> str | None:
        if self._ws is None:
            raise RuntimeError("OneBot 11 WebSocket 未连接，无法发送语音")
        # 优先使用 base64:// 直传音频字节，避免 LLBot 跨目录/权限读取 file:/// 失败；
        # 并通过 call_action 等待回包确认，若协议端转码/发送失败立刻抛错供上层降级为文字。
        file_ref = audio_path.resolve().as_uri()
        if audio_path.is_file():
            b64 = base64.b64encode(audio_path.read_bytes()).decode("ascii")
            file_ref = f"base64://{b64}"
        params = {
            "group_id": int(group_id) if group_id.isdigit() else group_id,
            "message": [{"type": "record", "data": {"file": file_ref}}],
        }
        resp = await self.call_action("send_group_msg", params, timeout=8.0)
        return self._assert_send_ok(resp, kind="语音")
