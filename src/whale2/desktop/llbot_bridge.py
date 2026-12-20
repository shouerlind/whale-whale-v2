"""无头 LLBot（LuckyLilliaBot）静默启动解析与本机回环登录桥接。

负责两件事：
1. 自动识别本地 LLBot 目录中的 `bin/llbot/llbot.js` 与 `node.exe`，用无窗口参数
   `--webui-port` 与 `--parent-pid` 在后台静默拉起，避免弹出 LuckyLillia 或官方 QQ 窗口；
2. 仅通过本机回环（127.0.0.1 / localhost）与 LLBot WebUI 通信，把登录状态、二维码、
   快捷登录列表与登出操作直接桥接到鲸鲸自己的管理台界面中。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import ProxyHandler, Request, build_opener

_NO_PROXY_OPENER = build_opener(ProxyHandler({}))
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


@dataclass(frozen=True)
class HeadlessLaunchSpec:
    """可直接用于 subprocess.Popen(CREATE_NO_WINDOW) 的无头 LLBot 启动规格。"""

    command: list[str]
    cwd: Path
    llbot_dir: Path
    node_exe: Path
    entry_script: Path


def _is_loopback_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    host = (parsed.hostname or "").strip().lower()
    return parsed.scheme in ("http", "https") and host in _LOOPBACK_HOSTS


def resolve_llbot_dir(exe_path: Path | str | None) -> Path | None:
    """从 LuckyLillia.exe、llbot.js 或安装根目录解析出包含 llbot.js 的核心目录。"""
    if exe_path is None:
        return None
    raw = str(exe_path).strip()
    if not raw:
        return None
    path = Path(raw)
    if path.is_dir():
        if (path / "llbot.js").is_file():
            return path
        nested = path / "bin" / "llbot"
        if (nested / "llbot.js").is_file():
            return nested
        return None
    if path.name.lower() == "llbot.js" and path.is_file():
        return path.parent
    if path.is_file():
        nested = path.parent / "bin" / "llbot"
        if (nested / "llbot.js").is_file():
            return nested
        if (path.parent / "llbot.js").is_file():
            return path.parent
    return None


def _read_app_settings_node(search_dirs: list[Path]) -> Path | None:
    for base in search_dirs:
        cfg = base / "app_settings.json"
        if not cfg.is_file():
            continue
        try:
            data = json.loads(cfg.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if isinstance(data, dict):
            raw_node = str(data.get("node_path") or "").strip()
            if raw_node:
                cand = Path(raw_node)
                if cand.is_file():
                    return cand
    return None


def resolve_node_exe(exe_path: Path, llbot_dir: Path) -> Path | None:
    """按 app_settings.json -> 便携同目录 -> PATH -> Windows 默认路径查找 node 可执行文件。"""
    search_dirs: list[Path] = []
    for d in (exe_path.parent if exe_path.is_file() else exe_path, llbot_dir, llbot_dir.parent, llbot_dir.parent.parent):
        if d not in search_dirs:
            search_dirs.append(d)

    configured = _read_app_settings_node(search_dirs)
    if configured is not None:
        return configured

    exe_names = ("node.exe", "node") if os.name == "nt" else ("node",)
    for base in search_dirs:
        for rel in ("", "bin"):
            for name in exe_names:
                cand = (base / rel / name) if rel else (base / name)
                if cand.is_file():
                    return cand

    which_node = shutil.which("node")
    if which_node and Path(which_node).is_file():
        return Path(which_node)

    if os.name == "nt":
        for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
            root = os.environ.get(env_key, "").strip()
            if root:
                cand = Path(root) / "nodejs" / "node.exe"
                if cand.is_file():
                    return cand
    return None


def resolve_headless_llbot(
    exe_path: Path | str | None,
    *,
    webui_port: int = 3081,
    parent_pid: int | None = None,
) -> HeadlessLaunchSpec | None:
    """
    若配置的 LLBot 路径对应 LLBot V9（存在 bin/llbot/llbot.js 且本机有 node），
    返回无头命令行启动规格；否则返回 None 由上层回落旧启动方式。
    """
    llbot_dir = resolve_llbot_dir(exe_path)
    if llbot_dir is None:
        return None
    entry = llbot_dir / "llbot.js"
    if not entry.is_file():
        return None
    node_exe = resolve_node_exe(Path(str(exe_path)), llbot_dir)
    if node_exe is None:
        return None
    pid = os.getpid() if parent_pid is None else int(parent_pid)
    port = max(1, min(65535, int(webui_port)))
    cmd = [
        str(node_exe),
        str(entry),
        f"--webui-port={port}",
        f"--parent-pid={pid}",
    ]
    return HeadlessLaunchSpec(
        command=cmd,
        cwd=llbot_dir,
        llbot_dir=llbot_dir,
        node_exe=node_exe,
        entry_script=entry,
    )


def find_webui_token_file(exe_path: Path | str | None) -> Path | None:
    """只读定位 LLBot 共享的 data/webui_token.txt，绝不回传明文给前端。"""
    candidates: list[Path] = []
    llbot_dir = resolve_llbot_dir(exe_path)
    if llbot_dir is not None:
        candidates.append(llbot_dir / "data" / "webui_token.txt")
    if exe_path is not None and str(exe_path).strip():
        p = Path(str(exe_path).strip())
        base = p if p.is_dir() else p.parent
        candidates.append(base / "data" / "webui_token.txt")
        candidates.append(base / "bin" / "llbot" / "data" / "webui_token.txt")
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def read_webui_token_hash(exe_path: Path | str | None) -> str | None:
    """读取 LLBot WebUI 密码并即时返回其 SHA-256 十六进制摘要；未设置时返回 None。"""
    token_file = find_webui_token_file(exe_path)
    if token_file is None:
        return None
    try:
        raw = token_file.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return None
    if not raw:
        return None
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class LLBotLoginBridge:
    """本机回环专用的 LLBot WebUI 登录桥接器（状态查询 / 二维码 / 快捷登录 / 登出）。"""

    def __init__(
        self,
        webui_url: str,
        llbot_exe_path: str = "",
        *,
        timeout_seconds: float = 4.0,
    ) -> None:
        self.webui_url = webui_url.strip().rstrip("/")
        self.llbot_exe_path = llbot_exe_path.strip()
        self.timeout_seconds = max(0.5, float(timeout_seconds))

    def _validate_loopback(self) -> str | None:
        if not self.webui_url:
            return "未配置 LLBot WebUI 地址"
        if not _is_loopback_url(self.webui_url):
            return "安全限制：仅允许桥接本机回环地址（127.0.0.1 / localhost）的 LLBot WebUI"
        return None

    def _request_json(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        if err := self._validate_loopback():
            raise ValueError(err)
        token_hash = read_webui_token_hash(self.llbot_exe_path)
        headers: dict[str, str] = {"Accept": "application/json"}
        if token_hash:
            headers["x-webui-token"] = token_hash
        data_bytes: bytes | None = None
        if body is not None:
            data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"

        req = Request(
            f"{self.webui_url}{path}",
            data=data_bytes,
            headers=headers,
            method=method.upper(),
        )
        try:
            with _NO_PROXY_OPENER.open(req, timeout=self.timeout_seconds) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw) if raw.strip() else {}
                return int(resp.status), parsed if isinstance(parsed, dict) else {}
        except HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace") if exc.fp is not None else ""
            try:
                parsed = json.loads(raw) if raw.strip() else {}
            except Exception:
                parsed = {}
            return int(exc.code), parsed if isinstance(parsed, dict) else {}

    def _check_token_ready(self) -> dict[str, Any] | None:
        if err := self._validate_loopback():
            return {"available": False, "online": False, "reason": "invalid_url", "message": err}
        if not read_webui_token_hash(self.llbot_exe_path):
            return {
                "available": False,
                "online": False,
                "reason": "token_unset",
                "message": "未找到 LLBot WebUI 密码（data/webui_token.txt），请先在设置确认 LLBot 路径或打开高级 WebUI 初始化一次密码",
            }
        return None

    def get_login_panel(self, *, include_qr: bool = True) -> dict[str, Any]:
        """聚合 LLBot 当前 QQ 登录态、协议类型、快捷登录账号列表与登录二维码。"""
        if guard := self._check_token_ready():
            return guard
        try:
            status, info_resp = self._request_json("GET", "/api/login-info")
        except (URLError, OSError, TimeoutError) as exc:
            return {
                "available": False,
                "online": False,
                "reason": "unreachable",
                "message": f"正在等待后台无头 QQ 内核启动（{type(exc).__name__}）",
            }

        if status in (401, 403):
            msg = str(info_resp.get("message") or "LLBot WebUI 鉴权失败")
            return {
                "available": False,
                "online": False,
                "reason": "locked" if info_resp.get("locked") else "auth_failed",
                "message": msg,
            }
        if status >= 400 or not info_resp.get("success"):
            return {
                "available": False,
                "online": False,
                "reason": "api_error",
                "message": str(info_resp.get("message") or f"LLBot 状态查询异常（HTTP {status}）"),
            }

        data = info_resp.get("data") if isinstance(info_resp.get("data"), dict) else {}
        online = bool(data.get("online"))
        uin = str(data.get("uin") or "").strip()
        nick = str(data.get("nick") or "").strip()
        mode = str(data.get("mode") or "").strip()
        protocol = str(data.get("protocol") or "").strip()
        login_method = str(data.get("loginMethod") or "qr").strip()

        panel: dict[str, Any] = {
            "available": True,
            "online": online,
            "uin": uin,
            "nick": nick,
            "mode": mode,
            "protocol": protocol,
            "login_method": login_method,
            "qr_image": "",
            "qr_url": "",
            "qr_expire_seconds": 0,
            "quick_accounts": [],
            "auth_token_issue": "",
            "message": "QQ 已在线" if online else "等待 QQ 登录（可在下方一键快捷登录或手机 QQ 扫码）",
        }
        if online:
            return panel

        # 离线态补充：检查签名 auth_token 是否缺失/报错（direct 模式）
        try:
            st_auth, auth_resp = self._request_json("GET", "/api/auth-token/status")
            if st_auth == 200 and auth_resp.get("success") and isinstance(auth_resp.get("data"), dict):
                ad = auth_resp["data"]
                login_err = str(ad.get("loginError") or "").strip()
                if login_err:
                    panel["auth_token_issue"] = login_err
                elif ad.get("applicable") and ad.get("hasToken") is False:
                    panel["auth_token_issue"] = str(ad.get("message") or "未配置协议签名 Auth Token")
        except Exception:
            pass

        # 离线态补充：快捷登录列表（曾登录过的账号）
        try:
            st_ql, ql_resp = self._request_json("GET", "/api/quick-login-list")
            if st_ql == 200 and ql_resp.get("success"):
                ql_data = ql_resp.get("data")
                raw_list: list[Any] = []
                if isinstance(ql_data, dict):
                    raw_list = (
                        ql_data.get("LocalLoginInfoList")
                        or ql_data.get("accounts")
                        or []
                    )
                elif isinstance(ql_data, list):
                    raw_list = ql_data
                accounts: list[dict[str, str]] = []
                for item in raw_list:
                    if not isinstance(item, dict):
                        continue
                    item_uin = str(item.get("uin") or "").strip()
                    if not item_uin:
                        continue
                    accounts.append(
                        {
                            "uin": item_uin,
                            "nick": str(item.get("nickName") or item.get("nick") or item_uin).strip(),
                        }
                    )
                panel["quick_accounts"] = accounts
        except Exception:
            pass

        # 离线态补充：二维码图片（Base64 PNG）
        if include_qr and login_method != "password":
            qr_info = self._fetch_qr_quiet()
            panel["qr_image"] = qr_info["qr_image"]
            panel["qr_url"] = qr_info["qr_url"]
            panel["qr_expire_seconds"] = qr_info["qr_expire_seconds"]
            if qr_info["error"] and not panel["quick_accounts"]:
                panel["message"] = qr_info["error"]
        return panel

    def _fetch_qr_quiet(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "qr_image": "",
            "qr_url": "",
            "qr_expire_seconds": 0,
            "error": "",
        }
        try:
            st, resp = self._request_json("GET", "/api/login-qrcode")
        except (URLError, OSError, TimeoutError) as exc:
            out["error"] = f"获取二维码失败（{type(exc).__name__}）"
            return out
        if st == 200 and resp.get("success") and isinstance(resp.get("data"), dict):
            qd = resp["data"]
            img = str(qd.get("pngBase64QrcodeData") or qd.get("pngBase64") or "").strip()
            if img and not img.startswith("data:image/"):
                img = f"data:image/png;base64,{img}"
            out["qr_image"] = img
            out["qr_url"] = str(qd.get("qrcodeUrl") or "").strip()
            try:
                out["qr_expire_seconds"] = max(0, int(qd.get("expireTime") or 0))
            except (TypeError, ValueError):
                out["qr_expire_seconds"] = 0
        else:
            out["error"] = str(resp.get("message") or "二维码暂未就绪，请稍后刷新")
        return out

    def refresh_qr(self) -> dict[str, Any]:
        """主动刷新一次登录二维码。"""
        if guard := self._check_token_ready():
            return {"ok": False, **guard}
        qr_info = self._fetch_qr_quiet()
        if not qr_info["qr_image"]:
            return {"ok": False, "message": qr_info["error"] or "二维码暂未就绪"}
        return {
            "ok": True,
            "qr_image": qr_info["qr_image"],
            "qr_url": qr_info["qr_url"],
            "qr_expire_seconds": qr_info["qr_expire_seconds"],
        }

    def quick_login(self, uin: str) -> dict[str, Any]:
        """触发已保存账号的一键快捷登录。"""
        clean_uin = str(uin or "").strip()
        if not clean_uin or not clean_uin.isdigit():
            raise ValueError("请提供有效的 QQ 号")
        if guard := self._check_token_ready():
            return {"ok": False, "message": guard["message"]}
        try:
            st, resp = self._request_json("POST", "/api/quick-login", {"uin": clean_uin})
        except (URLError, OSError, TimeoutError) as exc:
            return {"ok": False, "message": f"快捷登录请求失败（{type(exc).__name__}）"}
        if st == 200 and resp.get("success"):
            return {"ok": True, "message": "已发起一键快捷登录，正在等待上线…"}
        return {"ok": False, "message": str(resp.get("message") or f"快捷登录失败（HTTP {st}）")}

    def logout(self) -> dict[str, Any]:
        """退出当前登录的 QQ 账号，便于扫码切换账号。"""
        if guard := self._check_token_ready():
            return {"ok": False, "message": guard["message"]}
        try:
            st, resp = self._request_json("POST", "/api/logout", {})
        except (URLError, OSError, TimeoutError) as exc:
            return {"ok": False, "message": f"退出登录失败（{type(exc).__name__}）"}
        if st == 200 and resp.get("success"):
            return {"ok": True, "message": "已退出当前 QQ 登录"}
        return {"ok": False, "message": str(resp.get("message") or f"退出登录失败（HTTP {st}）")}
