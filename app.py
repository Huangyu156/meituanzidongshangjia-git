"""Windows 图形界面：美团买药 · 商品处理控制台 v1.3.1。

设计基调「美团·药房驾驶舱」：
- 深青墨底色 + 美团品牌黄（唯一高亮，用于主按钮与状态点）；
- 一屏总览：浏览器连接 / 账号队列 / 任务进度 + 底部日志 + 定时条，减少 Tab 跳转；
- 单账号手动模式保留为第二 Tab（v1.2.9 能力不丢失）。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import queue
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk
from urllib.parse import urlsplit

from main import amain
from meituan_lister.batch import run_batch
from meituan_lister.browser.launcher import (
    classify_cdp_response,
    ensure_chrome,
    open_product_list,
    probe_cdp,
)
from meituan_lister.domain.models import RunEvent, RunStatus, RunSummary
from meituan_lister.domain.rules import SELECTABLE_CATEGORY_PATHS
from meituan_lister.security.credentials import (
    CredentialError,
    clear_credentials,
    load_credentials,
    save_credentials,
)

# ---------------------------------------------------------------------------
# 设计令牌
# ---------------------------------------------------------------------------
INK = "#0A1314"        # 页面底色（深青墨）
PANEL = "#122021"      # 面板
CARD = "#1A2B2C"       # 卡片 / 输入底
EDGE = "#2A3F40"       # 分隔 / 边框
MEITUAN = "#FFD100"    # 美团黄：唯一高亮（主按钮 / 状态点）
MINT = "#35E0B0"       # 成功（药房薄荷）
DANGER = "#FF6B6B"     # 失败 / 危险
TEXT = "#E8EFEE"       # 主文字
MUTED = "#7FA8A6"      # 次要文字
ON_YELLOW = "#1A1400"  # 美团黄上的深色文字

HEAD_FONT = ("Microsoft YaHei UI", 15, "bold")
SUB_FONT = ("Microsoft YaHei UI", 10)
BODY_FONT = ("Microsoft YaHei UI", 10)
SMALL_FONT = ("Microsoft YaHei UI", 9)
DATA_FONT = ("Consolas", 10)

_LOGIN_MODES = (
    ("autofill", "自动填表（保存的账号密码）"),
    ("browser_saved", "浏览器保存的密码"),
    ("manual", "手动登录"),
    ("profile", "复用已登录浏览器"),
)
_LOGIN_MODE_MAP = dict(_LOGIN_MODES)
_LOGIN_MODE_REV = {label: key for key, label in _LOGIN_MODES}

_APP_DIR = Path(__file__).resolve().parent
ACCOUNTS_FILE = _APP_DIR / "config" / "accounts.json"
_CREDS_DIR = Path.home() / "AppData" / "Local" / "MeituanAutoLister"


def _load_accounts_json() -> dict:
    if ACCOUNTS_FILE.is_file():
        try:
            data = json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("accounts"), list):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {"accounts": [], "policy": {}}


def _save_accounts_json(data: dict) -> None:
    ACCOUNTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    ACCOUNTS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


class AutoListerApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.messages: queue.Queue[tuple[str, int, object]] = queue.Queue()
        self.operation_id = 0
        self.active_mode = "idle"  # idle / single / batch
        self.stop_event: threading.Event | None = None
        self._final_status: RunStatus | None = None
        self._schedule_thread: threading.Thread | None = None
        self._schedule_next_text = "未启动"

        root.title("美团买药 · 商品处理控制台 v1.3.1")
        root.geometry("1240x840")
        root.minsize(1024, 700)
        root.configure(background=INK)
        self._configure_style()
        self._init_vars()
        self._build_ui()
        self.root.after(100, self._drain_messages)

    def _init_vars(self) -> None:
        """单账号手动模式展示用统计变量（总览驾驶舱与日志共用）。"""
        self.page_var = tk.StringVar(value="-")
        self.total_pages_var = tk.StringVar(value="-")
        self.page_candidates_var = tk.StringVar(value="0")
        self.candidates_var = tk.StringVar(value="0")
        self.exclusions_var = tk.StringVar(value="-")
        self.processed_var = tk.StringVar(value="0")
        self.done_var = tk.StringVar(value="0")
        self.skipped_var = tk.StringVar(value="0")
        self.failed_var = tk.StringVar(value="0")

    # ================================================================ 样式
    def _configure_style(self) -> None:
        style = ttk.Style(self.root)
        with contextlib.suppress(tk.TclError):
            style.theme_use("clam")
        style.configure(".", background=INK, foreground=TEXT, fieldbackground=CARD)
        style.configure("Bg.TFrame", background=INK)
        style.configure("Panel.TFrame", background=PANEL)
        style.configure("Card.TFrame", background=CARD)
        style.configure("TLabel", background=INK, foreground=TEXT)
        style.configure("Panel.TLabel", background=PANEL, foreground=TEXT)
        style.configure("Card.TLabel", background=CARD, foreground=TEXT)
        style.configure("Muted.TLabel", background=INK, foreground=MUTED, font=SMALL_FONT)
        style.configure("Title.TLabel", background=INK, foreground=TEXT, font=HEAD_FONT)
        style.configure("Sub.TLabel", background=INK, foreground=MUTED, font=SMALL_FONT)
        style.configure("Section.TLabel", background=PANEL, foreground=TEXT, font=("Microsoft YaHei UI", 11, "bold"))
        style.configure("Stat.TLabel", background=CARD, foreground=TEXT, font=DATA_FONT)
        style.configure("StatName.TLabel", background=CARD, foreground=MUTED, font=SMALL_FONT)
        style.configure("TLabelframe", background=PANEL, foreground=TEXT, bordercolor=EDGE)
        style.configure("TLabelframe.Label", background=PANEL, foreground=MUTED)
        style.configure("TCheckbutton", background=PANEL, foreground=TEXT, font=BODY_FONT)
        style.map("TCheckbutton", background=[("active", PANEL)])
        style.configure("TEntry", fieldbackground=CARD, foreground=TEXT, insertcolor=TEXT, bordercolor=EDGE, lightcolor=CARD, darkcolor=CARD)
        style.configure("TSpinbox", fieldbackground=CARD, foreground=TEXT, insertcolor=TEXT, bordercolor=EDGE, lightcolor=CARD, darkcolor=CARD, arrowsize=14)
        style.configure("TCombobox", fieldbackground=CARD, foreground=TEXT, background=CARD, bordercolor=EDGE, lightcolor=CARD, darkcolor=CARD, arrowcolor=TEXT)
        style.map("TCombobox", fieldbackground=[("readonly", CARD)], foreground=[("readonly", TEXT)])
        style.configure("TButton", background=PANEL, foreground=TEXT, padding=(12, 7), font=BODY_FONT, bordercolor=EDGE, focuscolor=INK)
        style.map("TButton", background=[("active", "#1B2E2F"), ("pressed", "#24403F"), ("disabled", "#162323")],
                  foreground=[("disabled", "#4A5F5E")])
        style.configure("Primary.TButton", background=MEITUAN, foreground=ON_YELLOW, font=("Microsoft YaHei UI", 10, "bold"))
        style.map("Primary.TButton", background=[("active", "#FFD84D"), ("pressed", "#E6BC00"), ("disabled", "#4A4318")],
                  foreground=[("disabled", "#6B6230")])
        style.configure("Ghost.TButton", background=CARD, foreground=TEXT)
        style.map("Ghost.TButton", background=[("active", "#24403F"), ("pressed", "#2A4A4B"), ("disabled", "#162323")])
        style.configure("Danger.TButton", background="#3A1F1F", foreground=DANGER)
        style.map("Danger.TButton", background=[("active", "#4A2929"), ("pressed", "#5A3232"), ("disabled", "#241717")])
        style.configure("TNotebook", background=INK, borderwidth=0, tabmargins=(6, 4, 6, 0))
        style.configure("TNotebook.Tab", background=PANEL, foreground=MUTED, padding=(16, 6), font=BODY_FONT)
        style.map("TNotebook.Tab", background=[("selected", CARD)], foreground=[("selected", MEITUAN)])
        style.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=TEXT, rowheight=26, borderwidth=0)
        style.configure("Treeview.Heading", background=CARD, foreground=MUTED, font=BODY_FONT)
        style.map("Treeview", background=[("selected", "#24403F")], foreground=[("selected", MEITUAN)])
        style.configure("Accent.Horizontal.TProgressbar", background=MEITUAN, troughcolor="#0E1A1B", bordercolor="#0E1A1B", lightcolor=MEITUAN, darkcolor=MEITUAN)
        style.configure("Vertical.TScrollbar", background=PANEL, troughcolor=INK, bordercolor=INK, arrowcolor=TEXT)

    # ================================================================ 总布局
    def _build_ui(self) -> None:
        header = ttk.Frame(self.root, style="Panel.TFrame", padding=(18, 10))
        header.pack(fill=tk.X)
        title_box = ttk.Frame(header, style="Panel.TFrame")
        title_box.pack(side=tk.LEFT)
        ttk.Label(title_box, text="美团买药 · 商品处理控制台", style="Title.TLabel").pack(side=tk.LEFT)
        ttk.Label(title_box, text="  自动上架已下架商品 · 多账号轮换", style="Sub.TLabel").pack(side=tk.LEFT, pady=(6, 0))
        self.status_var = tk.StringVar(value="就绪")
        self.status_badge = tk.Label(header, textvariable=self.status_var, background=PANEL,
                                     foreground=MUTED, font=("Microsoft YaHei UI", 10, "bold"))
        self.status_badge.pack(side=tk.RIGHT)

        notebook_frame = ttk.Frame(self.root, style="Bg.TFrame")
        notebook_frame.pack(fill=tk.BOTH, expand=True, padx=14, pady=(8, 0))
        self.notebook = ttk.Notebook(notebook_frame)
        self.notebook.pack(fill=tk.BOTH, expand=True)
        self._build_overview_tab()
        self._build_single_tab()
        self._restore_schedule_config()

        self.root.update_idletasks()

    def _restore_schedule_config(self) -> None:
        """启动时回填上次保存的定时配置（启用过则显示 cron）。"""
        data = _load_accounts_json()
        policy = data.get("policy") or {}
        cron = str(policy.get("schedule_cron") or "")
        if cron and policy.get("schedule_enabled"):
            self.schedule_status_var.set(f"上次配置：每天 cron={cron}（点「启动定时」生效）")
        if cron:
            # 每天 M H * * * 形式回填到时间输入；其余形式放高级框。
            parts = cron.split()
            if len(parts) == 5 and parts[2] == "*" and parts[3] == "*" and parts[4] == "*":
                try:
                    minute, hour = int(parts[0]), int(parts[1])
                    if 0 <= hour <= 23 and 0 <= minute <= 59:
                        self.schedule_hour_spin.set(f"{hour:02d}")
                        self.schedule_min_spin.set(f"{minute:02d}")
                        return
                except ValueError:
                    pass
            self.schedule_cron_var.set(cron)

    # ================================================================ 总览驾驶舱
    def _build_overview_tab(self) -> None:
        tab = ttk.Frame(self.notebook, style="Bg.TFrame", padding=(12, 10))
        self.notebook.add(tab, text="总览")

        top = ttk.Frame(tab, style="Bg.TFrame")
        top.pack(fill=tk.BOTH, expand=True)
        top.columnconfigure(1, weight=1)

        self._build_browser_card(top)
        self._build_accounts_card(top)
        self._build_task_card(top)

        log_box = ttk.Frame(tab, style="Panel.TFrame", padding=4)
        log_box.pack(fill=tk.BOTH, expand=True, pady=(8, 6))
        log_title = ttk.Frame(log_box, style="Panel.TFrame")
        log_title.pack(fill=tk.X, padx=4, pady=(2, 2))
        ttk.Label(log_title, text="运行日志", style="Section.TLabel").pack(side=tk.LEFT)
        ttk.Button(log_title, text="清空", style="Ghost.TButton", command=self._clear_log).pack(side=tk.RIGHT)
        self.log = tk.Text(log_box, height=7, wrap=tk.WORD, font=("Consolas", 9), state=tk.DISABLED,
                           background="#071011", foreground="#8FB5B2", insertbackground=TEXT, relief=tk.FLAT)
        scroll = ttk.Scrollbar(log_box, orient=tk.VERTICAL, command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        self.log.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)

        self._build_schedule_strip(tab)

    def _build_browser_card(self, parent: ttk.Frame) -> None:
        card = ttk.Frame(parent, style="Card.TFrame", padding=12)
        card.grid(row=0, column=0, sticky="nsw", padx=(0, 8))
        ttk.Label(card, text="① 浏览器连接", style="Section.TLabel").pack(anchor=tk.W)
        self.connection_var = tk.StringVar(value="未连接")
        self.connection_dot = tk.Label(card, text="●", background=CARD, foreground=MUTED)
        conn_line = ttk.Frame(card, style="Card.TFrame")
        conn_line.pack(anchor=tk.W, pady=(6, 4))
        self.connection_dot.pack(in_=conn_line, side=tk.LEFT)
        ttk.Label(conn_line, textvariable=self.connection_var, style="Card.TLabel").pack(side=tk.LEFT, padx=(4, 0))
        self.browser_start_button = ttk.Button(card, text="启动浏览器", style="Primary.TButton", command=self._start_browser)
        self.browser_start_button.pack(fill=tk.X, pady=(4, 2))
        self.browser_check_button = ttk.Button(card, text="检测连接", style="Ghost.TButton", command=self._check_connection)
        self.browser_check_button.pack(fill=tk.X, pady=2)
        ttk.Label(card, text="启动后如未自动登录，请在浏览器里完成登录，再点「检测连接」。",
                  style="Muted.TLabel", wraplength=240, justify=tk.LEFT).pack(anchor=tk.W, pady=(6, 0))

    def _build_accounts_card(self, parent: ttk.Frame) -> None:
        card = ttk.Frame(parent, style="Card.TFrame", padding=12)
        card.grid(row=0, column=1, sticky="nsew", padx=4)
        head = ttk.Frame(card, style="Card.TFrame")
        head.pack(fill=tk.X)
        ttk.Label(head, text="② 账号队列", style="Section.TLabel").pack(side=tk.LEFT)
        self.account_count_var = tk.StringVar(value="0 个启用")
        ttk.Label(head, textvariable=self.account_count_var, style="Muted.TLabel").pack(side=tk.RIGHT)
        toolbar = ttk.Frame(card, style="Card.TFrame")
        toolbar.pack(fill=tk.X, pady=(6, 4))
        ttk.Button(toolbar, text="＋ 添加账号", style="Primary.TButton", command=self._account_form_new).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(toolbar, text="编辑", style="Ghost.TButton", command=self._account_form_edit).pack(side=tk.LEFT, padx=2)
        ttk.Button(toolbar, text="删除", style="Ghost.TButton", command=self._account_delete).pack(side=tk.LEFT, padx=2)
        ttk.Button(toolbar, text="刷新", style="Ghost.TButton", command=self.refresh_account_panel).pack(side=tk.LEFT, padx=2)
        columns = ("on", "name", "login", "slider", "cats")
        self.account_tree = ttk.Treeview(card, columns=columns, show="headings", height=9)
        for key, text, width in (
            ("on", "启用", 46), ("name", "账号名称", 150), ("login", "登录方式", 90),
            ("slider", "滑块", 64), ("cats", "类目数", 56),
        ):
            self.account_tree.heading(key, text=text)
            self.account_tree.column(key, width=width, anchor="w", stretch=(key == "name"))
        self.account_tree.pack(fill=tk.BOTH, expand=True)
        self.account_tree.bind("<Double-1>", lambda _e: self._account_form_edit())
        self.account_tree.bind("<Return>", lambda _e: self._account_form_edit())
        self.account_tree.bind("<space>", lambda _e: self._account_form_edit())
        ttk.Label(card, text="选中账号后点「编辑」或双击、按回车即可打开编辑页。类目留空 = 处理全部已下架商品。",
                  style="Muted.TLabel").pack(anchor=tk.W, pady=(6, 0))
        self.refresh_account_panel()

    def _build_task_card(self, parent: ttk.Frame) -> None:
        card = ttk.Frame(parent, style="Card.TFrame", padding=12)
        card.grid(row=0, column=2, sticky="nse", padx=(8, 0))
        ttk.Label(card, text="③ 任务进度", style="Section.TLabel").pack(anchor=tk.W)
        self.batch_account_var = tk.StringVar(value="尚未开始")
        ttk.Label(card, textvariable=self.batch_account_var, style="Card.TLabel",
                  font=("Microsoft YaHei UI", 13, "bold"), foreground=MEITUAN).pack(anchor=tk.W, pady=(8, 2))
        self.batch_stage_var = tk.StringVar(value="等待启动")
        ttk.Label(card, textvariable=self.batch_stage_var, style="Muted.TLabel").pack(anchor=tk.W)
        self.batch_progress = ttk.Progressbar(card, mode="determinate", maximum=100, style="Accent.Horizontal.TProgressbar")
        self.batch_progress.pack(fill=tk.X, pady=(10, 8))

        stats = ttk.Frame(card, style="Card.TFrame")
        stats.pack(fill=tk.X, pady=(0, 8))
        self.batch_done_var = tk.StringVar(value="0")
        self.batch_skip_var = tk.StringVar(value="0")
        self.batch_fail_var = tk.StringVar(value="0")
        self.batch_human_var = tk.StringVar(value="0")
        for col, (name, var) in enumerate((("完成", self.batch_done_var), ("跳过", self.batch_skip_var),
                                           ("失败", self.batch_fail_var), ("待人工", self.batch_human_var))):
            cell = ttk.Frame(stats, style="Card.TFrame")
            cell.grid(row=0, column=col, sticky="nsew", padx=2)
            stats.columnconfigure(col, weight=1)
            ttk.Label(cell, text=name, style="StatName.TLabel").pack()
            ttk.Label(cell, textvariable=var, style="Stat.TLabel").pack()

        self.batch_mode_var = tk.StringVar(value="正式执行")
        mode_line = ttk.Frame(card, style="Card.TFrame")
        mode_line.pack(fill=tk.X, pady=(0, 6))
        ttk.Radiobutton(mode_line, text="正式执行", variable=self.batch_mode_var, value="正式执行",
                        style="TCheckbutton").pack(side=tk.LEFT, padx=(0, 10))
        ttk.Radiobutton(mode_line, text="只读预览", variable=self.batch_mode_var, value="只读预览",
                        style="TCheckbutton").pack(side=tk.LEFT)

        self.batch_start_button = ttk.Button(card, text="▶ 一键批量运行", style="Primary.TButton", command=self._batch_start)
        self.batch_start_button.pack(fill=tk.X, pady=2)
        self.batch_stop_button = ttk.Button(card, text="■ 安全停止", style="Danger.TButton", command=self._batch_stop,
                                            state=tk.DISABLED)
        self.batch_stop_button.pack(fill=tk.X, pady=2)

    def _build_schedule_strip(self, parent: ttk.Frame) -> None:
        strip = ttk.Frame(parent, style="Card.TFrame", padding=(12, 8))
        strip.pack(fill=tk.X)
        ttk.Label(strip, text="⏰ 每天定时运行", style="Section.TLabel").pack(side=tk.LEFT)
        # 每天模式：只选时间，内部转 cron（分 时 * * *）。
        self.schedule_time_var = tk.StringVar(value="09:00")
        time_line = ttk.Frame(strip, style="Card.TFrame")
        time_line.pack(side=tk.LEFT, padx=(12, 4))
        self.schedule_hour_spin = ttk.Spinbox(time_line, from_=0, to=23, width=3, justify="center",
                                              textvariable=tk.StringVar(value="09"),
                                              command=lambda: self._sync_time_from_spins())
        self.schedule_hour_spin.set("09")
        self.schedule_hour_spin.pack(side=tk.LEFT)
        ttk.Label(time_line, text=":", style="Card.TLabel").pack(side=tk.LEFT)
        self.schedule_min_spin = ttk.Spinbox(time_line, from_=0, to=59, width=3, justify="center",
                                             command=lambda: self._sync_time_from_spins())
        self.schedule_min_spin.set("00")
        self.schedule_min_spin.pack(side=tk.LEFT)
        # 默认每天模式，内部转 cron（分 时 * * *）。填写后以 cron 为准。
        self.schedule_cron_var = tk.StringVar(value="")
        ttk.Label(strip, text="高级cron:", style="Muted.TLabel").pack(side=tk.LEFT, padx=(14, 2))
        ttk.Entry(strip, textvariable=self.schedule_cron_var, width=13).pack(side=tk.LEFT)
        self.schedule_start_button = ttk.Button(strip, text="启动定时", style="Primary.TButton", command=self._schedule_builtin_start)
        self.schedule_start_button.pack(side=tk.LEFT, padx=(8, 2))
        self.schedule_stop_button = ttk.Button(strip, text="停止定时", style="Danger.TButton", command=self._schedule_builtin_stop,
                                               state=tk.DISABLED)
        self.schedule_stop_button.pack(side=tk.LEFT, padx=2)
        self.schedule_status_var = tk.StringVar(value="定时器未启动 · 默认每天 09:00")
        ttk.Label(strip, textvariable=self.schedule_status_var, style="Muted.TLabel").pack(side=tk.LEFT, padx=12)

    def _sync_time_from_spins(self) -> None:
        try:
            hour = int(float(self.schedule_hour_spin.get()))
            minute = int(float(self.schedule_min_spin.get()))
        except ValueError:
            return
        self.schedule_time_var.set(f"{hour:02d}:{minute:02d}")

    def _resolve_schedule_cron(self) -> str | None:
        """优先取高级 cron；为空则按时间转每天 cron。返回 None 表示输入非法。"""
        cron = self.schedule_cron_var.get().strip()
        if cron:
            return cron
        try:
            hour = int(float(self.schedule_hour_spin.get()))
            minute = int(float(self.schedule_min_spin.get()))
        except ValueError:
            return None
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None
        return f"{minute} {hour} * * *"

    # ================================================================ 单账号手动
    def _build_single_tab(self) -> None:
        tab = ttk.Frame(self.notebook, style="Bg.TFrame", padding=12)
        self.notebook.add(tab, text="单账号手动（高级）")

        left = ttk.Frame(tab, style="Bg.TFrame")
        left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 8))
        right = ttk.Frame(tab, style="Bg.TFrame")
        right.pack(side=tk.RIGHT, fill=tk.BOTH, expand=True)

        # 连接 + 凭据
        conn_box = ttk.LabelFrame(left, text="浏览器连接", style="Panel.TFrame", padding=8)
        conn_box.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(conn_box, text="CDP 地址").grid(row=0, column=0, sticky="w", padx=4, pady=4)
        self.cdp_var = tk.StringVar(value="http://127.0.0.1:9222")
        ttk.Entry(conn_box, textvariable=self.cdp_var, width=34).grid(row=0, column=1, sticky="we", padx=4, pady=4)
        conn_box.columnconfigure(1, weight=1)
        btn_row = ttk.Frame(conn_box, style="Panel.TFrame")
        btn_row.grid(row=1, column=0, columnspan=2, sticky="w", padx=4, pady=(0, 4))
        self.single_browser_start = ttk.Button(btn_row, text="启动浏览器", command=self._start_browser)
        self.single_browser_start.pack(side=tk.LEFT, padx=2)
        ttk.Button(btn_row, text="检测连接", command=self._check_connection).pack(side=tk.LEFT, padx=2)

        cred_box = ttk.LabelFrame(left, text="登录凭据（DPAPI 本机加密）", style="Panel.TFrame", padding=8)
        cred_box.pack(fill=tk.X, pady=(0, 8))
        self.account_var = tk.StringVar()
        self.password_var = tk.StringVar()
        self.credentials_status_var = tk.StringVar(value="登录凭据（本机加密）·未保存")
        ttk.Label(cred_box, text="账号").grid(row=0, column=0, sticky="w", padx=4, pady=4)
        ttk.Entry(cred_box, textvariable=self.account_var, width=16).grid(row=0, column=1, sticky="w", padx=4)
        ttk.Label(cred_box, text="密码").grid(row=0, column=2, sticky="w", padx=4, pady=4)
        ttk.Entry(cred_box, textvariable=self.password_var, width=16, show="●").grid(row=0, column=3, sticky="w", padx=4)
        ttk.Button(cred_box, text="保存凭据", command=self._save_credentials).grid(row=0, column=4, padx=2)
        ttk.Button(cred_box, text="清除", command=self._clear_credentials).grid(row=0, column=5, padx=2)
        ttk.Label(cred_box, textvariable=self.credentials_status_var, style="Muted.TLabel").grid(
            row=1, column=0, columnspan=6, sticky="w", padx=4, pady=(2, 0))
        self._refresh_credentials_status()

        ctrl_box = ttk.LabelFrame(left, text="任务控制", style="Panel.TFrame", padding=8)
        ctrl_box.pack(fill=tk.X, pady=(0, 8))
        self.scan_button = ttk.Button(ctrl_box, text="只读扫描", command=lambda: self._start(True))
        self.scan_button.pack(side=tk.LEFT, padx=4, pady=4)
        self.run_button = ttk.Button(ctrl_box, text="开始持续处理", style="Primary.TButton", command=lambda: self._start(False))
        self.run_button.pack(side=tk.LEFT, padx=4, pady=4)
        self.stop_button = ttk.Button(ctrl_box, text="安全停止", style="Danger.TButton", command=self._request_stop,
                                      state=tk.DISABLED)
        self.stop_button.pack(side=tk.LEFT, padx=4, pady=4)

        tree_box = ttk.LabelFrame(left, text="处理类目（默认全选）", style="Panel.TFrame", padding=8)
        tree_box.pack(fill=tk.BOTH, expand=True)
        self.category_vars: dict[str, tk.BooleanVar] = {}
        cat_grid = ttk.Frame(tree_box, style="Panel.TFrame")
        cat_grid.pack(fill=tk.BOTH, expand=True)
        # 与批量语义一致：默认全选（批量中类目留空 = 处理全部）。
        for index, path in enumerate(SELECTABLE_CATEGORY_PATHS):
            var = tk.BooleanVar(value=True)
            self.category_vars[path.display] = var
            ttk.Checkbutton(cat_grid, text=path.level3, variable=var).grid(row=index // 2, column=index % 2, sticky="w", pady=2)
        cat_row = ttk.Frame(tree_box, style="Panel.TFrame")
        cat_row.pack(fill=tk.X, pady=(4, 0))
        ttk.Button(cat_row, text="全选", style="Ghost.TButton", command=lambda: self._set_all_categories(True)).pack(side=tk.LEFT, padx=2)
        ttk.Button(cat_row, text="全不选", style="Ghost.TButton", command=lambda: self._set_all_categories(False)).pack(side=tk.LEFT, padx=2)

        self._build_current_panel(right)

    def _set_all_categories(self, checked: bool) -> None:
        for var in self.category_vars.values():
            var.set(checked)

    def _build_current_panel(self, right: ttk.Frame) -> None:
        current = ttk.Frame(right, style="Panel.TFrame", padding=16)
        current.pack(fill=tk.BOTH, expand=True)
        ttk.Label(current, text="当前商品", style="Section.TLabel", font=("Microsoft YaHei UI", 12, "bold")).pack(anchor=tk.W)
        self.current_title_var = tk.StringVar(value="等待任务")
        self.row_key_var = tk.StringVar(value="-")
        self.stage_var = tk.StringVar(value="就绪")
        ttk.Label(current, textvariable=self.current_title_var, style="Panel.TLabel",
                  font=("Microsoft YaHei UI", 17, "bold"), wraplength=680, foreground=MEITUAN).pack(anchor=tk.W, pady=(16, 12))
        for name, variable in (("行标识", self.row_key_var), ("当前阶段", self.stage_var), ("本页排除", self.exclusions_var)):
            row = ttk.Frame(current, style="Card.TFrame", padding=10)
            row.pack(fill=tk.X, pady=4)
            ttk.Label(row, text=name, style="StatName.TLabel", width=10).pack(side=tk.LEFT)
            ttk.Label(row, textvariable=variable, style="Panel.TLabel", background=CARD).pack(side=tk.LEFT)

    # ================================================================ 账号管理
    def refresh_account_panel(self) -> None:
        if not hasattr(self, "account_tree"):
            return
        for item in self.account_tree.get_children():
            self.account_tree.delete(item)
        data = _load_accounts_json()
        enabled = sum(1 for a in data.get("accounts", []) if a.get("enabled"))
        self.account_count_var.set(f"{enabled} 个启用 / {len(data['accounts'])} 个")
        for account in data.get("accounts", []):
            mode = "autofill"
            cred = account.get("credential")
            if isinstance(cred, dict):
                mode = cred.get("mode", "autofill")
            self.account_tree.insert("", tk.END, iid=str(account.get("id", "")),
                values=("●" if account.get("enabled") else "○",
                        account.get("name", account.get("id", "")),
                        _LOGIN_MODE_MAP.get(mode, mode),
                        f"{account.get('slider_retry', 3)}×",
                        str(len(account.get("categories") or []))))

    def _account_form_window(self, title: str, existing: dict | None = None) -> tuple[dict, bool]:
        dialog = tk.Toplevel(self.root)
        dialog.title(title)
        dialog.configure(bg=INK)
        dialog.transient(self.root)
        dialog.resizable(True, True)
        result: dict = {}
        confirmed = {"ok": False}

        fields = {
            "name": tk.StringVar(value=(existing or {}).get("name", "")),
            "enabled": tk.BooleanVar(value=bool((existing or {}).get("enabled", True))),
            "login_mode": tk.StringVar(value=_LOGIN_MODE_MAP.get(
                (existing or {}).get("credential", {}).get("mode", "autofill") if isinstance((existing or {}).get("credential"), dict) else "autofill", "自动填表（保存的账号密码）")),
            "password": tk.StringVar(),
            "slider_retry": tk.StringVar(value=str((existing or {}).get("slider_retry", 3))),
            "slider_wait_human": tk.StringVar(value=str((existing or {}).get("slider_wait_human", 30))),
            "id": tk.StringVar(value=(existing or {}).get("id", "")),
            "cdp_port": tk.StringVar(value=str((existing or {}).get("cdp_port", "9221"))),
            "profile_dir": tk.StringVar(value=(existing or {}).get("profile_dir", "") if isinstance((existing or {}).get("profile_dir"), str) else ""),
        }

        body = ttk.Frame(dialog, style="Bg.TFrame", padding=14)
        body.pack(fill=tk.BOTH, expand=True)
        # 账号名称（新建时名称即 ID；编辑时展示既有名称）
        ttk.Label(body, text="账号名称", style="Section.TLabel").pack(anchor=tk.W, pady=(0, 6))
        ttk.Entry(body, textvariable=fields["name"], width=30).pack(fill=tk.X)
        check_line = ttk.Frame(body, style="Bg.TFrame")
        check_line.pack(fill=tk.X, pady=(2, 0))
        ttk.Checkbutton(check_line, text="启用此账号", variable=fields["enabled"]).pack(anchor=tk.W)
        if existing is not None:
            ttk.Label(body, text=f"账号 ID：{existing.get('id', '')}", style="Muted.TLabel").pack(anchor=tk.W)

        ttk.Separator(body).pack(fill=tk.X, pady=8)
        ttk.Label(body, text="登录方式", style="Section.TLabel").pack(anchor=tk.W, pady=(0, 6))
        login_grid = ttk.Frame(body, style="Bg.TFrame")
        login_grid.pack(fill=tk.X)
        ttk.Label(login_grid, text="方式").grid(row=0, column=0, sticky="w", padx=6, pady=4)
        ttk.Combobox(login_grid, textvariable=fields["login_mode"], values=[label for _, label in _LOGIN_MODES],
                     state="readonly", width=26).grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(login_grid, text="密码（自动填表用）").grid(row=1, column=0, sticky="w", padx=6, pady=4)
        ttk.Entry(login_grid, textvariable=fields["password"], show="●", width=28).grid(row=1, column=1, sticky="w", padx=6)

        ttk.Separator(body).pack(fill=tk.X, pady=8)
        ttk.Label(body, text="滑块验证（browser_saved 模式）", style="Section.TLabel").pack(anchor=tk.W, pady=(0, 6))
        slider_grid = ttk.Frame(body, style="Bg.TFrame")
        slider_grid.pack(fill=tk.X)
        ttk.Label(slider_grid, text="自动重试次数").grid(row=0, column=0, sticky="w", padx=6, pady=4)
        ttk.Spinbox(slider_grid, from_=0, to=10, textvariable=fields["slider_retry"], width=8).grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(slider_grid, text="人工等待（秒）").grid(row=1, column=0, sticky="w", padx=6, pady=4)
        ttk.Spinbox(slider_grid, from_=0, to=300, textvariable=fields["slider_wait_human"], width=8).grid(row=1, column=1, sticky="w", padx=6)

        ttk.Separator(body).pack(fill=tk.X, pady=8)
        ttk.Label(body, text="高级设置（一般无需修改）", style="Section.TLabel").pack(anchor=tk.W, pady=(0, 6))
        adv = ttk.Frame(body, style="Bg.TFrame")
        adv.pack(fill=tk.X)
        ttk.Label(adv, text="账号 ID").grid(row=0, column=0, sticky="w", padx=6, pady=4)
        ttk.Entry(adv, textvariable=fields["id"], width=14).grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(adv, text="CDP 端口").grid(row=0, column=2, sticky="w", padx=6, pady=4)
        ttk.Entry(adv, textvariable=fields["cdp_port"], width=8).grid(row=0, column=3, sticky="w", padx=6)
        ttk.Label(adv, text="Profile 目录（留空=自动）").grid(row=1, column=0, sticky="w", padx=6, pady=4)
        ttk.Entry(adv, textvariable=fields["profile_dir"], width=30).grid(row=1, column=1, columnspan=3, sticky="w", padx=6)

        def on_ok() -> None:
            aid = fields["id"].get().strip()
            if not aid:
                messagebox.showerror("参数错误", "账号 ID 不能为空。", parent=dialog)
                return
            try:
                port = int(fields["cdp_port"].get())
                if not 1 <= port <= 65535:
                    raise ValueError
            except ValueError:
                messagebox.showerror("参数错误", "CDP 端口必须是 1–65535 的数字。", parent=dialog)
                return
            result.update({
                "id": aid,
                "name": fields["name"].get().strip() or aid,
                "enabled": bool(fields["enabled"].get()),
                "login_mode": _LOGIN_MODE_REV.get(fields["login_mode"].get(), "autofill"),
                "password": fields["password"].get(),
                "slider_retry": int(fields["slider_retry"].get() or 3),
                "slider_wait_human": int(fields["slider_wait_human"].get() or 30),
                "cdp_port": str(port),
                "profile_dir": fields["profile_dir"].get().strip(),
            })
            confirmed["ok"] = True
            dialog.destroy()

        btns = ttk.Frame(body, style="Bg.TFrame")
        btns.pack(fill=tk.X, pady=(10, 0))
        ttk.Button(btns, text="取消", command=dialog.destroy).pack(side=tk.RIGHT, padx=4)
        ttk.Button(btns, text="保存账号", style="Primary.TButton", command=on_ok).pack(side=tk.RIGHT, padx=4)

        # 居中：等所有控件渲染后计算自然大小
        dialog.update_idletasks()
        w = max(dialog.winfo_reqwidth(), 520)
        h = min(dialog.winfo_reqheight() + 10, self.root.winfo_screenheight() - 100)
        x = self.root.winfo_rootx() + (self.root.winfo_width() - w) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - h) // 2
        dialog.geometry(f"{w}x{h}+{x}+{y}")

        self.root.wait_window(dialog)
        return result, confirmed["ok"]

    def _account_form_new(self) -> None:
        fields, ok = self._account_form_window("添加账号")
        if not ok:
            return
        data = _load_accounts_json()
        for a in data["accounts"]:
            if a.get("id") == fields["id"]:
                messagebox.showerror("参数错误", f"账号 ID「{fields['id']}」已存在。")
                return
        data["accounts"].append({
            "id": fields["id"], "name": fields["name"],
            "enabled": fields["enabled"], "cdp_port": fields["cdp_port"],
            "credential": {"mode": fields["login_mode"]},
            "categories": [], "profile_dir": fields["profile_dir"],
            "slider_retry": fields["slider_retry"], "slider_wait_human": fields["slider_wait_human"],
        })
        _save_accounts_json(data)
        if fields.get("password"):
            self._save_account_password(fields["id"], fields["password"])
        self.refresh_account_panel()
        self._append_log(f"已添加账号「{fields['name']}」。\n")

    def _account_form_edit(self) -> None:
        selection = self.account_tree.selection()
        if not selection:
            messagebox.showwarning("提示", "请先在列表中选中一个账号。")
            return
        iid = selection[0]
        data = _load_accounts_json()
        account = next((a for a in data["accounts"] if str(a.get("id")) == iid), None)
        if account is None:
            return
        fields, ok = self._account_form_window(f"编辑账号「{account.get('name', account.get('id'))}」", account)
        if not ok:
            return
        account["name"] = fields["name"]
        account["enabled"] = fields["enabled"]
        account["cdp_port"] = fields["cdp_port"]
        account["credential"] = {"mode": fields["login_mode"]}
        account["profile_dir"] = fields["profile_dir"]
        account["slider_retry"] = fields["slider_retry"]
        account["slider_wait_human"] = fields["slider_wait_human"]
        _save_accounts_json(data)
        if fields.get("password"):
            self._save_account_password(account["id"], fields["password"])
        self.refresh_account_panel()
        self._append_log(f"账号「{account['name']}」已更新。\n")

    def _account_delete(self) -> None:
        selection = self.account_tree.selection()
        if not selection:
            messagebox.showwarning("提示", "请先在列表中选中一个账号。")
            return
        iid = selection[0]
        data = _load_accounts_json()
        target = next((a for a in data["accounts"] if str(a.get("id")) == iid), None)
        if target is None:
            return
        if not messagebox.askyesno("删除账号", f"确定删除账号「{target.get('name', iid)}」？"):
            return
        data["accounts"] = [a for a in data["accounts"] if str(a.get("id")) != iid]
        _save_accounts_json(data)
        self.refresh_account_panel()
        self._append_log(f"账号「{target.get('name', iid)}」已删除。\n")

    def _save_account_password(self, account_id: str, password: str) -> None:
        path = _CREDS_DIR / f"credentials-{account_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            save_credentials(account_id, password, path=path)
            self._append_log(f"账号「{account_id}」密码已加密保存。\n")
        except CredentialError as exc:
            messagebox.showerror("凭据保存失败", str(exc))

    # ================================================================ 浏览器
    def _request_stop(self) -> None:
        if self.active_mode != "single" or self.stop_event is None:
            return
        self.stop_event.set()
        self.stop_button.configure(state=tk.DISABLED)
        self._set_status("停止请求已发送，将在当前动作完成后停止", MUTED)
        self._append_log("已请求安全停止。\n")

    def _check_connection(self) -> None:
        if self.active_mode == "batch":
            return
        endpoint = self._get_endpoint()
        if endpoint is None:
            return
        operation_id = self._set_running(True, "single", "正在检测浏览器连接", cancellable=False)
        threading.Thread(target=self._check_connection_worker, args=(endpoint, operation_id), daemon=True).start()

    def _check_connection_worker(self, endpoint: str, operation_id: int) -> None:
        result = ("未连接", MUTED, "未检测到 Chrome 连接。")
        try:
            response = probe_cdp(endpoint)
            if response is None:
                result = ("未连接", MUTED, "未检测到 Chrome CDP 连接。")
            elif classify_cdp_response(response) == "chrome":
                result = ("已连接", MINT, "Chrome CDP 已连接。")
            else:
                result = ("端口被占用", DANGER, "指定端口不是 Chrome，未接管。")
        except Exception as exc:
            result = ("未连接", DANGER, f"检测失败: {exc}")
        finally:
            self.messages.put(("connection", operation_id, result[:2]))
            self.messages.put(("browser_done", operation_id, result[2]))

    def _start_browser(self) -> None:
        if self.active_mode == "batch":
            return
        endpoint = self._get_endpoint()
        if endpoint is None:
            return
        operation_id = self._set_running(True, "single", "正在启动浏览器…", cancellable=False)
        self._append_log("正在安全启动或复用 Chrome……\n")
        threading.Thread(target=self._start_browser_worker, args=(endpoint, operation_id), daemon=True).start()

    def _start_browser_worker(self, endpoint: str, operation_id: int) -> None:
        """启动/复用 Chrome；端口被占用时自动切换到可用端口（换机一键连接）。"""
        try:
            result = ensure_chrome(endpoint)
            if not result.ok:
                self.messages.put(("connection", operation_id, ("未连接", DANGER)))
                self.messages.put(("browser_done", operation_id, result.message))
                return
            # 端口自动切换生效时，把实际端点回填到输入框，后续检测/运行沿用。
            if result.endpoint and result.endpoint != endpoint:
                self.messages.put(("log", operation_id, f"{result.message}\n"))
                self.messages.put(("endpoint", operation_id, result.endpoint))
            try:
                navigation = asyncio.run(open_product_list(result.endpoint or endpoint))
            except Exception as exc:  # noqa: BLE001
                # Chrome 已打开：提示待登录，不当作启动失败。
                self.messages.put(("connection", operation_id, ("已启动，待登录", MEITUAN)))
                self.messages.put(("browser_done", operation_id,
                                   f"浏览器已启动。请在弹出的 Chrome 中完成登录后，点击「检测连接」。\n（{type(exc).__name__}: {exc}）"))
                return
            if navigation.ok:
                self.messages.put(("connection", operation_id, ("已连接，商品列表就绪", MINT)))
                self.messages.put(("browser_done", operation_id, "已连接并确认进入商品「已下架」列表。"))
                return
            # 启动成功但业务态未就绪（未登录等）：软提示。
            self.messages.put(("connection", operation_id, ("已启动，需登录", MEITUAN)))
            self.messages.put(("browser_done", operation_id,
                               f"浏览器已启动。{navigation.message} 请在浏览器中完成登录后点击「检测连接」。"))
        except Exception as exc:  # noqa: BLE001
            self.messages.put(("connection", operation_id, ("未连接", DANGER)))
            self.messages.put(("browser_done", operation_id, f"启动浏览器失败: {exc}"))

    def _get_endpoint(self) -> str | None:
        endpoint = self.cdp_var.get().strip()
        if not endpoint:
            messagebox.showerror("参数错误", "CDP 地址不能为空。")
            return None
        try:
            parsed = urlsplit(endpoint)
        except ValueError:
            messagebox.showerror("参数错误", "CDP 地址需包含 http/https、主机名与端口。")
            return None
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            messagebox.showerror("参数错误", "CDP 地址需包含 http/https 和主机名。")
            return None
        try:
            port = parsed.port
        except ValueError:
            messagebox.showerror("参数错误", "CDP 地址端口必须是数字。")
            return None
        if port is not None and not 1 <= port <= 65535:
            messagebox.showerror("参数错误", "CDP 端口超出范围。")
            return None
        return endpoint

    # ================================================================ 单账号任务
    def _start(self, dry_run: bool) -> None:
        if self.active_mode == "batch":
            return
        selected = [p for p, v in self.category_vars.items() if v.get()]
        if not selected:
            messagebox.showerror("参数错误", "至少勾选一个完整三级类目。")
            return
        cdp = self._get_endpoint()
        if cdp is None:
            return
        if not dry_run and not messagebox.askyesno("确认持续处理",
            "本次最多处理 1000 件符合门禁的商品，达到上限后安全停止。\n\n请确认当前位于「已下架」列表。",
            icon=messagebox.WARNING):
            return
        self._final_status = None
        self.stop_event = threading.Event()
        mode = "只读扫描" if dry_run else "持续处理"
        operation_id = self._set_running(True, "single", f"{mode}中", cancellable=True)
        self._append_log(f"\n{'=' * 72}\n开始{mode}（遍历全部分页）\n")
        argv = ["--cdp", cdp, "--categories", ",".join(selected)]
        argv.append("--dry-run" if dry_run else "--execute")
        if not dry_run:
            argv.extend(["--max", "1000"])
        threading.Thread(target=self._run_worker, args=(argv, self.stop_event, operation_id), daemon=True).start()

    def _run_worker(self, argv: list[str], stop_event: threading.Event, operation_id: int) -> None:
        exit_code = 1
        error = ""
        try:
            exit_code = asyncio.run(amain(argv, stop_event=stop_event,
                on_event=lambda e: self.messages.put(("event", operation_id, e)),
                on_log=lambda t: self.messages.put(("log", operation_id, f"{t}\n"))))
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        finally:
            self.messages.put(("done", operation_id, (exit_code, error)))

    # ================================================================ 批量任务
    def _batch_start(self) -> None:
        if self.active_mode == "batch":
            return
        data = _load_accounts_json()
        enabled = [a for a in data.get("accounts", []) if a.get("enabled")]
        if not enabled:
            messagebox.showwarning("提示", "账号队列里还没有启用账号。请先在「＋ 添加账号」里添加。")
            return
        preview = self.batch_mode_var.get() == "只读预览"
        label = "只读预览" if preview else "正式执行"
        if not messagebox.askyesno("一键批量运行", f"将按顺序处理 {len(enabled)} 个启用账号（{label}），确定启动？"):
            return
        self._reset_batch_stats()
        operation_id = self._set_running(True, "batch", f"批量运行中（{len(enabled)} 个账号）", cancellable=True)
        self.batch_stop_button.configure(state=tk.NORMAL)
        self.batch_progress.configure(value=0)
        self.batch_account_var.set("准备启动")
        self.batch_stage_var.set(f"{len(enabled)} 个账号排队中")
        worker = threading.Thread(target=self._run_batch_worker, args=(str(ACCOUNTS_FILE), preview, operation_id),
                                  daemon=True)
        worker.start()

    def _batch_stop(self) -> None:
        """安全停止批量任务：检查当前模式且 stop_event 已设置后再触发。"""
        if self.stop_event is None or not isinstance(self.stop_event, threading.Event):
            return
        # 只在批量运行时才响应停止
        if self.active_mode != "batch":
            return
        self.stop_event.set()
        self.batch_stop_button.configure(state=tk.DISABLED)
        self._append_log("停止请求已发送给批量任务。\n")

    def _run_batch_worker(self, accounts_file: str, dry_run: bool, operation_id: int) -> None:
        stop_event = threading.Event()
        self.stop_event = stop_event
        try:
            result = run_batch(accounts_file=accounts_file, dry_run=dry_run,
                               on_event=lambda e: self.messages.put(("event", operation_id, e)),
                               stop_event=stop_event)
            self.messages.put(("done", operation_id, (0, result)))
        except Exception as exc:
            self.messages.put(("done", operation_id, (1, f"{type(exc).__name__}: {exc}")))

    def _reset_batch_stats(self) -> None:
        for var in (self.batch_done_var, self.batch_skip_var, self.batch_fail_var, self.batch_human_var):
            var.set("0")

    def _handle_batch_event(self, event: RunEvent) -> None:
        account = event.account_name or event.account_id or "-"
        if event.kind == "batch_account_start":
            self.batch_account_var.set(f"账号：{account}")
            self.batch_stage_var.set("正在登录并扫描")
        elif event.kind == "down_list_ready":
            self.batch_stage_var.set(f"已进入「已下架」列表")
        elif event.kind == "down_list_enter_failed":
            self.batch_stage_var.set("进入已下架失败，自动恢复中…")
        elif event.kind == "account_logout":
            self.batch_stage_var.set(f"已退出 {account}")
        elif event.kind == "account_switch":
            self.batch_stage_var.set(f"切换账号：{account} → 下一个")
        elif event.kind == "profile_conflict_warning":
            if event.message:
                self._append_log(f"[警告] {event.message}\n")
        elif event.kind in ("batch_retry", "recovering_page"):
            self.batch_stage_var.set(event.message or "准备重试")
        elif event.kind == "slider_failed":
            self.batch_stage_var.set(f"滑块失败：{account}")
            self.batch_human_var.set(str(int(self.batch_human_var.get()) + 1))
        elif event.kind == "waiting_human":
            self.batch_stage_var.set(f"等待人工：{account}")
            self.batch_human_var.set(str(int(self.batch_human_var.get()) + 1))
        elif event.kind == "account_timeout":
            self.batch_stage_var.set(f"超时：{account}")
        if event.status == RunStatus.PROCESSING_ITEM:
            self.batch_stage_var.set(f"处理中：{account}")
        if event.summary is not None:
            s = event.summary
            self.batch_done_var.set(str(s.done))
            self.batch_skip_var.set(str(s.skipped + s.blocked))
            self.batch_fail_var.set(str(s.failed))
        if event.message:
            self._append_log(f"[{event.kind}] {event.message}\n")

    # ================================================================ 定时任务
    def _schedule_builtin_start(self) -> None:
        cron = self._resolve_schedule_cron()
        if cron is None:
            messagebox.showerror("参数错误", "定时时间不合法：小时 0–23、分钟 0–59。")
            return
        try:
            from croniter import croniter
            next_ts = croniter(cron, time.localtime(time.time())).get_next(ret_type=float)
        except ImportError:
            messagebox.showerror("依赖缺失", "内置定时器需要 croniter，请执行：pip install croniter")
            return
        except Exception as exc:
            messagebox.showerror("表达式错误", f"Cron 表达式无法解析：{exc}")
            return
        data = _load_accounts_json()
        data.setdefault("policy", {})["schedule_enabled"] = True
        data["policy"]["schedule_cron"] = cron
        _save_accounts_json(data)
        self.schedule_start_button.configure(state=tk.DISABLED)
        self.schedule_stop_button.configure(state=tk.NORMAL)
        next_text = time.strftime("%m-%d %H:%M", time.localtime(next_ts))
        self.schedule_status_var.set(f"已启动 · 下次运行：{next_text}")
        self._schedule_thread = threading.Thread(target=self._schedule_thread_worker, args=(cron,), daemon=True)
        self._schedule_thread.start()
        self._append_log(f"定时任务已启动，cron={cron}\n")

    def _schedule_builtin_stop(self) -> None:
        self._schedule_thread = None
        data = _load_accounts_json()
        if "policy" in data:
            data["policy"]["schedule_enabled"] = False
            _save_accounts_json(data)
        self.schedule_start_button.configure(state=tk.NORMAL)
        self.schedule_stop_button.configure(state=tk.DISABLED)
        self.schedule_status_var.set("定时器未启动")
        self._append_log("定时任务已停止。\n")

    def _schedule_thread_worker(self, cron: str) -> None:
        try:
            from croniter import croniter
        except ImportError:
            return
        try:
            cron_iter = croniter(cron, time.localtime(time.time()))
            next_trigger = cron_iter.get_next(ret_type=float)
        except Exception:
            return
        while True:
            if self._schedule_thread is None:
                break
            now = time.time()
            # 防重入：已有批量在跑则跳过本次触发，等下一个周期。
            if now >= next_trigger and self.active_mode == "batch":
                self.messages.put(("log", self.operation_id, "[定时器] 上一次批量仍在运行，跳过本次触发。\n"))
                cron_iter = croniter(cron, time.localtime(time.time()))
                next_trigger = cron_iter.get_next(ret_type=float)
                continue
            if now >= next_trigger:
                # 通知 GUI 进入批量模式（事件路由与按钮态），结束后退出。
                self.messages.put(("mode", self.operation_id, ("batch", f"定时触发 · {time.strftime('%H:%M')}")))
                self.messages.put(("log", self.operation_id, "[定时器] 触发，开始批量运行…\n"))
                stop_event = threading.Event()
                self.stop_event = stop_event
                try:
                    result = run_batch(accounts_file=str(ACCOUNTS_FILE), dry_run=False,
                                       on_event=lambda e: self.messages.put(("event", self.operation_id, e)),
                                       stop_event=stop_event)
                    self.messages.put(("log", self.operation_id,
                                       f"[定时器] 完成：处理 {result.processed}，成功 {result.done}\n"))
                except Exception as exc:
                    self.messages.put(("log", self.operation_id, f"[定时器] 运行异常：{exc}\n"))
                finally:
                    self.messages.put(("mode", self.operation_id, ("idle", "")))
                    self.stop_event = None
                cron_iter = croniter(cron, time.localtime(time.time()))
                next_trigger = cron_iter.get_next(ret_type=float)
                self.messages.put(("schedule_status", self.operation_id,
                                   f"已启动 · 下次运行：{time.strftime('%m-%d %H:%M', time.localtime(next_trigger))}"))
            time.sleep(5)

    # ================================================================ 凭据
    def _refresh_credentials_status(self) -> None:
        try:
            loaded = load_credentials()
            self.credentials_status_var.set("已保存凭据：启动浏览器时将自动尝试登录" if loaded else "登录凭据（本机加密）·未保存")
        except CredentialError:
            self.credentials_status_var.set("登录凭据（本机加密）·不可用，请重新保存")

    def _save_credentials(self) -> None:
        account, password = self.account_var.get().strip(), self.password_var.get()
        if not account or not password:
            messagebox.showerror("参数错误", "账号和密码都不能为空。")
            return
        try:
            save_credentials(account, password)
        except CredentialError as exc:
            messagebox.showerror("保存凭据失败", str(exc))
            return
        self.password_var.set("")
        self._refresh_credentials_status()
        self._append_log("登录凭据已加密保存到当前 Windows 用户目录。\n")

    def _clear_credentials(self) -> None:
        try:
            clear_credentials()
        except CredentialError as exc:
            messagebox.showerror("清除凭据失败", str(exc))
            return
        self.account_var.set("")
        self.password_var.set("")
        self._refresh_credentials_status()
        self._append_log("已清除本地加密登录凭据。\n")

    # ================================================================ 消息泵
    def _drain_messages(self) -> None:
        logs: list[str] = []

        def flush_logs() -> None:
            if logs:
                self._append_log("".join(logs))
                logs.clear()

        for _ in range(200):
            try:
                kind, operation_id, value = self.messages.get_nowait()
            except queue.Empty:
                break
            if operation_id != self.operation_id:
                continue
            try:
                if kind == "log":
                    logs.append(str(value))
                elif kind == "mode":
                    flush_logs()
                    new_mode, note = value
                    if new_mode == "batch":
                        self.active_mode = "batch"
                        if note:
                            self._set_status(note, MEITUAN)
                    else:
                        self.active_mode = "idle"
                elif kind == "event":
                    flush_logs()
                    self._handle_run_event(value)
                elif kind == "connection":
                    flush_logs()
                    text, color = value
                    self.connection_var.set(str(text))
                    self.connection_dot.configure(foreground=str(color))
                elif kind == "endpoint":
                    flush_logs()
                    # 端口自动切换后回填实际端点，后续检测/运行沿用同一端口。
                    self.cdp_var.set(str(value))
                elif kind == "schedule_status":
                    flush_logs()
                    self.schedule_status_var.set(str(value))
                elif kind == "browser_done":
                    flush_logs()
                    self._append_log(f"{value}\n")
                    self._set_running(False, "idle", str(value), cancellable=False)
                elif kind == "done":
                    flush_logs()
                    code, error = value
                    self._handle_worker_done(int(code), str(error))
            except Exception as exc:  # noqa: BLE001
                # 单条消息处理失败不得杀死消息泵（after 回调链断掉 = 界面假死）。
                flush_logs()
                self._append_log(f"[界面] 消息处理异常：{type(exc).__name__}: {exc}\n")
        flush_logs()
        self.root.after(50, self._drain_messages)

    def _handle_run_event(self, event: RunEvent) -> None:
        if self.active_mode == "batch":
            self._handle_batch_event(event)
            return
        if event.page:
            self.page_var.set(str(event.page))
        if event.total_pages is not None:
            self.total_pages_var.set(str(event.total_pages))
        if event.title:
            self.current_title_var.set(event.title)
        if event.row_key:
            self.row_key_var.set(event.row_key)
        stage_names = {
            "dry_run": "只读扫描", "process_one": "处理中", "done": "完成", "submitted": "已提交",
            "skip": "跳过", "blocked": "阻断", "fail": "失败", "need_human": "需要人工",
            "recovering_page": "恢复页面",
        }
        if event.stage:
            self.stage_var.set(stage_names.get(event.stage, event.stage))
        if event.summary is not None:
            self._update_summary(event.summary)
        if event.page_scan_stats is not None:
            self.page_candidates_var.set(str(event.page_scan_stats.candidates_before_dedup))
            self.exclusions_var.set("本页排除：" + event.page_scan_stats.exclusion_summary())
        if event.message:
            self._append_log(f"[{event.kind}] {event.message}\n")

        if event.status == RunStatus.RECOVERING_PAGE:
            self._set_status(f"页面恢复中{('：' + event.message) if event.message else ''}", MUTED)
        elif event.kind == "list_ready":
            self._set_status("列表已恢复，继续运行" if self.active_mode == "single" else "列表已就绪", MINT)
        elif event.status == RunStatus.WAITING_HUMAN:
            self._final_status = event.status
            self._set_status("等待人工介入", MEITUAN)
            messagebox.showwarning("需要人工介入", event.message or "流程报告需要人工介入。")
        elif event.kind == "slider_failed":
            self._final_status = RunStatus.WAITING_HUMAN
            self._set_status("滑块验证失败", MEITUAN)
            messagebox.showwarning("滑块验证失败", event.message or "滑块验证失败，需要人工处理。")
        elif event.status == RunStatus.STOP_REQUESTED:
            self._set_status("正在安全停止", MUTED)
        elif event.status == RunStatus.STOPPED:
            self._final_status = event.status
            self._set_status("已安全停止", MUTED)
        elif event.status == RunStatus.COMPLETED:
            self._final_status = event.status
            self._set_status("全部分页处理完成", MINT)
        elif event.status == RunStatus.PROCESSING_ITEM:
            self._set_status("正在处理商品", MUTED)
        elif event.status == RunStatus.SCANNING_PAGE:
            self._set_status("正在扫描分页", MUTED)

    def _update_summary(self, summary: RunSummary) -> None:
        self.processed_var.set(str(summary.processed))
        self.done_var.set(str(summary.done))
        self.skipped_var.set(str(summary.skipped + summary.blocked))
        self.failed_var.set(str(summary.failed))
        self.candidates_var.set(str(summary.actionable_total))

    def _handle_worker_done(self, code: int, error: str = "") -> None:
        if self.active_mode == "batch":
            self._finalize_batch(code, error)
            return
        previous = self.status_var.get()
        final_status = getattr(self, "_final_status", None)
        if final_status == RunStatus.WAITING_HUMAN:
            status = previous
        elif final_status == RunStatus.STOPPED:
            status = "已安全停止"
        elif final_status == RunStatus.COMPLETED and code == 0:
            status = "全部分页处理完成"
        elif code == 0:
            status = "运行完成"
        else:
            detail = error or f"后台流程退出，代码 {code}。"
            status = f"运行失败：{detail}"
            messagebox.showwarning("运行未完成", detail)
        self._set_running(False, "idle", status, cancellable=False)
        self.stop_event = None

    def _finalize_batch(self, code: int, error: str = "") -> None:
        self.batch_stop_button.configure(state=tk.DISABLED)
        self._set_running(False, "idle", "批量运行完成", cancellable=False)
        if code != 0:
            detail = error or f"批量任务异常退出（代码 {code}）。"
            self._set_status("批量运行异常", DANGER)
            self._append_log(f"批量运行失败：{detail}\n")
            messagebox.showwarning("批量运行未完成", detail)
            return
        done = int(self.batch_done_var.get())
        skipped = int(self.batch_skip_var.get())
        failed = int(self.batch_fail_var.get())
        human = int(self.batch_human_var.get())
        self._set_status("批量运行完成", MINT)
        self.batch_stage_var.set(f"完成 · 成功 {done} · 跳过 {skipped} · 失败 {failed} · 待人工 {human}")
        self.batch_progress.configure(value=100)
        self.stop_event = None

    # ================================================================ 工具
    def _set_status(self, text: str, color: str) -> None:
        self.status_var.set(text)
        self.status_badge.configure(foreground=color)

    def _set_running(self, running: bool, mode: str, status: str, *, cancellable: bool) -> int:
        if running:
            self.operation_id += 1
            self.active_mode = mode
        else:
            self.active_mode = "idle"
        self._set_status(status, MEITUAN if running else MINT)

        single_buttons = (self.scan_button, self.run_button, self.browser_start_button,
                          self.browser_check_button, self.single_browser_start)
        for button in single_buttons:
            button.configure(state=tk.DISABLED if (running and mode == "single") else tk.NORMAL)
        batch_buttons = (self.batch_start_button,)
        for button in batch_buttons:
            button.configure(state=tk.DISABLED if (running and mode == "batch") else tk.NORMAL)
        if not running:
            self.batch_stop_button.configure(state=tk.DISABLED)
        if mode == "single":
            self.stop_button.configure(state=tk.NORMAL if (running and cancellable) else tk.DISABLED)
        return self.operation_id

    def _append_log(self, text: str) -> None:
        self.log.configure(state=tk.NORMAL)
        self.log.insert(tk.END, text)
        line_count = int(self.log.index("end-1c").split(".")[0])
        if line_count > 5000:
            self.log.delete("1.0", f"{line_count - 4999}.0")
        chars = int(self.log.count("1.0", "end-1c", "chars")[0])
        if chars > 500_000:
            self.log.delete("1.0", f"1.0 + {chars - 500_000} chars")
        self.log.see(tk.END)
        self.log.configure(state=tk.DISABLED)

    def _clear_log(self) -> None:
        self.log.configure(state=tk.NORMAL)
        self.log.delete("1.0", tk.END)
        self.log.configure(state=tk.DISABLED)


def main() -> None:
    root = tk.Tk()
    with contextlib.suppress(tk.TclError):
        root.iconname("美团买药商品处理控制台")
    AutoListerApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
