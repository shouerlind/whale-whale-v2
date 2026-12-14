"""鲸鲸 2.0 傻瓜式桌面控制台：纯标准库 tkinter，高分屏清晰卡片风，零额外依赖。"""
from __future__ import annotations

import ctypes
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tkinter import messagebox, scrolledtext

REPO_ROOT = Path(__file__).resolve().parents[2]
MAGPIE_PORT, LLBOT_PORT, WEB_CONSOLE_PORT = 3425, 3001, 18345
LLBOT_EXE = Path(os.environ.get("WHALE2_LLBOT_EXE_PATH", "").strip()) if os.environ.get("WHALE2_LLBOT_EXE_PATH", "").strip() else None
MAX_LOG_LINES = 250
MAX_LOG_FILES = 10
CST = timezone(timedelta(hours=8))
_SHADOW_RE = re.compile(r"^(\s*WHALE2_SHADOW_MODE\s*=\s*)([^\s#]*)(.*)$", re.IGNORECASE)
_WEB_PORT_RE = re.compile(r"^\s*WHALE2_WEB_CONSOLE_PORT\s*=\s*(\d+)", re.IGNORECASE)

# 现代浅蓝灰卡片配色（零外部主题依赖）
_BG = "#F3F6FB"
_CARD = "#FFFFFF"
_BORDER = "#E2E8F0"
_INK = "#0F172A"
_MUTED = "#64748B"
_PRIMARY = "#2563EB"
_PRIMARY_HOVER = "#1D4ED8"
_DANGER = "#DC2626"
_DANGER_HOVER = "#B91C1C"
_SEC_BG = "#F8FAFC"
_SEC_HOVER = "#EFF6FF"
_OK_BG, _OK_FG = "#ECFDF5", "#047857"
_BAD_BG, _BAD_FG = "#FEF2F2", "#B91C1C"
_WARN_BG, _WARN_FG = "#FFFBEB", "#B45309"
_CONSOLE_BG = "#0F172A"
_CONSOLE_FG = "#E2E8F0"


def _enable_windows_dpi_awareness() -> None:
    """开启 Windows 高分屏 DPI 感知，避免 125%/150% 笔记本屏幕字体发糊。"""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # type: ignore[attr-defined]
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()  # type: ignore[attr-defined]
        except Exception:
            pass


def read_shadow_mode(env_path: Path | str) -> bool:
    """读取 .env 的影子模式开关；文件或配置缺失时按安全默认 True（影子）。"""
    try:
        text = Path(env_path).read_text(encoding="utf-8-sig")
    except OSError:
        return True
    for line in text.splitlines():
        match = _SHADOW_RE.match(line)
        if match:
            value = match.group(2).strip().strip("\"'").lower()
            return value not in ("false", "0", "no", "off")
    return True


def write_shadow_mode(env_path: Path | str, enabled: bool) -> None:
    """只改 WHALE2_SHADOW_MODE 一行，保留其他配置、注释与 API key。"""
    path = Path(env_path)
    raw = path.read_bytes() if path.exists() else b""
    has_bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig", errors="replace") if raw else ""
    newline = "\r\n" if "\r\n" in text else "\n"
    value = "true" if enabled else "false"
    output: list[str] = []
    replaced = False
    for line in text.splitlines():
        match = _SHADOW_RE.match(line)
        if match:
            if not replaced:
                output.append(f"{match.group(1)}{value}{match.group(3)}")
                replaced = True
        else:
            output.append(line)
    if not replaced:
        output.append(f"WHALE2_SHADOW_MODE={value}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        newline.join(output) + newline, encoding="utf-8-sig" if has_bom else "utf-8"
    )


def read_web_console_url(env_path: Path | str) -> str:
    """读取本机网页管理台端口并固定拼接 127.0.0.1 地址，绝不读取敏感凭据。"""
    port = WEB_CONSOLE_PORT
    try:
        text = Path(env_path).read_text(encoding="utf-8-sig")
        for line in text.splitlines():
            match = _WEB_PORT_RE.match(line)
            if match:
                parsed = int(match.group(1))
                if 1 <= parsed <= 65535:
                    port = parsed
                break
    except (OSError, ValueError):
        pass
    return f"http://127.0.0.1:{port}"


def port_is_open(host: str, port: int, timeout: float = 0.4) -> bool:
    """TCP 探活：临时监听端口返回 True，关闭端口返回 False。"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def resolve_base_python(repo_root: Path | str, *, windowed: bool = False) -> Path:
    """从 .venv\\pyvenv.cfg 的 home 取底座 python.exe / pythonw.exe，绝不跑 venv shim。"""
    name = "pythonw.exe" if windowed else "python.exe"
    home = ""
    try:
        cfg = (Path(repo_root) / ".venv" / "pyvenv.cfg").read_text(encoding="utf-8")
        for line in cfg.splitlines():
            match = re.match(r"^\s*home\s*=\s*(.+?)\s*$", line, re.IGNORECASE)
            if match:
                home = match.group(1)
                break
    except OSError:
        pass
    for base in (Path(home) if home else None, Path(sys.base_prefix)):
        if base is not None and (base / name).exists():
            return base / name
    return Path(sys.executable)


def load_today_report(repo_root: Path | str = REPO_ROOT) -> str:
    """复用 whale2.eval.stats 生成今日战报。"""
    from whale2.config import Settings
    from whale2.eval.stats import compute_stats, render_stats_report

    repo = Path(repo_root)
    settings = Settings(_env_file=repo / ".env")

    def abspath(path: Path) -> Path:
        return path if path.is_absolute() else repo / path

    stats = compute_stats(
        abspath(settings.shadow_log_path),
        abspath(settings.l0_db_path),
        abspath(settings.workspace_dir),
        days=1,
    )
    return render_stats_report(stats)


def append_daily_log(repo_root: Path | str, line: str) -> None:
    """将启动器与鲸鲸实时输出同步落盘到 logs/whale2-YYYYMMDD.log（保留最近 10 份）。"""
    log_dir = Path(repo_root) / "logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.now(tz=CST)
        log_file = log_dir / f"whale2-{now.strftime('%Y%m%d')}.log"
        stamp = now.strftime("%Y-%m-%d %H:%M:%S")
        with log_file.open("a", encoding="utf-8") as f:
            f.write(f"[{stamp}] {line}\n")
    except OSError:
        return


def _prune_old_logs(repo_root: Path | str, keep: int = MAX_LOG_FILES) -> None:
    log_dir = Path(repo_root) / "logs"
    if not log_dir.is_dir():
        return
    files = sorted(
        log_dir.glob("whale2-*.log"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for old in files[keep:]:
        try:
            old.unlink()
        except OSError:
            pass


def _classify_log_tag(line: str) -> str:
    upper = line.upper()
    if "[ERROR]" in upper or "失败" in line or "异常" in line or "TRACEBACK" in upper:
        return "error"
    if "[LAUNCHER]" in upper or "[WHALE2]" in upper:
        return "launcher"
    if "[LIVE]" in upper:
        return "live"
    if "[SHADOW]" in upper:
        return "shadow"
    if "[MUTED]" in upper or "[MUTE]" in upper:
        return "muted"
    return "normal"


def _bind_hover(widget: tk.Button, normal_bg: str, hover_bg: str) -> None:
    widget.bind("<Enter>", lambda _e: widget.configure(bg=hover_bg))
    widget.bind("<Leave>", lambda _e: widget.configure(bg=normal_bg))


class LauncherApp:
    """现代卡片风单窗控制台：子进程只由本启动器管理，不动 magpie / LLBot。"""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("鲸鲸 2.0 控制台")
        self.root.geometry("880x660")
        self.root.minsize(760, 560)
        self.root.configure(bg=_BG)
        self._proc: subprocess.Popen[str] | None = None
        self._events: queue.Queue[tuple[object, ...]] = queue.Queue()
        self._last_magpie = False
        self._last_llbot = False
        _prune_old_logs(REPO_ROOT)

        self._build_ui()
        self._apply_status(
            port_is_open("127.0.0.1", MAGPIE_PORT),
            port_is_open("127.0.0.1", LLBOT_PORT),
        )
        self._drain_events()
        threading.Thread(target=self._status_loop, daemon=True).start()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _make_card(self, parent: tk.Misc, *, padx: int = 14, pady: int = 12) -> tk.Frame:
        return tk.Frame(
            parent,
            bg=_CARD,
            highlightbackground=_BORDER,
            highlightthickness=1,
            padx=padx,
            pady=pady,
        )

    def _build_ui(self) -> None:
        outer = tk.Frame(self.root, bg=_BG, padx=20, pady=16)
        outer.pack(fill="both", expand=True)

        # 1. 顶部标题栏 + 运行模式徽章
        header = tk.Frame(outer, bg=_BG)
        header.pack(fill="x", pady=(0, 14))

        title_col = tk.Frame(header, bg=_BG)
        title_col.pack(side="left")
        tk.Label(
            title_col,
            text="🐋 鲸鲸 2.0 控制台",
            font=("Microsoft YaHei UI", 18, "bold"),
            bg=_BG,
            fg=_INK,
        ).pack(anchor="w")
        tk.Label(
            title_col,
            text="熟人群友 · 轻量单进程 · 日志自动落盘 logs/",
            font=("Microsoft YaHei UI", 9),
            bg=_BG,
            fg=_MUTED,
        ).pack(anchor="w", pady=(2, 0))

        self.mode_badge = tk.Label(
            header,
            text="● 检测中…",
            font=("Microsoft YaHei UI", 10, "bold"),
            padx=12,
            pady=6,
            bg=_WARN_BG,
            fg=_WARN_FG,
        )
        self.mode_badge.pack(side="right", anchor="center")

        # 2. 三列状态卡片
        cards_row = tk.Frame(outer, bg=_BG)
        cards_row.pack(fill="x", pady=(0, 12))
        self.status_pills: dict[str, tk.Label] = {}
        self.status_subs: dict[str, tk.Label] = {}
        card_specs = (
            ("magpie", "magpie 本地代理", "127.0.0.1:3425"),
            ("llbot", "LLBot 协议端", "127.0.0.1:3001"),
            ("whale", "鲸鲸 2.0 主进程", "尚未启动"),
        )
        for col, (key, title, subtitle) in enumerate(card_specs):
            card = self._make_card(cards_row, padx=14, pady=12)
            card.grid(
                row=0,
                column=col,
                sticky="nsew",
                padx=(0 if col == 0 else 8, 0),
            )
            cards_row.columnconfigure(col, weight=1, uniform="status")

            top = tk.Frame(card, bg=_CARD)
            top.pack(fill="x")
            tk.Label(
                top,
                text=title,
                font=("Microsoft YaHei UI", 11, "bold"),
                bg=_CARD,
                fg=_INK,
            ).pack(side="left")
            pill = tk.Label(
                top,
                text="● 检查中",
                font=("Microsoft YaHei UI", 9, "bold"),
                padx=8,
                pady=2,
                bg=_SEC_BG,
                fg=_MUTED,
            )
            pill.pack(side="right")
            sub = tk.Label(
                card,
                text=subtitle,
                font=("Consolas", 9),
                bg=_CARD,
                fg=_MUTED,
                anchor="w",
            )
            sub.pack(fill="x", pady=(8, 0))
            self.status_pills[key] = pill
            self.status_subs[key] = sub

        # 3. 核心操作栏卡片
        action_card = self._make_card(outer, padx=14, pady=12)
        action_card.pack(fill="x", pady=(0, 10))

        self.start_button = tk.Button(
            action_card,
            text="▶  启动鲸鲸",
            command=self._toggle_whale,
            font=("Microsoft YaHei UI", 12, "bold"),
            bg=_PRIMARY,
            fg="#FFFFFF",
            activebackground=_PRIMARY_HOVER,
            activeforeground="#FFFFFF",
            relief="flat",
            bd=0,
            padx=22,
            pady=10,
            cursor="hand2",
        )
        self.start_button.pack(side="left")

        btn_group = tk.Frame(action_card, bg=_CARD)
        btn_group.pack(side="right")
        self.buttons: dict[str, tk.Button] = {"启动": self.start_button}
        for label, cmd in (
            ("🌐 打开管理台", self._open_web_console),
            ("切换影子 / 正式", self._toggle_mode),
            ("📊 今日战报", self._show_stats),
            ("📁 记忆目录", self._open_memory),
            ("🚀 打开 LLBot", self._open_llbot),
        ):
            btn = tk.Button(
                btn_group,
                text=label,
                command=cmd,
                font=("Microsoft YaHei UI", 10),
                bg=_SEC_BG,
                fg=_INK,
                activebackground=_SEC_HOVER,
                activeforeground=_INK,
                relief="solid",
                bd=1,
                highlightthickness=0,
                padx=12,
                pady=8,
                cursor="hand2",
            )
            btn.pack(side="left", padx=(8, 0))
            _bind_hover(btn, _SEC_BG, _SEC_HOVER)
            self.buttons[label] = btn

        # 4. 零记忆私聊遥控备忘条
        tip_bar = tk.Frame(
            outer,
            bg="#EFF6FF",
            highlightbackground="#BFDBFE",
            highlightthickness=1,
            padx=12,
            pady=7,
        )
        tip_bar.pack(fill="x", pady=(0, 12))
        tk.Label(
            tip_bar,
            text="💬 QQ 私聊鲸鲸发「？」即可弹菜单，不用背命令：  1 状态  ·  2 闭麦  ·  3 开麦  ·  4 影子  ·  5 正式  ·  6 整理  ·  7 待审",
            font=("Microsoft YaHei UI", 9),
            bg="#EFF6FF",
            fg="#1E40AF",
            anchor="w",
        ).pack(fill="x")

        # 5. 深色现代终端日志卡片
        log_card = tk.Frame(
            outer,
            bg=_CONSOLE_BG,
            highlightbackground="#1E293B",
            highlightthickness=1,
            padx=12,
            pady=10,
        )
        log_card.pack(fill="both", expand=True)

        log_header = tk.Frame(log_card, bg=_CONSOLE_BG)
        log_header.pack(fill="x", pady=(0, 6))
        tk.Label(
            log_header,
            text="实时运行日志（窗口保留最新 250 行）",
            font=("Microsoft YaHei UI", 9, "bold"),
            bg=_CONSOLE_BG,
            fg="#94A3B8",
        ).pack(side="left")
        clear_btn = tk.Button(
            log_header,
            text="清空画面",
            command=self._clear_log,
            font=("Microsoft YaHei UI", 8),
            bg="#1E293B",
            fg="#CBD5E1",
            activebackground="#334155",
            activeforeground="#FFFFFF",
            relief="flat",
            bd=0,
            padx=8,
            pady=2,
            cursor="hand2",
        )
        clear_btn.pack(side="right")

        self.log_text = scrolledtext.ScrolledText(
            log_card,
            height=14,
            state="disabled",
            font=("Consolas", 10),
            bg=_CONSOLE_BG,
            fg=_CONSOLE_FG,
            insertbackground=_CONSOLE_FG,
            selectbackground="#334155",
            relief="flat",
            bd=0,
            wrap="word",
        )
        self.log_text.pack(fill="both", expand=True)
        self.log_text.tag_configure("normal", foreground=_CONSOLE_FG)
        self.log_text.tag_configure("live", foreground="#4ADE80")
        self.log_text.tag_configure("shadow", foreground="#FBBF24")
        self.log_text.tag_configure("launcher", foreground="#38BDF8")
        self.log_text.tag_configure("muted", foreground="#94A3B8")
        self.log_text.tag_configure("error", foreground="#F87171")

    def _set_card_state(self, key: str, ok: bool, ok_text: str, bad_text: str, sub: str) -> None:
        self.status_pills[key].configure(
            text="● " + (ok_text if ok else bad_text),
            bg=_OK_BG if ok else _BAD_BG,
            fg=_OK_FG if ok else _BAD_FG,
        )
        self.status_subs[key].configure(text=sub)

    def _apply_status(self, magpie: bool, llbot: bool) -> None:
        self._last_magpie, self._last_llbot = magpie, llbot
        self._set_card_state("magpie", magpie, "在线", "未启动", f"127.0.0.1:{MAGPIE_PORT}")
        self._set_card_state("llbot", llbot, "已连接", "未启动", f"127.0.0.1:{LLBOT_PORT}")

        running = self._proc is not None and self._proc.poll() is None
        shadow = read_shadow_mode(REPO_ROOT / ".env")
        if shadow:
            self.mode_badge.configure(text="● 影子旁听（只看不发）", bg=_WARN_BG, fg=_WARN_FG)
        else:
            self.mode_badge.configure(text="● 正式发言模式", bg=_OK_BG, fg=_OK_FG)

        whale_sub = (
            f"PID {self._proc.pid} · {'影子旁听' if shadow else '正式发言'}"
            if running and self._proc is not None
            else "点击左侧「启动鲸鲸」开始运行"
        )
        self._set_card_state("whale", running, "运行中", "已停止", whale_sub)

        if running:
            self.start_button.configure(
                text="■  停止鲸鲸",
                bg=_DANGER,
                activebackground=_DANGER_HOVER,
            )
            _bind_hover(self.start_button, _DANGER, _DANGER_HOVER)
        else:
            self.start_button.configure(
                text="▶  启动鲸鲸",
                bg=_PRIMARY,
                activebackground=_PRIMARY_HOVER,
            )
            _bind_hover(self.start_button, _PRIMARY, _PRIMARY_HOVER)

    def _status_loop(self) -> None:
        while True:
            self._events.put(
                ("status", port_is_open("127.0.0.1", MAGPIE_PORT), port_is_open("127.0.0.1", LLBOT_PORT))
            )
            time.sleep(3.0)

    def _drain_events(self) -> None:
        try:
            while True:
                event = self._events.get_nowait()
                if event[0] == "status":
                    self._apply_status(bool(event[1]), bool(event[2]))
                elif event[0] == "log":
                    self._append_log(str(event[1]))
                elif event[0] == "stats":
                    self._show_stats_window(str(event[1]))
                elif event[0] == "error":
                    messagebox.showerror("出错了", str(event[1]))
        except queue.Empty:
            pass
        self.root.after(120, self._drain_events)

    def _clear_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def _append_log(self, line: str) -> None:
        append_daily_log(REPO_ROOT, line)
        tag = _classify_log_tag(line)
        self.log_text.configure(state="normal")
        self.log_text.insert("end", line + "\n", tag)
        line_count = int(self.log_text.index("end-1c").split(".")[0])
        if line_count > MAX_LOG_LINES:
            self.log_text.delete("1.0", f"{line_count - MAX_LOG_LINES + 1}.0")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _show_stats_window(self, report_text: str) -> None:
        win = tk.Toplevel(self.root)
        win.title("鲸鲸今日战报")
        win.geometry("620x420")
        win.configure(bg=_BG)
        win.transient(self.root)
        box = tk.Frame(win, bg=_CARD, highlightbackground=_BORDER, highlightthickness=1, padx=14, pady=12)
        box.pack(fill="both", expand=True, padx=16, pady=16)
        txt = scrolledtext.ScrolledText(
            box, font=("Consolas", 10), bg=_CARD, fg=_INK, relief="flat", bd=0, wrap="word"
        )
        txt.insert("1.0", report_text)
        txt.configure(state="disabled")
        txt.pack(fill="both", expand=True)

    def _toggle_whale(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._stop_whale()
            return
        if not port_is_open("127.0.0.1", LLBOT_PORT) and not messagebox.askyesno(
            "LLBot 未启动",
            "LLBot 协议端（127.0.0.1:3001）未连接。\n\n"
            "可先点右上「打开 LLBot」拉起协议端；是否仍要启动鲸鲸 2.0？",
        ):
            return
        self._start_whale()

    def _start_whale(self) -> None:
        python = resolve_base_python(REPO_ROOT)
        env = os.environ.copy()
        env["PYTHONPATH"] = f"{REPO_ROOT / '.venv' / 'Lib' / 'site-packages'};{REPO_ROOT / 'src'}"
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            proc = subprocess.Popen(
                [str(python), "-m", "whale2.runtime.runner"],
                cwd=str(REPO_ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            messagebox.showerror("启动失败", f"无法启动鲸鲸 2.0：{exc!r}")
            return
        self._proc = proc
        self._append_log(f"[launcher] 已启动鲸鲸 2.0（PID {proc.pid}，底座 Python={python}）")
        threading.Thread(target=self._pump_output, args=(proc,), daemon=True).start()
        self._apply_status(port_is_open("127.0.0.1", MAGPIE_PORT), port_is_open("127.0.0.1", LLBOT_PORT))

    def _pump_output(self, proc: subprocess.Popen[str]) -> None:
        if proc.stdout is not None:
            for line in proc.stdout:
                self._events.put(("log", line.rstrip()))
        self._events.put(("log", f"[launcher] 鲸鲸进程已退出（exit={proc.wait()}）"))
        self._events.put(
            ("status", port_is_open("127.0.0.1", MAGPIE_PORT), port_is_open("127.0.0.1", LLBOT_PORT))
        )

    def _stop_whale(self) -> None:
        proc = self._proc
        if proc is None:
            return
        self._append_log("[launcher] 正在停止鲸鲸 2.0…")
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
        except OSError:
            pass
        self._proc = None
        self._append_log("[launcher] 鲸鲸 2.0 已停止")
        self._apply_status(port_is_open("127.0.0.1", MAGPIE_PORT), port_is_open("127.0.0.1", LLBOT_PORT))

    def _toggle_mode(self) -> None:
        env_path = REPO_ROOT / ".env"
        current = read_shadow_mode(env_path)
        target = not current
        target_text = "影子旁听（只看不发）" if target else "正式发言（会往群里发消息）"
        if not messagebox.askyesno(
            "切换模式",
            f"当前：{'影子旁听' if current else '正式发言'}\n切换为：{target_text}\n\n"
            "将修改 .env 的 WHALE2_SHADOW_MODE，其他配置保持不变。",
        ):
            return
        try:
            write_shadow_mode(env_path, target)
        except OSError as exc:
            messagebox.showerror("写入失败", f"无法修改 .env：{exc!r}")
            return
        self._append_log(f"[launcher] 已切换为 {target_text}")
        if self._proc is not None and self._proc.poll() is None and messagebox.askyesno(
            "需要重启", "模式已写入 .env。是否立即重启鲸鲸使新模式生效？"
        ):
            self._stop_whale()
            self._start_whale()
        self._apply_status(port_is_open("127.0.0.1", MAGPIE_PORT), port_is_open("127.0.0.1", LLBOT_PORT))

    def _show_stats(self) -> None:
        def work() -> None:
            try:
                self._events.put(("stats", load_today_report(REPO_ROOT)))
            except Exception as exc:  # 统计失败不拖崩界面
                self._events.put(("error", f"读取今日统计失败：{exc!r}"))

        threading.Thread(target=work, daemon=True).start()

    def _open_web_console(self) -> None:
        url = read_web_console_url(REPO_ROOT / ".env")
        try:
            webbrowser.open(url)
            self._append_log(f"[launcher] 已在默认浏览器打开本机管理台：{url}")
        except Exception as exc:
            messagebox.showerror("打开失败", f"无法打开本机管理台 {url}：{exc!r}")

    def _open_memory(self) -> None:
        target = REPO_ROOT / "workspace"
        target.mkdir(parents=True, exist_ok=True)
        try:
            if hasattr(os, "startfile"):
                os.startfile(str(target))  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["explorer.exe", str(target)])
        except OSError as exc:
            messagebox.showerror("打开失败", f"无法打开记忆目录：{exc!r}")

    def _open_llbot(self) -> None:
        if LLBOT_EXE is None or not LLBOT_EXE.exists():
            messagebox.showerror("未找到 LLBot", "未在 .env 中配置 WHALE2_LLBOT_EXE_PATH 或找不到可执行文件。")
            return
        try:
            subprocess.Popen(["explorer.exe", str(LLBOT_EXE)])
            self._append_log(f"[launcher] 已请求打开 LLBot：{LLBOT_EXE}")
        except OSError as exc:
            messagebox.showerror("打开失败", f"无法拉起 LLBot：{exc!r}")

    def _on_close(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._stop_whale()
        self.root.destroy()


def main() -> None:
    _enable_windows_dpi_awareness()
    root = tk.Tk()
    LauncherApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
