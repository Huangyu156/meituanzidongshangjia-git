"""Windows 图形界面：美团买药 · 商品处理控制台 v1.5.0。

设计基调「美团·药房驾驶舱」：
- 深青墨底色 + 美团品牌黄（唯一高亮，用于主按钮与状态点）；
- 一屏总览：浏览器连接 / 审核驳回 + 已下架处理进度 / 大模型状态 + 日志；
- 只复用用户已经完成登录和人工验证的当前页面，不自动登录、不切号、不关闭浏览器、不定时执行。
"""

from __future__ import annotations

import asyncio
import contextlib
import queue
import threading
import tkinter as tk
from tkinter import messagebox, ttk
from urllib.parse import urlsplit

from main import amain
from meituan_lister.browser.launcher import (
    classify_cdp_response,
    ensure_chrome,
    probe_cdp,
)
from meituan_lister.domain.models import RunEvent, RunStatus, RunSummary
from meituan_lister.llm.client import LLMClient
from meituan_lister.llm.config import LLMConfig, load_llm_config, save_llm_config
from meituan_lister.security.llm_credentials import (
    clear_llm_api_key,
    save_llm_api_key,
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


class AutoListerApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.messages: queue.Queue[tuple[str, int, object]] = queue.Queue()
        self.operation_id = 0
        self.active_mode = "idle"  # idle / single
        self.stop_event: threading.Event | None = None
        self._final_status: RunStatus | None = None

        root.title("美团买药 · 商品处理控制台 v1.5.0")
        root.geometry("1240x840")
        root.minsize(960, 650)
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
        self.audit_total_var = tk.StringVar(value="0")
        self.audit_done_var = tk.StringVar(value="0")
        self.audit_manual_var = tk.StringVar(value="0")
        self.uplist_success_var = tk.StringVar(value="0")
        self.uplist_failed_var = tk.StringVar(value="0")
        self.llm_rewritten_var = tk.StringVar(value="0")
        self.llm_failed_var = tk.StringVar(value="0")
        self.llm_status_var = tk.StringVar(value="未配置")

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
        style.configure("FooterSection.TLabel", background=CARD, foreground=TEXT, font=("Microsoft YaHei UI", 11, "bold"))
        style.configure("FooterMuted.TLabel", background=CARD, foreground=MUTED, font=SMALL_FONT)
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
        ttk.Label(title_box, text="  审核驳回修复 + 已下架上架优先 · 复用已登录当前页面", style="Sub.TLabel").pack(side=tk.LEFT, pady=(6, 0))
        self.status_var = tk.StringVar(value="就绪")
        self.status_badge = tk.Label(header, textvariable=self.status_var, background=PANEL,
                                     foreground=MUTED, font=("Microsoft YaHei UI", 10, "bold"))
        self.status_badge.pack(side=tk.RIGHT)

        self._build_llm_strip(self.root)
        notebook_frame = ttk.Frame(self.root, style="Bg.TFrame")
        notebook_frame.pack(fill=tk.BOTH, expand=True, padx=14, pady=(8, 0))
        self.notebook = ttk.Notebook(notebook_frame)
        self.notebook.pack(fill=tk.BOTH, expand=True)
        self._build_overview_tab()
        self._build_single_tab()
        self._refresh_llm_status()

        self.root.update_idletasks()

    # ================================================================ 总览驾驶舱
    def _build_overview_tab(self) -> None:
        tab = ttk.Frame(self.notebook, style="Bg.TFrame", padding=(12, 10))
        self.notebook.add(tab, text="总览")

        top = ttk.Frame(tab, style="Bg.TFrame")
        top.pack(fill=tk.BOTH, expand=True)
        top.columnconfigure(1, weight=1)

        self._build_browser_card(top)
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
        ttk.Label(card, text="请先在浏览器中完成登录和人工滑块；程序会自行进入审核驳回和已下架列表。",
                  style="Muted.TLabel", wraplength=240, justify=tk.LEFT).pack(anchor=tk.W, pady=(6, 0))

    def _build_task_card(self, parent: ttk.Frame) -> None:
        card = ttk.Frame(parent, style="Card.TFrame", padding=12)
        card.grid(row=0, column=1, sticky="nsew", padx=(4, 0))
        ttk.Label(card, text="② 当前页面任务", style="Section.TLabel").pack(anchor=tk.W)
        self.current_page_state_var = tk.StringVar(value="等待连接已登录浏览器")
        ttk.Label(card, textvariable=self.current_page_state_var, style="Card.TLabel",
                  font=("Microsoft YaHei UI", 13, "bold"), foreground=MEITUAN,
                  wraplength=420).pack(anchor=tk.W, pady=(8, 2))
        self.current_page_stage_var = tk.StringVar(value="不会自动登录、验证、切号、定时或关闭浏览器")
        ttk.Label(card, textvariable=self.current_page_stage_var, style="Muted.TLabel",
                  wraplength=420).pack(anchor=tk.W)
        self.current_page_progress = ttk.Progressbar(card, mode="determinate", maximum=100,
                                                      style="Accent.Horizontal.TProgressbar")
        self.current_page_progress.pack(fill=tk.X, pady=(10, 8))

        stats = ttk.Frame(card, style="Card.TFrame")
        stats.pack(fill=tk.X, pady=(0, 8))
        stat_items = (
            ("审核扫描", self.audit_total_var),
            ("审核成功", self.audit_done_var),
            ("待人工", self.audit_manual_var),
            ("上架成功", self.uplist_success_var),
            ("上架失败", self.uplist_failed_var),
            ("LLM改写", self.llm_rewritten_var),
            ("LLM失败", self.llm_failed_var),
            ("失败", self.failed_var),
        )
        for col, (name, var) in enumerate(stat_items):
            cell = ttk.Frame(stats, style="Card.TFrame")
            cell.grid(row=col // 4, column=col % 4, sticky="nsew", padx=2, pady=2)
            stats.columnconfigure(col % 4, weight=1)
            ttk.Label(cell, text=name, style="StatName.TLabel").pack()
            ttk.Label(cell, textvariable=var, style="Stat.TLabel").pack()

        ttk.Label(card, text="执行顺序：审核驳回 → 已下架；全程不自动登录、不定时执行。",
                  style="Muted.TLabel", wraplength=420, justify=tk.LEFT).pack(anchor=tk.W, pady=(4, 0))

    def _build_llm_strip(self, parent: ttk.Frame) -> None:
        strip = ttk.Frame(parent, style="Card.TFrame", padding=(12, 8))
        strip.pack(side=tk.BOTTOM, fill=tk.X, padx=14, pady=(0, 10))
        ttk.Label(strip, text="🤖 大模型标题改写", style="FooterSection.TLabel").pack(side=tk.LEFT)
        self.llm_status_label = ttk.Label(
            strip, textvariable=self.llm_status_var, style="FooterMuted.TLabel"
        )
        self.llm_status_label.pack(side=tk.LEFT, padx=12)
        ttk.Button(
            strip, text="大模型设置", style="Primary.TButton", command=self._open_llm_settings
        ).pack(side=tk.RIGHT, padx=2)
        self.llm_test_button = ttk.Button(
            strip, text="测试连接", style="Ghost.TButton", command=self._test_llm_connection
        )
        self.llm_test_button.pack(side=tk.RIGHT, padx=2)

    def _refresh_llm_status(self) -> None:
        config = load_llm_config()
        if config.configured:
            self.llm_status_var.set(f"已配置 · {config.model}")
            color = MINT
        elif config.enabled:
            self.llm_status_var.set("已启用但缺少 API Key")
            color = DANGER
        else:
            self.llm_status_var.set("未配置 · 堆砌/蹭词将转人工")
            color = MUTED
        label = getattr(self, "llm_status_label", None)
        if label is not None:
            label.configure(foreground=color)

    def _open_llm_settings(self) -> None:
        config = load_llm_config()
        dialog = tk.Toplevel(self.root)
        dialog.title("大模型设置")
        dialog.configure(background=INK)
        dialog.geometry("580x580")
        dialog.transient(self.root)
        dialog.grab_set()

        body = ttk.Frame(dialog, style="Bg.TFrame", padding=18)
        body.pack(fill=tk.BOTH, expand=True)
        ttk.Label(body, text="OpenAI 兼容接口", style="Title.TLabel").pack(anchor=tk.W)
        ttk.Label(
            body,
            text="只发送商品标题和最小类目信息；不发送 UPC、条码、价格、库存或图片。",
            style="Muted.TLabel",
            wraplength=500,
            justify=tk.LEFT,
        ).pack(anchor=tk.W, pady=(4, 12))

        form = ttk.Frame(body, style="Bg.TFrame")
        form.pack(fill=tk.X)
        form.columnconfigure(1, weight=1)

        enabled_var = tk.BooleanVar(value=config.enabled)
        base_var = tk.StringVar(value=config.base_url)
        model_var = tk.StringVar(value=config.model)
        key_var = tk.StringVar(value="")
        timeout_var = tk.StringVar(value=str(config.timeout_seconds))
        retries_var = tk.StringVar(value=str(config.max_retries))
        auth_var = tk.StringVar(value=config.auth_mode)
        max_chars_var = tk.StringVar(value=str(config.max_title_chars))
        reasoning_var = tk.StringVar(value=config.reasoning_effort)

        rows = (
            ("启用", ttk.Checkbutton(form, variable=enabled_var)),
            ("Base URL", ttk.Entry(form, textvariable=base_var)),
            ("模型", ttk.Entry(form, textvariable=model_var)),
            ("API Key", ttk.Entry(form, textvariable=key_var, show="*")),
            (
                "鉴权方式",
                ttk.Combobox(
                    form,
                    textvariable=auth_var,
                    values=("bearer", "api-key"),
                    state="readonly",
                ),
            ),
            ("超时(秒)", ttk.Entry(form, textvariable=timeout_var)),
            ("重试次数", ttk.Entry(form, textvariable=retries_var)),
            ("标题上限", ttk.Entry(form, textvariable=max_chars_var)),
            (
                "推理强度",
                ttk.Combobox(
                    form,
                    textvariable=reasoning_var,
                    values=("", "none", "low", "medium", "high"),
                    state="readonly",
                ),
            ),
        )
        for index, (label, widget) in enumerate(rows):
            ttk.Label(form, text=label, style="Muted.TLabel").grid(
                row=index, column=0, sticky="w", padx=(0, 12), pady=6
            )
            widget.grid(row=index, column=1, sticky="we", pady=6)

        ttk.Label(
            form,
            text=(
                f"API Key：{'已保存' if config.api_key else '未保存'}；"
                "留空表示保持原值，只保存在 Windows DPAPI 密文中。"
            ),
            style="Muted.TLabel",
        ).grid(row=len(rows), column=0, columnspan=2, sticky="w", pady=(4, 0))

        def save() -> None:
            try:
                api_key = key_var.get().strip()
                if api_key:
                    save_llm_api_key(api_key)
                updated = LLMConfig(
                    enabled=enabled_var.get(),
                    base_url=base_var.get().strip() or "https://api.openai.com/v1",
                    model=model_var.get().strip() or "gpt-4.1-mini",
                    auth_mode=auth_var.get().strip() or "bearer",
                    timeout_seconds=max(5.0, min(120.0, float(timeout_var.get() or 30))),
                    max_retries=max(0, min(5, int(retries_var.get() or 2))),
                    temperature=config.temperature,
                    max_title_chars=max(10, min(45, int(max_chars_var.get() or 45))),
                    reasoning_effort=reasoning_var.get().strip().lower(),
                    api_key=api_key or config.api_key,
                )
                save_llm_config(updated)
                self._refresh_llm_status()
                self._append_log("大模型设置已保存。\n")
                dialog.destroy()
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("保存失败", str(exc), parent=dialog)

        def clear_key() -> None:
            try:
                clear_llm_api_key()
                key_var.set("")
                self._refresh_llm_status()
                self._append_log("大模型 API Key 已清除。\n")
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("清除失败", str(exc), parent=dialog)

        buttons = ttk.Frame(body, style="Bg.TFrame")
        buttons.pack(fill=tk.X, pady=(16, 0))
        ttk.Button(buttons, text="清除 Key", style="Danger.TButton", command=clear_key).pack(
            side=tk.LEFT
        )
        ttk.Button(buttons, text="保存", style="Primary.TButton", command=save).pack(
            side=tk.RIGHT, padx=4
        )
        ttk.Button(buttons, text="取消", style="Ghost.TButton", command=dialog.destroy).pack(
            side=tk.RIGHT, padx=4
        )

    def _test_llm_connection(self) -> None:
        config = load_llm_config()
        if not config.configured:
            messagebox.showwarning("未配置", "请先配置 Base URL、模型和 API Key。")
            return
        self._append_log("正在测试大模型连接……\n")
        operation_id = self.operation_id
        button = getattr(self, "llm_test_button", None)
        if button is not None:
            button.configure(state=tk.DISABLED)

        def worker() -> None:
            try:
                client = LLMClient(config)
                response = asyncio.run(
                    client.chat_json(
                        [{"role": "user", "content": "只回复 OK"}],
                        max_tokens=300,
                        response_format=False,
                    )
                )
                self.messages.put((
                    "llm_test_result",
                    operation_id,
                    (True, response.model or config.model),
                ))
            except Exception as exc:  # noqa: BLE001
                self.messages.put((
                    "llm_test_result",
                    operation_id,
                    (False, str(exc)),
                ))

        threading.Thread(target=worker, daemon=True).start()

    # ================================================================ 当前页面执行
    def _build_single_tab(self) -> None:
        tab = ttk.Frame(self.notebook, style="Bg.TFrame", padding=12)
        self.notebook.add(tab, text="任务执行")

        left = ttk.Frame(tab, style="Bg.TFrame")
        left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 8))
        right = ttk.Frame(tab, style="Bg.TFrame")
        right.pack(side=tk.RIGHT, fill=tk.BOTH, expand=True)

        # 仅连接当前已登录浏览器；登录、滑块和账号切换均由用户在浏览器中完成。
        conn_box = ttk.LabelFrame(left, text="已登录浏览器连接", style="Panel.TFrame", padding=8)
        conn_box.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(conn_box, text="CDP 地址").grid(row=0, column=0, sticky="w", padx=4, pady=4)
        self.cdp_var = tk.StringVar(value="http://127.0.0.1:9222")
        ttk.Entry(conn_box, textvariable=self.cdp_var, width=34).grid(row=0, column=1, sticky="we", padx=4, pady=4)
        conn_box.columnconfigure(1, weight=1)
        btn_row = ttk.Frame(conn_box, style="Panel.TFrame")
        btn_row.grid(row=1, column=0, columnspan=2, sticky="w", padx=4, pady=(0, 4))
        self.single_browser_start = ttk.Button(btn_row, text="启动浏览器", command=self._start_browser)
        self.single_browser_start.pack(side=tk.LEFT, padx=2)
        self.single_check_button = ttk.Button(
            btn_row, text="检测连接", command=self._check_connection
        )
        self.single_check_button.pack(side=tk.LEFT, padx=2)
        ttk.Label(conn_box, text="请先在 Chrome 中完成登录和人工滑块。程序会先处理“商品审核 → 审核驳回”，再处理“商品列表 → 已下架”。",
                  style="Muted.TLabel", justify=tk.LEFT).grid(row=2, column=0, columnspan=2, sticky="w", padx=4, pady=(4, 0))

        ctrl_box = ttk.LabelFrame(left, text="任务控制", style="Panel.TFrame", padding=8)
        ctrl_box.pack(fill=tk.X, pady=(0, 8))
        self.scan_button = ttk.Button(ctrl_box, text="只读扫描", command=lambda: self._start(True))
        self.scan_button.pack(side=tk.LEFT, padx=4, pady=4)
        self.run_button = ttk.Button(ctrl_box, text="开始持续处理", style="Primary.TButton", command=lambda: self._start(False))
        self.run_button.pack(side=tk.LEFT, padx=4, pady=4)
        self.stop_button = ttk.Button(ctrl_box, text="安全停止", width=10, style="Danger.TButton", command=self._request_stop,
                                      state=tk.DISABLED)
        self.stop_button.pack(side=tk.LEFT, padx=4, pady=4)

        info_box = ttk.LabelFrame(left, text="处理范围与规则", style="Panel.TFrame", padding=10)
        info_box.pack(fill=tk.BOTH, expand=True)
        self.category_vars: dict[str, tk.BooleanVar] = {}
        ttk.Label(
            info_box,
            text=(
                "阶段 A：商品审核 → 审核驳回\n"
                "  · 扫描全部报错；命中堆砌/蹭词时调用大模型改写标题\n"
                "阶段 B：商品列表 → 已下架\n"
                "  · 先点行级上架；1/1/0 成功，0/1/1 进入编辑\n"
                "  · 单规格 → 医疗器械(药) > 康复理疗 > 压力带\n"
                "  · 多规格（≥2 条售卖规格）→ 日用百货(药) > 日用品 > 生活日用\n"
                "  · 必填文本填“详见包装”，产地选“国产”，医疗器械分类选“无”"
            ),
            style="Panel.TLabel",
            justify=tk.LEFT,
            wraplength=520,
        ).pack(anchor=tk.W, pady=4)

        self._build_current_panel(right)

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

        stats_title = ttk.Label(current, text="运行统计", style="Section.TLabel")
        stats_title.pack(anchor=tk.W, pady=(16, 6))
        stats = ttk.Frame(current, style="Panel.TFrame")
        stats.pack(fill=tk.X)
        for index, (name, variable) in enumerate(
            (
                ("审核扫描", self.audit_total_var),
                ("审核成功", self.audit_done_var),
                ("待人工", self.audit_manual_var),
                ("上架成功", self.uplist_success_var),
                ("上架失败", self.uplist_failed_var),
                ("LLM改写", self.llm_rewritten_var),
            )
        ):
            cell = ttk.Frame(stats, style="Card.TFrame", padding=8)
            cell.grid(
                row=index // 2,
                column=index % 2,
                sticky="nsew",
                padx=2,
                pady=2,
            )
            stats.columnconfigure(index % 2, weight=1)
            ttk.Label(cell, text=name, style="StatName.TLabel").pack()
            ttk.Label(cell, textvariable=variable, style="Stat.TLabel").pack()

    # ================================================================ 浏览器
    def _request_stop(self) -> None:
        mode = getattr(self, "active_mode", "single" if getattr(self, "running", False) else "idle")
        if mode != "single" or self.stop_event is None:
            return
        self.stop_event.set()
        self.stop_button.configure(state=tk.DISABLED)
        self._set_status("停止请求已发送，将在当前动作完成后停止", MUTED)
        self._append_log("已请求安全停止。\n")

    def _check_connection(self) -> None:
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
            # 启动器只负责 Chrome/CDP 生命周期；登录、验证和页面选择由用户完成，
            # 避免启动阶段误触发登录/滑块检测。
            self.messages.put(("connection", operation_id, ("已连接，等待登录", MEITUAN)))
            self.messages.put(("browser_done", operation_id,
                               "Chrome 已连接。请在浏览器中手动完成登录和验证，然后点击“只读扫描”或“开始处理”。"))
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
    def _start(self, dry_run: bool, *, confirm: bool = True, source: str = "手动") -> None:
        if getattr(self, "running", False):
            return
        cdp = self._get_endpoint()
        if cdp is None:
            return
        if not dry_run and confirm and not messagebox.askyesno("确认持续处理",
            "程序将先处理「商品审核 → 审核驳回」，再进入「商品列表 → 已下架」。\n"
            "审核阶段未完成的商品会逐条写入日志，不会阻断已下架阶段。\n"
            "本次最多处理 1000 件，达到上限后安全停止。\n\n"
            "请确认浏览器已登录并完成人工滑块。",
            icon=messagebox.WARNING):
            return
        self._reset_run_stats()
        self._final_status = None
        self._current_phase = "审核驳回"
        self.stop_event = threading.Event()
        mode = "只读扫描" if dry_run else "持续处理"
        operation_id = self._set_running(True, "single", f"{mode}中", cancellable=True)
        self._append_log(f"\n{'=' * 72}\n[{source}] 开始{mode}（审核驳回 → 已下架）\n")
        argv = ["--cdp", cdp, "--phase", "all"]
        argv.append("--dry-run" if dry_run else "--execute")
        if not dry_run:
            argv.extend(["--max", "1000"])
        threading.Thread(target=self._run_worker, args=(argv, self.stop_event, operation_id), daemon=True).start()

    def _reset_run_stats(self) -> None:
        """清空上一轮统计，避免新一轮开始前显示旧数据。"""
        for name, value in (
            ("page_var", "-"),
            ("total_pages_var", "-"),
            ("page_candidates_var", "0"),
            ("candidates_var", "0"),
            ("exclusions_var", "-"),
            ("processed_var", "0"),
            ("done_var", "0"),
            ("skipped_var", "0"),
            ("failed_var", "0"),
            ("audit_total_var", "0"),
            ("audit_done_var", "0"),
            ("audit_manual_var", "0"),
            ("uplist_success_var", "0"),
            ("uplist_failed_var", "0"),
            ("llm_rewritten_var", "0"),
            ("llm_failed_var", "0"),
            ("current_title_var", "等待任务"),
            ("row_key_var", "-"),
            ("stage_var", "就绪"),
        ):
            variable = getattr(self, name, None)
            if variable is not None and hasattr(variable, "set"):
                variable.set(value)
        progress = getattr(self, "current_page_progress", None)
        if progress is not None:
            progress.configure(value=0)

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
            if kind == "llm_test_result":
                flush_logs()
                ok, detail = value
                button = getattr(self, "llm_test_button", None)
                if button is not None:
                    button.configure(state=tk.NORMAL)
                if ok:
                    self.llm_status_var.set(f"连接成功 · {detail}")
                    self.llm_status_label.configure(foreground=MINT)
                    self._append_log(f"大模型连接成功：{detail}\n")
                else:
                    self.llm_status_var.set("连接失败 · 请检查配置")
                    self.llm_status_label.configure(foreground=DANGER)
                    self._append_log(f"大模型连接失败：{detail}\n")
                continue
            if operation_id != self.operation_id:
                continue
            try:
                if kind == "log":
                    logs.append(str(value))
                elif kind == "mode":
                    flush_logs()
                    new_mode, note = value
                    self.active_mode = "single" if new_mode == "single" else "idle"
                    if note:
                        self._set_status(note, MEITUAN if new_mode == "single" else MINT)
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
        if event.page:
            self.page_var.set(str(event.page))
        if event.kind.startswith("audit_"):
            self.current_page_state_var.set("审核驳回处理中")
        elif event.kind in {
            "list_ready",
            "page_scan",
            "page_scanned",
            "inventory_done",
            "process_phase_start",
            "item_started",
            "item_finished",
            "completed",
        } and getattr(self, "_current_phase", "") == "审核驳回":
            self._current_phase = "已下架"
            self.current_page_state_var.set("已下架处理中")
        if hasattr(self, "current_page_stage_var") and event.stage:
            self.current_page_stage_var.set(event.stage)
        if event.total_pages is not None:
            self.total_pages_var.set(str(event.total_pages))
        if event.title:
            self.current_title_var.set(event.title)
        if event.row_key:
            self.row_key_var.set(event.row_key)
        stage_names = {
            "dry_run": "只读扫描", "process_one": "处理中", "done": "完成", "submitted": "已提交",
            "skip": "跳过", "blocked": "阻断", "fail": "失败", "need_human": "需要人工",
            "recovering_page": "恢复页面", "llm_rewrite": "大模型改写",
            "uplist_success": "上架成功", "uplist_failed": "上架失败转编辑",
            "spec_single": "单规格", "spec_multi": "多规格",
            "audit_no_stacking": "未命中堆砌/蹭词",
            "audit_blocking_after_rewrite": "改写后仍有阻断报错",
            "llm_unconfigured": "未配置大模型",
            "llm_failed": "大模型失败",
            "pre_save_blocking": "保存前阻断",
            "spec_unknown": "规格未知",
            "category_change_failed": "类目修改失败",
            "verified_absent": "验证已离开列表",
            "verified_submitted": "已验证提交",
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
            self._set_status("列表已恢复，继续运行" if getattr(self, "active_mode", "idle") == "single" else "列表已就绪", MINT)
        elif event.status == RunStatus.WAITING_HUMAN:
            self._final_status = event.status
            self._set_status(
                f"等待人工介入：{event.message}" if event.message else "等待人工介入",
                MEITUAN,
            )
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
        if hasattr(self, "current_page_progress"):
            total = summary.audit_total + summary.actionable_total
            value = min(100, int(summary.processed / total * 100)) if total else 0
            self.current_page_progress.configure(value=value)
        for name, value in (
            ("audit_total_var", summary.audit_total),
            ("audit_done_var", summary.audit_done),
            ("audit_manual_var", summary.need_human + summary.blocked),
            ("uplist_success_var", summary.uplist_success),
            ("uplist_failed_var", summary.uplist_failed),
            ("llm_rewritten_var", summary.llm_rewritten),
            ("llm_failed_var", summary.llm_failed),
        ):
            variable = getattr(self, name, None)
            if variable is not None:
                variable.set(str(value))

    def _handle_worker_done(self, code: int, error: str = "") -> None:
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
        elif code == 2:
            detail = error or "流程返回需要人工处理。"
            status = "需要人工处理"
            messagebox.showwarning("需要人工处理", detail)
        else:
            detail = error or f"后台流程退出，代码 {code}。"
            status = f"运行失败：{detail}"
            messagebox.showwarning("运行未完成", detail)
        self._set_running(False, "idle", status, cancellable=False)
        if hasattr(self, "current_page_state_var"):
            self.current_page_state_var.set("本次任务已结束")
            self.current_page_stage_var.set(status)
            self.current_page_progress.configure(value=100 if code == 0 else 0)
        self.stop_event = None

    # ================================================================ 工具
    def _set_status(self, text: str, color: str) -> None:
        self.status_var.set(text)
        badge = getattr(self, "status_badge", None)
        if badge is not None:
            badge.configure(foreground=color)

    def _set_running(
        self,
        running: bool,
        mode: str,
        status: str | None = None,
        *,
        cancellable: bool = False,
    ) -> int:
        """更新运行状态；兼容旧测试/调用方的 ``(running, status)`` 形式。"""
        if status is None:
            status = mode
            mode = "single" if running else "idle"
        if running:
            self.operation_id = getattr(self, "operation_id", 0) + 1
            self.active_mode = mode
        else:
            self.active_mode = "idle"
        self.running = running
        self._set_status(status, MEITUAN if running else MINT)
        if hasattr(self, "current_page_state_var"):
            self.current_page_state_var.set("任务执行中" if running else "等待下一次任务")
            self.current_page_stage_var.set(status)
            if running:
                self.current_page_progress.configure(value=0)

        single_buttons = tuple(
            button
            for button in (
                getattr(self, "scan_button", None),
                getattr(self, "run_button", None),
                getattr(self, "browser_start_button", None),
                getattr(self, "browser_check_button", None),
                getattr(self, "single_browser_start", None),
                getattr(self, "single_check_button", None),
            )
            if button is not None
        )
        for button in single_buttons:
            button.configure(state=tk.DISABLED if (running and mode == "single") else tk.NORMAL)
        stop_button = getattr(self, "stop_button", None)
        if stop_button is not None:
            stop_button.configure(
                state=tk.NORMAL if (running and mode == "single" and cancellable) else tk.DISABLED
            )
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
