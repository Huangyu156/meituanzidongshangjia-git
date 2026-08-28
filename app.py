"""Windows 图形界面：深色总览监控台（P1–P4 重构版）。

单账号手动面板（CDP 附着 → 扫描 → 运行 → 停止 → 日志）保持原有行为与
tests/test_app.py 契约；新增四个扩展面板：

1. 账号管理：多账号 CRUD，登录方式（autofill/browser_saved/manual/profile），
   绑定独立 CDP 端口与 profile 目录，凭据经 security/credentials.py（DPAPI）密存。
2. 批量控制台：调用引擎契约 meituan_lister.batch.run_batch（on_event/stop_event），
   不在此实现任何引擎逻辑；显示实时进度、汇总表与待人工列表。
3. 定时配置：生成 schtasks 命令（以与 Chrome 相同的用户账户运行，不选 SYSTEM）。
4. 连接状态区：Chrome 调试端口探测、Playwright 可用性探测、一键配置入口。

引擎模块（meituan_lister/batch.py）未就绪时 UI 仍可启动，批量相关按钮
显示“引擎未就绪”并禁用，不阻塞单账号手动流程。
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import queue
import shlex
import subprocess
import sys
import threading
import tkinter as tk
from dataclasses import asdict
from pathlib import Path
from tkinter import messagebox, ttk
from urllib.parse import urlsplit

from main import amain
from meituan_lister.browser.launcher import ensure_chrome, probe_cdp
from meituan_lister.domain.models import RunEvent, RunStatus, RunSummary
from meituan_lister.domain.rules import SELECTABLE_CATEGORY_PATHS
from meituan_lister.security.credentials import (
    CredentialError,
    clear_credentials,
    load_credentials,
    save_credentials,
)

# ---------------------------------------------------------------------------
# 深色主题常量
# ---------------------------------------------------------------------------
_BG = "#0f172a"          # slate-900 窗口底色
_PANEL = "#1e293b"       # slate-800 面板
_CARD = "#334155"        # slate-700 卡片
_EDGE = "#475569"        # slate-600 分隔
_FG = "#e2e8f0"          # slate-200 正文
_MUTED = "#94a3b8"       # slate-400 次要文字
_OK = "#22c55e"
_ERROR = "#b91c1c"
_WARN = "#f59e0b"
_ACCENT = "#38bdf8"

# PyInstaller onefile 下 __file__ 指向临时解压目录（_MEIPASS），数据文件必须
# 落在 exe 所在目录（sys.executable 的 parent）；源码运行保持原有行为。
_APP_DIR = (Path(sys.executable) if getattr(sys, "frozen", False) else Path(__file__)).resolve().parent
ACCOUNTS_FILE = _APP_DIR / "accounts.json"
_CREDS_DIR = Path.home() / "AppData" / "Local" / "MeituanAutoLister"

_DEFAULT_ACCOUNTS = {
    "accounts": [],
    "settings": {
        "list_tab": "已下架",
        "switch_interval_seconds": 60,
        "timeout_minutes": 180,
    },
}


def _shlex_join(parts: list[str]) -> str:
    """跨平台安全拼接命令行片段。"""
    return subprocess.list2cmdline(parts) if __import__("os").name == "nt" else " ".join(shlex.quote(p) for p in parts)


def _credential_file(account_id: str) -> Path:
    """每个账号独立的 DPAPI 凭据文件。"""
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in account_id)
    return _CREDS_DIR / f"credentials-{safe}.json"


def _playwright_available() -> bool:
    try:
        import playwright  # noqa: F401

        return True
    except Exception:  # noqa: BLE001
        return False


def _load_accounts() -> dict:
    if ACCOUNTS_FILE.is_file():
        try:
            data = json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("accounts"), list):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return json.loads(json.dumps(_DEFAULT_ACCOUNTS))


def _save_accounts(data: dict) -> None:
    ACCOUNTS_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def flush_logs() -> None:
    """兼容原 app 的模块级日志刷新入口（供测试 patch 使用）。"""
    # 原实现依赖 Tk Text 的 asyncflush；单机桌面环境无需强制刷新。
    return None


class AutoListerApp:
    """深色监控台。行为契约见 tests/test_app.py（无 Tk 依赖测试）。"""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.running = False
        self.operation_id = 0
        self.stop_event: threading.Event | None = None
        self.messages: queue.Queue[tuple] = queue.Queue()
        self._final_status = "就绪"
        self._playwright_ok = _playwright_available()

        self._configure_style()
        self._build_ui()
        self._refresh_credentials_status()
        self.refresh_account_panel()

        self.root.title("美团买药 · 商品处理监控台")
        self.root.geometry("480x260")  # 初始尺寸；布局按 weight 自适应
        self.root.minsize(960, 650)
        self.root.after(50, self._drain_messages)

    # ------------------------------------------------------------------ 样式
    def _configure_style(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(".", background=_BG, foreground=_FG, font=("Microsoft YaHei UI", 10))
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 15, "bold"), foreground=_FG, background=_BG)
        style.configure("Panel.TLabel", font=("Microsoft YaHei UI", 11, "bold"), foreground=_FG, background=_BG)
        style.configure("Sub.TLabel", font=("Microsoft YaHei UI", 8), foreground=_MUTED, background=_BG)
        style.configure("Card.TFrame", background=_BG)
        style.configure("Panel.TFrame", background=_PANEL)
        style.configure("TFrame", background=_BG)
        style.configure("TLabel", background=_BG, foreground=_FG)
        style.configure("TCheckbutton", background=_BG, foreground=_FG)
        style.configure(
            "Accent.TButton",
            background=_ACCENT,
            foreground="#0f172a",
            font=("Microsoft YaHei UI", 10, "bold"),
        )
        style.map(
            "Accent.TButton",
            background=[("active", "#7dd3fc"), ("disabled", "#475569")],
            foreground=[("disabled", "#94a3b8")],
        )
        style.configure(
            "TButton",
            background=_CARD,
            foreground=_FG,
            padding=(10, 4),
        )
        style.map("TButton", background=[("active", _EDGE), ("disabled", "#334155")])
        style.configure("TEntry", fieldbackground="#0f172a", foreground=_FG, insertcolor=_FG)
        style.configure("TCombobox", fieldbackground="#0f172a", foreground=_FG)
        style.configure(
            "TNotebook",
            background=_BG,
            borderwidth=0,
            tabmargins=(4, 2, 4, 0),
        )
        style.configure(
            "TNotebook.Tab",
            background=_PANEL,
            foreground=_MUTED,
            padding=(14, 6),
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", _CARD)],
            foreground=[("selected", _FG)],
        )
        style.configure("Treeview", background=_PANEL, fieldbackground=_PANEL, foreground=_FG, rowheight=24)
        style.configure("Treeview.Heading", background=_CARD, foreground=_FG)
        style.map("Treeview", background=[("selected", _EDGE)], foreground=[("selected", _FG)])
        style.configure("Horizontal.TProgressbar", background=_ACCENT, troughcolor=_PANEL)
        style.configure("Vertical.TScrollbar", background=_CARD, troughcolor=_PANEL)

    # ------------------------------------------------------------ 布局构建
    def _build_stat_card(self, parent: ttk.Frame, text: str, variable: tk.StringVar, index: int) -> None:
        card = ttk.Frame(parent, style="Panel.TFrame", padding=(10, 6))
        card.grid(row=index // 8, column=index % 8, sticky="nsew", padx=4, pady=4, ipadx=6)
        ttk.Label(card, text=text, style="Sub.TLabel").pack(anchor="w")
        ttk.Label(
            card, textvariable=variable, font=("Microsoft YaHei UI", 13, "bold"), foreground=_ACCENT
        ).pack(anchor="w")

    def _build_ui(self) -> None:
        # ---- 顶部：标题 + 连接状态区
        top = ttk.Frame(self.root)
        top.pack(fill=tk.X, padx=12, pady=(12, 4))
        ttk.Label(top, text="美团买药 · 商品处理监控台", style="Title.TLabel").pack(side=tk.LEFT)
        conn = ttk.Frame(top)
        conn.pack(side=tk.RIGHT)
        self.cdp_var = tk.StringVar(value="http://127.0.0.1:9222")
        self.conn_status_var = tk.StringVar(value="未连接")
        self.playwright_var = tk.StringVar(
            value="Playwright 可用 · CDP 自动连接" if self._playwright_ok else "Playwright 未安装 · 回退原生 CDP"
        )
        ttk.Label(conn, text="CDP 端口:", style="Sub.TLabel").pack(side=tk.LEFT)
        ttk.Entry(conn, textvariable=self.cdp_var, width=26).pack(side=tk.LEFT, padx=4)
        self.browser_check_button = ttk.Button(conn, text="检测连接", command=self._check_connection)
        self.browser_check_button.pack(side=tk.LEFT, padx=2)
        self.browser_start_button = ttk.Button(conn, text="配置 Chrome 端口", command=self._start_browser)
        self.browser_start_button.pack(side=tk.LEFT, padx=2)
        conn_label = ttk.Label(conn, textvariable=self.conn_status_var, foreground=_MUTED)
        conn_label.pack(side=tk.LEFT, padx=6)
        ttk.Label(conn, textvariable=self.playwright_var, style="Sub.TLabel").pack(side=tk.LEFT, padx=6)

        # ---- 统计卡（保留原有 8 项 + 待人工）
        stats = ttk.Frame(self.root)
        stats.pack(fill=tk.X, padx=12, pady=(0, 6))
        for i in range(8):
            stats.columnconfigure(i, weight=1)
        self.status_var = tk.StringVar(value="就绪")
        self.page_var = tk.StringVar(value="-")
        self.total_pages_var = tk.StringVar(value="-")
        self.candidates_var = tk.StringVar(value="0")
        self.processed_var = tk.StringVar(value="0")
        self.done_var = tk.StringVar(value="0")
        self.skipped_var = tk.StringVar(value="0")
        self.failed_var = tk.StringVar(value="0")
        self.need_human_var = tk.StringVar(value="0")
        for index, (text, var) in enumerate(
            (
                ("状态", self.status_var),
                ("页码", self.page_var),
                ("总页数", self.total_pages_var),
                ("候选", self.candidates_var),
                ("已处理", self.processed_var),
                ("完成", self.done_var),
                ("跳过", self.skipped_var),
                ("失败", self.failed_var),
            )
        ):
            self._build_stat_card(stats, text, var, index)
        # 待人工并入批量页汇总表，统计卡保持原 8 卡形态。

        # ---- 主区域：Notebook（单账号手动 / 账号管理 / 批量控制台 / 定时配置）
        notebooks = ttk.Frame(self.root)
        notebooks.pack(fill=tk.BOTH, expand=True, padx=12, pady=(0, 6))
        self.notebook = ttk.Notebook(notebooks)
        self.notebook.pack(fill=tk.BOTH, expand=True)

        self._build_single_tab()
        self._build_accounts_tab()
        self._build_batch_tab()
        self._build_schedule_tab()

        # ---- 底部：日志区（单账号与批量共用）
        log_panel = ttk.Frame(self.root, style="Panel.TFrame")
        log_panel.pack(fill=tk.BOTH, expand=True, padx=12, pady=(0, 10))
        log_header = ttk.Frame(log_panel)
        log_header.pack(fill=tk.X, padx=8, pady=(6, 2))
        ttk.Label(log_header, text="运行日志", style="Panel.TLabel").pack(side=tk.LEFT)
        ttk.Button(log_header, text="清空", width=6, command=self._clear_log).pack(side=tk.RIGHT)
        self.log = tk.Text(
            log_panel,
            height=8,
            bg="#0f172a",
            fg=_FG,
            insertbackground=_FG,
            relief=tk.FLAT,
            padx=8,
            pady=6,
            wrap="none",
        )
        self.log.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))
        self.log.configure(state=tk.DISABLED)

    # --------------------------------------------------------- 单账号手动面板
    def _build_single_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(tab, text="单账号手动")

        left = ttk.Frame(tab)
        left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 8))
        right = ttk.Frame(tab)
        right.pack(side=tk.RIGHT, fill=tk.BOTH, expand=True)

        # -- 左侧：连接 + 凭据 + 类目
        conn_box = ttk.LabelFrame(left, text="浏览器连接", style="Panel.TFrame")
        conn_box.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(conn_box, text="CDP 地址:").grid(row=0, column=0, sticky="w", padx=6, pady=4)
        ttk.Entry(conn_box, textvariable=self.cdp_var, width=40).grid(row=0, column=1, sticky="we", padx=6, pady=4)
        conn_box.columnconfigure(1, weight=1)

        credentials = ttk.LabelFrame(left, text="登录凭据（DPAPI 本机加密）", style="Panel.TFrame")
        credentials.pack(fill=tk.X, pady=(0, 8))
        self.account_var = tk.StringVar()
        self.password_var = tk.StringVar()
        self.credentials_status_var = tk.StringVar(value="未保存")
        ttk.Label(credentials, text="账号:").grid(row=0, column=0, sticky="w", padx=6, pady=4)
        ttk.Entry(credentials, textvariable=self.account_var, width=24).grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(credentials, text="密码:").grid(row=0, column=2, sticky="w", padx=6, pady=4)
        ttk.Entry(credentials, textvariable=self.password_var, width=24, show="*").grid(row=0, column=3, sticky="w", padx=6)
        ttk.Button(credentials, text="保存", command=self._save_credentials).grid(row=0, column=4, padx=4)
        ttk.Button(credentials, text="清除", command=self._clear_credentials).grid(row=0, column=5, padx=4)
        ttk.Label(credentials, textvariable=self.credentials_status_var, style="Sub.TLabel").grid(
            row=1, column=0, columnspan=6, sticky="w", padx=6, pady=(0, 4)
        )

        controls = ttk.LabelFrame(left, text="任务控制", style="Panel.TFrame")
        controls.pack(fill=tk.X, pady=(0, 8))
        self.scan_button = ttk.Button(controls, text="扫描（不执行）", command=lambda: self._start(dry_run=True))
        self.scan_button.pack(side=tk.LEFT, padx=6, pady=6)
        self.run_button = ttk.Button(controls, text="运行", style="Accent.TButton", command=self._run_clicked)
        self.run_button.pack(side=tk.LEFT, padx=6, pady=6)
        self.stop_button = ttk.Button(controls, text="停止", command=self._request_stop, state=tk.DISABLED)
        self.stop_button.pack(side=tk.LEFT, padx=6, pady=6)

        tree = ttk.LabelFrame(left, text="处理类目", style="Panel.TFrame")
        tree.pack(fill=tk.BOTH, expand=True)
        self.category_vars: dict[str, tk.BooleanVar] = {}
        category_grid = ttk.Frame(tree)
        category_grid.pack(fill=tk.BOTH, expand=True, padx=6, pady=6)
        for index, path in enumerate(SELECTABLE_CATEGORY_PATHS):
            variable = tk.BooleanVar(value=False)
            self.category_vars[path.display] = variable
            ttk.Checkbutton(
                category_grid, text=path.level3, variable=variable,
            ).grid(row=index // 2, column=index % 2, sticky="w", padx=6, pady=2)

        # -- 右侧：当前商品 + 批量状态
        current = ttk.LabelFrame(right, text="当前商品", style="Panel.TFrame")
        current.pack(fill=tk.X, pady=(0, 8))
        self.current_title_var = tk.StringVar(value="等待任务")
        self.row_key_var = tk.StringVar(value="-")
        self.stage_var = tk.StringVar(value="就绪")
        ttk.Label(current, textvariable=self.current_title_var, wraplength=380).pack(anchor="w", padx=8, pady=2)
        ttk.Label(current, text="row_key: ", style="Sub.TLabel").pack(anchor="w", padx=8)
        ttk.Label(current, textvariable=self.row_key_var, style="Sub.TLabel").pack(anchor="w", padx=8)
        ttk.Label(current, text="阶段: ", style="Sub.TLabel").pack(anchor="w", padx=8)
        ttk.Label(current, textvariable=self.stage_var, style="Sub.TLabel").pack(anchor="w", padx=8)

    # ------------------------------------------------------------- 账号管理
    def _build_accounts_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(tab, text="账号管理")

        toolbar = ttk.Frame(tab)
        toolbar.pack(fill=tk.X, pady=(0, 6))
        ttk.Button(toolbar, text="新增账号", command=self._account_form_new).pack(side=tk.LEFT, padx=4)
        ttk.Button(toolbar, text="编辑选中", command=self._account_form_edit).pack(side=tk.LEFT, padx=4)
        ttk.Button(toolbar, text="删除选中", command=self._account_delete).pack(side=tk.LEFT, padx=4)
        ttk.Label(
            toolbar,
            text="凭据（账号/密码）经 DPAPI 加密存于本机用户目录，不写入 accounts.json。",
            style="Sub.TLabel",
        ).pack(side=tk.RIGHT)

        columns = ("id", "name", "enabled", "login_mode", "cdp_port", "profile_dir", "categories", "slider_retry")
        self.account_tree = ttk.Treeview(tab, columns=columns, show="headings", height=8)
        headings = {
            "id": "ID",
            "name": "名称",
            "enabled": "启用",
            "login_mode": "登录方式",
            "cdp_port": "CDP端口",
            "profile_dir": "Profile目录",
            "categories": "类目数",
            "slider_retry": "滑块重试",
        }
        widths = {"id": 50, "name": 120, "enabled": 50, "login_mode": 110, "cdp_port": 80, "profile_dir": 240, "categories": 80, "slider_retry": 80}
        for key, text in headings.items():
            self.account_tree.heading(key, text=text)
            self.account_tree.column(key, width=widths[key], anchor="w")
        self.account_tree.pack(fill=tk.BOTH, expand=True)
        self.account_tree.bind("<Double-1>", lambda _e: self._account_form_edit())

        # 说明区
        notes = ttk.LabelFrame(tab, text="登录方式说明", style="Panel.TFrame")
        notes.pack(fill=tk.X, pady=(6, 0))
        ttk.Label(
            notes,
            text=(
                "autofill：自动填表（凭据来自本机 DPAPI 密存）\n"
                "browser_saved：使用 Chrome 密码管理器保存的凭据（账号框聚焦后弹出下拉，自动点击选择）\n"
                "manual：手动登录\n"
                "profile：复用账号专用 Chrome 用户数据目录中的登录态（切号=关旧开新，不登出）"
            ),
            style="Sub.TLabel",
            justify=tk.LEFT,
        ).pack(anchor="w", padx=8, pady=4)

    def _account_form_window(self, title: str) -> tuple[dict, bool]:
        """弹出账号表单对话框，返回 (字段字典, 是否确认)。"""
        dialog = tk.Toplevel(self.root)
        dialog.title(title)
        dialog.configure(bg=_BG)
        dialog.transient(self.root)
        dialog.resizable(False, False)
        result: dict = {}
        confirmed = {"ok": False}

        fields = {
            "id": tk.StringVar(),
            "name": tk.StringVar(),
            "enabled": tk.BooleanVar(value=True),
            "login_mode": tk.StringVar(value="autofill"),
            "cdp_port": tk.StringVar(value="9221"),
            "profile_dir": tk.StringVar(),
            "password": tk.StringVar(value=""),
            "slider_retry": tk.StringVar(value="3"),
            "slider_wait_human": tk.StringVar(value="30"),
        }
        row = 0
        for label, var in (
            ("账号 ID（唯一）", fields["id"]),
            ("名称（如 店铺A）", fields["name"]),
            ("启用", fields["enabled"]),
            ("登录方式", fields["login_mode"]),
            ("CDP 端口", fields["cdp_port"]),
            ("Profile 目录（留空=自动）", fields["profile_dir"]),
        ):
            ttk.Label(dialog, text=label).grid(row=row, column=0, sticky="w", padx=8, pady=5)
            if label == "启用":
                ttk.Checkbutton(dialog, variable=var).grid(row=row, column=1, sticky="w", padx=8)
            elif label == "登录方式":
                box = ttk.Combobox(
                    dialog, textvariable=var,
                    values=("autofill", "browser_saved", "manual", "profile"),
                    state="readonly", width=26,
                )
                box.grid(row=row, column=1, sticky="w", padx=8)
            else:
                ttk.Entry(dialog, textvariable=var, width=32).grid(row=row, column=1, sticky="w", padx=8)
            row += 1
        ttk.Label(dialog, text="密码（可选，autofill 使用；DPAPI 密存）").grid(
            row=row, column=0, sticky="w", padx=8, pady=5
        )
        ttk.Entry(dialog, textvariable=fields["password"], show="*", width=32).grid(
            row=row, column=1, sticky="w", padx=8
        )
        row += 1
        ttk.Label(dialog, text="滑块重试（browser_saved 使用）").grid(
            row=row, column=0, sticky="w", padx=8, pady=5
        )
        ttk.Spinbox(dialog, from_=0, to=10, textvariable=fields["slider_retry"], width=8).grid(
            row=row, column=1, sticky="w", padx=8
        )
        row += 1
        ttk.Label(dialog, text="滑块人工等待（秒）").grid(
            row=row, column=0, sticky="w", padx=8, pady=5
        )
        ttk.Spinbox(dialog, from_=0, to=300, textvariable=fields["slider_wait_human"], width=8).grid(
            row=row, column=1, sticky="w", padx=8
        )
        row += 1
        tip = ttk.Label(
            dialog,
            text="browser_saved：需先用该账号打开 Chrome 并保存一次密码，登录时聚焦账号框自动选择。",
            style="Sub.TLabel",
            wraplength=340,
        )
        tip.grid(row=row, column=0, columnspan=2, sticky="w", padx=8, pady=2)
        row += 1

        def on_ok() -> None:
            if not fields["id"].get().strip():
                messagebox.showerror("参数错误", "账号 ID 不能为空。", parent=dialog)
                return
            try:
                port = int(fields["cdp_port"].get())
                if not 1 <= port <= 65535:
                    raise ValueError
            except ValueError:
                messagebox.showerror("参数错误", "CDP 端口必须是 1–65535 的数字。", parent=dialog)
                return
            for key in ("id", "name", "login_mode", "cdp_port", "profile_dir"):
                result[key] = fields[key].get().strip()
            result["slider_retry"] = int(fields["slider_retry"].get() or 3)
            result["slider_wait_human"] = int(fields["slider_wait_human"].get() or 30)
            result["enabled"] = bool(fields["enabled"].get())
            result["password"] = fields["password"].get()
            confirmed["ok"] = True
            dialog.destroy()

        btns = ttk.Frame(dialog)
        btns.grid(row=row, column=0, columnspan=2, sticky="e", padx=8, pady=8)
        ttk.Button(btns, text="取消", command=dialog.destroy).pack(side=tk.LEFT, padx=4)
        ttk.Button(btns, text="确定", style="Accent.TButton", command=on_ok).pack(side=tk.LEFT, padx=4)

        self.root.wait_window(dialog)
        return result, confirmed["ok"]

    def _account_selected_meta(self) -> dict | None:
        selection = self.account_tree.selection()
        if not selection:
            messagebox.showwarning("提示", "请先在左侧列表选中一个账号。")
            return None
        item = self.account_tree.item(selection[0], "values")
        iid = selection[0]
        data = _load_accounts()
        for account in data["accounts"]:
            if str(account.get("id")) == iid:
                return account
        return None

    def _account_form_new(self) -> None:
        fields, ok = self._account_form_window("新增账号")
        if not ok:
            return
        data = _load_accounts()
        for account in data["accounts"]:
            if account.get("id") == fields["id"]:
                messagebox.showerror("参数错误", f"账号 ID {fields['id']} 已存在。")
                return
        data["accounts"].append(
            {
                "id": fields["id"],
                "name": fields["name"] or fields["id"],
                "enabled": fields["enabled"],
                "cdp_port": fields["cdp_port"],
                "login_mode": fields["login_mode"],
                "categories": [],
                "max_items": None,
                "profile_dir": fields["profile_dir"] or "",
                "slider_retry": fields.get("slider_retry", 3),
                "slider_wait_human": fields.get("slider_wait_human", 30),
            }
        )
        _save_accounts(data)
        # 密码走 DPAPI 独立文件，绝不明文写盘。
        if fields.get("password"):
            self._save_account_password(fields["id"], fields["password"])
        self.refresh_account_panel()
        self._append_log(f"账号 {fields['id']} 已新增。\n")

    def _account_form_edit(self) -> None:
        selection = self.account_tree.selection()
        if not selection:
            messagebox.showwarning("提示", "请先在列表中选中一个账号。")
            return
        iid = selection[0]
        data = _load_accounts()
        account = next((a for a in data["accounts"] if str(a.get("id")) == iid), None)
        if account is None:
            return
        fields, ok = self._account_form_window(f"编辑账号 {account['id']}")
        if not ok:
            return
        account["name"] = fields["name"] or account.get("id", "")
        account["enabled"] = fields["enabled"]
        account["cdp_port"] = fields["cdp_port"]
        account["login_mode"] = fields["login_mode"]
        account["profile_dir"] = fields["profile_dir"]
        account["slider_retry"] = fields.get("slider_retry", 3)
        account["slider_wait_human"] = fields.get("slider_wait_human", 30)
        _save_accounts(data)
        if fields.get("password"):
            self._save_account_password(account["id"], fields["password"])
        self.refresh_account_panel()
        self._append_log(f"账号 {account['id']} 已更新。\n")

    def _account_delete(self) -> None:
        selection = self.account_tree.selection()
        if not selection:
            messagebox.showwarning("提示", "请先在列表中选中一个账号。")
            return
        iid = selection[0]
        data = _load_accounts()
        before = len(data["accounts"])
        data["accounts"] = [a for a in data["accounts"] if str(a.get("id")) != iid]
        if len(data["accounts"]) == before:
            return
        if not messagebox.askyesno("确认删除", f"确定删除账号 {iid}？其 DPAPI 凭据文件将一并清除。"):
            return
        _save_accounts(data)
        credential_path = _credential_file(iid)
        if credential_path.is_file():
            try:
                credential_path.unlink()
            except OSError:
                pass
        self.refresh_account_panel()
        self._append_log(f"账号 {iid} 已删除。\n")

    def refresh_account_panel(self) -> None:
        if not hasattr(self, "account_tree"):
            return
        for item in self.account_tree.get_children():
            self.account_tree.delete(item)
        data = _load_accounts()
        for account in data["accounts"]:
            self.account_tree.insert(
                "",
                tk.END,
                iid=str(account.get("id", "")),
                values=(
                    account.get("id", ""),
                    account.get("name", ""),
                    "是" if account.get("enabled") else "否",
                    account.get("login_mode", "autofill"),
                    account.get("cdp_port", ""),
                    account.get("profile_dir", "") or "（自动）",
                    len(account.get("categories") or []),
                    f"重试{account.get('slider_retry', 3)}次/等待{account.get('slider_wait_human', 30)}s",
                ),
            )

    def _save_account_password(self, account_id: str, password: str) -> None:
        try:
            save_credentials(account_id, password, path=_credential_file(account_id))
            self._append_log(f"账号 {account_id} 密码已加密保存（DPAPI）。\n")
        except CredentialError as exc:
            messagebox.showerror("凭据保存失败", str(exc))

    # ------------------------------------------------------------- 批量控制台
    def _build_batch_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(tab, text="批量控制台")

        try:
            import meituan_lister.batch  # noqa: F401

            engine_ready = True
        except Exception:  # noqa: BLE001
            engine_ready = False
        self.batch_engine_ready = engine_ready

        toolbar = ttk.Frame(tab)
        toolbar.pack(fill=tk.X, pady=(0, 6))
        self.batch_start_button = ttk.Button(toolbar, text="启动批量", style="Accent.TButton", command=self._batch_start)
        self.batch_start_button.pack(side=tk.LEFT, padx=4)
        self.batch_stop_button = ttk.Button(toolbar, text="停止", command=self._batch_stop, state=tk.DISABLED)
        self.batch_stop_button.pack(side=tk.LEFT, padx=4)
        self.batch_mode_var = tk.StringVar(value="--execute")
        ttk.Combobox(
            toolbar, textvariable=self.batch_mode_var,
            values=("--execute", "--dry-run"), state="readonly", width=14,
        ).pack(side=tk.LEFT, padx=4)
        if not engine_ready:
            ttk.Label(toolbar, text="批量引擎未就绪（等待 meituan_lister/batch.py）", foreground=_WARN).pack(
                side=tk.LEFT, padx=10
            )
            self.batch_start_button.configure(state=tk.DISABLED)
            self.batch_stop_button.configure(state=tk.DISABLED)

        self.batch_account_var = tk.StringVar(value="当前账号: -")
        self.batch_stage_var = tk.StringVar(value="阶段: -")
        status_line = ttk.Frame(tab)
        status_line.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(status_line, textvariable=self.batch_account_var, foreground=_ACCENT).pack(side=tk.LEFT, padx=4)
        ttk.Label(status_line, textvariable=self.batch_stage_var).pack(side=tk.LEFT, padx=12)

        self.batch_progress = ttk.Progressbar(tab, mode="determinate", maximum=100)
        self.batch_progress.pack(fill=tk.X, pady=(0, 6))

        # 汇总表 + 待人工列表
        middle = ttk.Frame(tab)
        middle.pack(fill=tk.BOTH, expand=True, pady=(0, 6))
        summary_box = ttk.LabelFrame(middle, text="账号汇总", style="Panel.TFrame")
        summary_box.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 4))
        self.batch_summary_tree = ttk.Treeview(
            summary_box, columns=("account", "status", "done", "skipped", "failed"), show="headings", height=6
        )
        for key, text in (("account", "账号"), ("status", "状态"), ("done", "完成"), ("skipped", "跳过"), ("failed", "失败")):
            self.batch_summary_tree.heading(key, text=text)
            self.batch_summary_tree.column(key, width=100 if key != "account" else 120, anchor="w")
        self.batch_summary_tree.pack(fill=tk.BOTH, expand=True, padx=4, pady=4)

        human_box = ttk.LabelFrame(middle, text="待人工处理", style="Panel.TFrame")
        human_box.pack(side=tk.RIGHT, fill=tk.BOTH, expand=True, padx=(4, 0))
        self.batch_human_tree = ttk.Treeview(
            human_box, columns=("account", "reason"), show="headings", height=6
        )
        self.batch_human_tree.heading("account", text="账号")
        self.batch_human_tree.heading("reason", text="原因")
        self.batch_human_tree.column("account", width=100, anchor="w")
        self.batch_human_tree.column("reason", width=220, anchor="w")
        self.batch_human_tree.pack(fill=tk.BOTH, expand=True, padx=4, pady=4)

    def _batch_start(self) -> None:
        if not self.batch_engine_ready:
            messagebox.showwarning("引擎未就绪", "meituan_lister/batch.py 尚未就绪，批量功能暂不可用。")
            return
        if self.running:
            messagebox.showwarning("提示", "已有任务在运行。")
            return
        data = _load_accounts()
        enabled = [a for a in data["accounts"] if a.get("enabled")]
        if not enabled:
            messagebox.showwarning("提示", "账号管理中没有启用的账号。")
            return
        if not messagebox.askyesno("启动批量", f"将按顺序处理 {len(enabled)} 个账号，确定启动？"):
            return

        self._begin_operation(cancellable=True, status=f"批量运行中（{len(enabled)} 个账号）")
        self.batch_progress.configure(value=0)
        self.batch_stop_button.configure(state=tk.NORMAL)
        self.batch_start_button.configure(state=tk.DISABLED)
        worker = threading.Thread(
            target=self._run_batch_worker,
            args=(str(ACCOUNTS_FILE),),
            kwargs={"dry_run": self.batch_mode_var.get() == "--dry-run"},
            daemon=True,
        )
        worker.start()

    def _batch_stop(self) -> None:
        if self.stop_event is not None:
            self.stop_event.set()
            self._append_log("停止请求已发送给批量任务（当前账号将在安全点停止）。\n")
        self.batch_stop_button.configure(state=tk.DISABLED)

    def _run_batch_worker(self, accounts_file: str, dry_run: bool) -> None:
        """引擎契约桥：仅调 meituan_lister.batch.run_batch，不实现引擎逻辑。"""
        try:
            from meituan_lister.batch import run_batch
        except Exception as exc:  # noqa: BLE001
            self.messages.put(("done", self.operation_id, (1, f"批量引擎不可用: {exc}")))
            return
        stop_event = threading.Event()
        self.stop_event = stop_event

        def on_event(event: RunEvent) -> None:
            self.messages.put(("event", self.operation_id, event))

        def on_log(text: str) -> None:
            self.messages.put(("log", self.operation_id, text))

        try:
            result = run_batch(
                accounts_file=accounts_file,
                dry_run=dry_run,
                on_event=on_event,
                stop_event=stop_event,
            )
            self.messages.put(("done", self.operation_id, (0, result)))
        except Exception as exc:  # noqa: BLE001
            self.messages.put(("done", self.operation_id, (1, f"{type(exc).__name__}: {exc}")))

    # ------------------------------------------------------------- 定时配置
    def _build_schedule_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(tab, text="定时配置")

        # 内置定时任务
        builtin_box = ttk.LabelFrame(tab, text="内置定时器（读取 accounts.json 中的 cron 配置）", style="Panel.TFrame")
        builtin_box.pack(fill=tk.X, pady=(0, 8))
        self.schedule_cron_var = tk.StringVar(value="0 9 * * 1-5")
        self.schedule_enabled_var = tk.BooleanVar(value=False)
        self.schedule_builtin_status_var = tk.StringVar(value="定时器未启动")
        ttk.Label(builtin_box, text="Cron 表达式:").grid(row=0, column=0, sticky="w", padx=8, pady=4)
        cron_entry = ttk.Entry(builtin_box, textvariable=self.schedule_cron_var, width=22)
        cron_entry.grid(row=0, column=1, sticky="w", padx=8)
        self.schedule_start_button = ttk.Button(
            builtin_box, text="启动定时器", command=self._schedule_builtin_start
        )
        self.schedule_start_button.grid(row=0, column=2, padx=4)
        self.schedule_stop_button = ttk.Button(
            builtin_box, text="停止定时器", command=self._schedule_builtin_stop, state=tk.DISABLED
        )
        self.schedule_stop_button.grid(row=0, column=3, padx=4)
        ttk.Label(builtin_box, textvariable=self.schedule_builtin_status_var, style="Sub.TLabel").grid(
            row=1, column=0, columnspan=4, sticky="w", padx=8, pady=(0, 4)
        )
        cron_help = ttk.Label(
            builtin_box,
            text=(
                "格式: 分 时 日 月 周  (例如: 0 9 * * 1-5 = 工作日 9:00, 30 8 * * * = 每天 8:30)\n"
                "需安装 croniter: pip install croniter\n"
                "内置定时器会在后台轮询，到期自动触发 run_batch。"
            ),
            style="Sub.TLabel",
            wraplength=600,
        )
        cron_help.grid(row=2, column=0, columnspan=4, sticky="w", padx=8, pady=(0, 4))

        # 外部 schtasks 生成器（保留原有功能）
        schtasks_box = ttk.LabelFrame(tab, text="Windows 计划任务生成（schtasks）", style="Panel.TFrame")
        schtasks_box.pack(fill=tk.X, pady=(0, 8))
        self.schedule_time_var = tk.StringVar(value="02:00")
        self.schedule_days_var = tk.StringVar(value="每天")
        ttk.Label(schtasks_box, text="执行时间 (HH:MM):").grid(row=0, column=0, sticky="w", padx=8, pady=4)
        ttk.Entry(schtasks_box, textvariable=self.schedule_time_var, width=10).grid(row=0, column=1, sticky="w", padx=8)
        ttk.Label(schtasks_box, text="周期:").grid(row=0, column=2, sticky="w", padx=8, pady=4)
        ttk.Combobox(
            schtasks_box, textvariable=self.schedule_days_var,
            values=("每天", "周一", "周二", "周三", "周四", "周五", "周六", "周日"),
            state="readonly", width=10,
        ).grid(row=0, column=3, sticky="w", padx=8)
        ttk.Button(schtasks_box, text="生成 schtasks 命令", command=self._schedule_generate).grid(
            row=0, column=4, padx=8
        )

        cmd_box = ttk.LabelFrame(tab, text="schtasks 命令（复制到管理员终端执行）", style="Panel.TFrame")
        cmd_box.pack(fill=tk.X, expand=False, pady=(0, 8))
        self.schedule_cmd_var = tk.StringVar(
            value="# 输入时间与周期后点击“生成 schtasks 命令”"
        )
        cmd = tk.Text(cmd_box, height=4, bg="#0f172a", fg=_FG, relief=tk.FLAT, padx=8, pady=6)
        cmd.pack(fill=tk.X, padx=6, pady=6)
        cmd.insert("1.0", self.schedule_cmd_var.get())
        cmd.configure(state=tk.DISABLED)

        warn = ttk.LabelFrame(tab, text="重要提示（必读）", style="Panel.TFrame")
        warn.pack(fill=tk.X)
        ttk.Label(
            warn,
            text=(
                "• 内置定时器：读取 accounts.json 中的 policy.schedule_cron，在后台按 cron 触发。\n"
                "  无需安装 Windows 计划任务，但需保持 GUI 程序运行。\n"
                "• Windows 计划任务（schtasks）：以【与你平时运行 Chrome 相同的用户】运行，\n"
                "  不要选择 SYSTEM（无法访问用户级 Chrome user-data-dir 与 DPAPI 凭据）。\n"
                "• 两种方式二选一即可，互不冲突。"
            ),
            style="Sub.TLabel",
            justify=tk.LEFT,
        ).pack(anchor="w", padx=8, pady=6)

    _schedule_thread: threading.Thread | None = None

    def _schedule_builtin_start(self) -> None:
        """启动内置定时器。"""
        cron = self.schedule_cron_var.get().strip()
        if not cron:
            messagebox.showerror("参数错误", "Cron 表达式不能为空。")
            return
        try:
            import croniter  # noqa: F401
        except ImportError:
            messagebox.showerror("依赖缺失", "内置定时器需要 croniter 库，请执行: pip install croniter")
            return

        # 更新 accounts.json 中的 schedule 配置
        data = _load_accounts()
        if "policy" not in data:
            data["policy"] = {}
        data["policy"]["schedule_enabled"] = True
        data["policy"]["schedule_cron"] = cron
        _save_accounts(data)

        self.schedule_builtin_status_var.set("定时器启动中...")
        self.schedule_start_button.configure(state=tk.DISABLED)

        # 在后台线程中启动定时器
        self._schedule_thread = threading.Thread(
            target=self._schedule_thread_worker,
            args=(cron,),
            daemon=True,
        )
        self._schedule_thread.start()
        self.schedule_stop_button.configure(state=tk.NORMAL)
        self.schedule_builtin_status_var.set(f"定时器已启动，cron={cron}")

    def _schedule_thread_worker(self, cron: str) -> None:
        """定时器后台线程：轮询 cron 触发时机，到期调用 run_batch。"""
        import time
        try:
            from croniter import croniter
        except ImportError:
            self.messages.put(("log", self.operation_id, "[定时器] 缺少 croniter 库\n"))
            return

        try:
            base = time.localtime(time.time())
            cron_iter = croniter(cron, base)
            next_trigger = cron_iter.get_next(ret_type=float)
        except Exception as exc:
            self.messages.put(("log", self.operation_id, f"[定时器] cron 解析失败: {exc}\n"))
            return

        while True:
            # 检查是否被停止
            if self._schedule_thread is None:
                break

            now = time.time()
            if now >= next_trigger:
                from meituan_lister.batch import run_batch

                self.messages.put(("log", self.operation_id, "[定时器] 触发时间到，启动批量任务...\n"))
                stop_event = threading.Event()
                self.stop_event = stop_event

                def on_event(event: RunEvent) -> None:
                    self.messages.put(("event", self.operation_id, event))

                try:
                    result = run_batch(
                        accounts_file=str(ACCOUNTS_FILE),
                        dry_run=False,
                        on_event=on_event,
                        stop_event=stop_event,
                    )
                    self.messages.put(
                        (
                            "log",
                            self.operation_id,
                            f"[定时器] 执行完成：处理={result.processed} 成功={result.done} "
                            f"失败={result.failed}\n",
                        )
                    )
                except Exception as exc:
                    self.messages.put(("log", self.operation_id, f"[定时器] 执行异常: {exc}\n"))

                # 计算下一次触发
                base = time.localtime(time.time())
                cron_iter = croniter(cron, base)
                next_trigger = cron_iter.get_next(ret_type=float)
                self.messages.put(
                    (
                        "status",
                        self.operation_id,
                        f"定时器运行中，下次触发={time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(next_trigger))}",
                    )
                )

            time.sleep(30)

    def _schedule_builtin_stop(self) -> None:
        """停止内置定时器。"""
        self._schedule_thread = None
        data = _load_accounts()
        if "policy" in data:
            data["policy"]["schedule_enabled"] = False
            _save_accounts(data)
        self.schedule_start_button.configure(state=tk.NORMAL)
        self.schedule_stop_button.configure(state=tk.DISABLED)
        self.schedule_builtin_status_var.set("定时器已停止")
        self._append_log("内置定时器已停止。\n")

    def _build_run_batch_bat(self) -> str:
        """生成 run_batch.bat 内容（schtasks 指向的执行入口）。"""
        bat = _APP_DIR / "run_batch.bat"
        if getattr(sys, "frozen", False):
            # 便携 exe 版：直接调用打包好的批量 exe（目标机无需 Python/venv）。
            lines = [
                "@echo off",
                'cd /d "%~dp0"',
                '"%~dp0MeituanAutoListerBatch-v2.0.1.exe" --execute',
                "echo Batch finished.",
            ]
        else:
            lines = [
                "@echo off",
                'cd /d "%~dp0"',
                f'python -m meituan_lister.batch --execute --accounts "{ACCOUNTS_FILE}"',
                "echo Batch finished.",
            ]
        try:
            bat.write_text("\r\n".join(lines) + "\r\n", encoding="ascii", errors="replace")
        except OSError as exc:
            self._append_log(f"写入 run_batch.bat 失败: {exc}\n")
        return str(bat)

    def _schedule_generate(self) -> None:
        time_spec = self.schedule_time_var.get().strip()
        parts = time_spec.split(":")
        if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
            messagebox.showerror("参数错误", "执行时间格式必须为 HH:MM（24 小时制）。")
            return
        hour, minute = int(parts[0]), int(parts[1])
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            messagebox.showerror("参数错误", "执行时间超出范围（00:00–23:59）。")
            return
        bat = self._build_run_batch_bat()
        if self.schedule_days_var.get() == "每天":
            schedule = "/SC DAILY"
        else:
            day_en = {
                "周一": "MON", "周二": "TUE", "周三": "WED", "周四": "THU",
                "周五": "FRI", "周六": "SAT", "周日": "SUN",
            }.get(self.schedule_days_var.get(), "MON")
            schedule = f"/SC WEEKLY /D {day_en}"
        command = (
            f'schtasks /Create /TN "MeituanAutoLister-Batch" /TR "\"{bat}\" /ST {time_spec} '
            f'{schedule} /RU "%USERNAME%" /F'
        )
        if not self.schedule_enabled_var.get():
            command = f'schtasks /Delete /TN "MeituanAutoLister-Batch" /F'
        self._set_schedule_cmd(command + "\n\n# 以“与 Chrome 相同的用户账户”运行：默认不加 /RU SYSTEM；"
                                       "需要管理员权限时追加 /RL HIGHEST")
        self._append_log("已生成定时配置命令（见“定时配置”页）。\n")

    def _set_schedule_cmd(self, text: str) -> None:
        self.schedule_cmd_var.set(text)

    # ------------------------------------------------------------- 凭据
    def _refresh_credentials_status(self) -> None:
        try:
            credential_path = _CREDS_DIR / "credentials.json"
            loaded = load_credentials(path=credential_path)
            if loaded is None:
                self.credentials_status_var.set("登录凭据（本机加密）·未保存")
            else:
                self.credentials_status_var.set("登录凭据（本机加密）·已保存")
        except CredentialError:
            self.credentials_status_var.set("登录凭据（本机加密）·不可用，请重新保存")

    def _save_credentials(self) -> None:
        account = self.account_var.get().strip()
        password = self.password_var.get()
        if not account or not password:
            messagebox.showerror("参数错误", "账号和密码都不能为空。")
            return
        try:
            save_credentials(account, password, path=_CREDS_DIR / "credentials.json")
        except CredentialError as exc:
            messagebox.showerror("凭据保存失败", str(exc))
            return
        self.password_var.set("")
        self._refresh_credentials_status()
        self._append_log("登录凭据已加密保存到当前 Windows 用户目录。\n")

    def _clear_credentials(self) -> None:
        try:
            removed = clear_credentials(path=_CREDS_DIR / "credentials.json")
        except CredentialError as exc:
            messagebox.showerror("清除凭据失败", str(exc))
            return
        self._refresh_credentials_status()
        if removed:
            self._append_log("登录凭据已清除。\n")

    # ------------------------------------------------------------- 连接操作
    def _get_endpoint(self) -> str | None:
        endpoint = self.cdp_var.get().strip()
        if not endpoint:
            messagebox.showerror("参数错误", "CDP 地址不能为空。")
            return None
        parsed = urlsplit(endpoint)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            messagebox.showerror("参数错误", "CDP 地址必须包含有效的 http/https scheme 和主机名。")
            return None
        try:
            port = parsed.port
        except ValueError:
            messagebox.showerror("参数错误", "CDP 地址的端口必须是 1 到 65535 的数字。")
            return None
        if port is None:
            messagebox.showerror("参数错误", "CDP 地址必须显式包含端口。")
            return None
        return endpoint

    def _check_connection(self) -> None:
        if self.running:
            return
        endpoint = self._get_endpoint()
        if endpoint is None:
            return
        self._begin_operation(cancellable=False, status="检测连接中")
        op_id = self.operation_id
        worker = threading.Thread(target=self._check_connection_worker, args=(endpoint, op_id), daemon=True)
        worker.start()

    def _check_connection_worker(self, endpoint: str, op_id: int) -> None:
        try:
            response = probe_cdp(endpoint)
            if response is None:
                result = ("未连接", _ERROR, "未检测到 Chrome CDP 连接。")
            else:
                result = ("已连接", _OK, "已检测到 Chrome CDP 连接。")
        except Exception as exc:  # noqa: BLE001
            result = ("未连接", _ERROR, f"检测浏览器连接失败: {exc}")
        self.messages.put(("connection", op_id, result))
        self.messages.put(("browser_done", op_id, "连接检测完成"))

    def _start_browser(self) -> None:
        if self.running:
            return
        endpoint = self._get_endpoint()
        if endpoint is None:
            return
        self._begin_operation(cancellable=False, status="启动专用 Chrome 中")
        op_id = self.operation_id
        worker = threading.Thread(target=self._start_browser_worker, args=(endpoint, op_id), daemon=True)
        worker.start()

    def _start_browser_worker(self, endpoint: str, op_id: int) -> None:
        try:
            launch = ensure_chrome(endpoint=endpoint)
            ok = bool(launch and launch.ok)
            message = f"已启动/复用专用 Chrome（{endpoint}）。" if ok else (launch and launch.message) or "启动失败。"
            self.messages.put(("long_log", op_id, f"[浏览器] {message}\n"))
        except Exception as exc:  # noqa: BLE001
            self.messages.put(
                (
                    "long_log",
                    op_id,
                    f"[浏览器] 启动专用 Chrome 失败：{exc}\n"
                    f"（请确认 Chrome 已安装，且 {endpoint} 未被其他程序占用）",
                )
            )
        self.messages.put(("browser_done", op_id, "启动专用 Chrome 完成"))

    # ------------------------------------------------------------- 单账号运行
    def _run_clicked(self) -> None:
        if not messagebox.askyesno("确认执行", "将正式执行上架操作，确认开始？"):
            return
        self._start(dry_run=False)

    def _start(self, dry_run: bool) -> None:
        endpoint = self._get_endpoint()
        if endpoint is None:
            return
        selected = [p.display for p in SELECTABLE_CATEGORY_PATHS if self.category_vars.get(p.display) and self.category_vars[p.display].get()]
        if not selected:
            messagebox.showerror("参数错误", "至少勾选一个完整三级类目。")
            return
        argv = [
            "--cdp", endpoint,
            "--categories", *selected,
        ]
        if dry_run:
            argv.append("--dry-run")
        else:
            argv.extend(["--execute", "--max", "1000"])
        stop_event = threading.Event()
        self._begin_operation(cancellable=True, status="扫描中" if dry_run else "运行中")
        worker = threading.Thread(
            target=self._run_worker,
            args=(argv, stop_event, self.operation_id),
            daemon=True,
        )
        worker.start()

    def _run_worker(self, argv: list[str], stop_event: threading.Event, op_id: int) -> None:
        self.stop_event = stop_event

        def on_event(event: RunEvent) -> None:
            self.messages.put(("event", op_id, event))

        def on_log(text: str) -> None:
            self.messages.put(("log", op_id, text))

        try:
            exit_code = asyncio.run(amain(argv, stop_event=stop_event, on_event=on_event, on_log=on_log))
            self.messages.put(("done", op_id, (exit_code, None)))
        except Exception as exc:  # noqa: BLE001
            self.messages.put(("done", op_id, (1, f"{type(exc).__name__}: {exc}")))

    def _request_stop(self) -> None:
        if self.stop_event is not None:
            self.stop_event.set()
        self.status_var.set("停止请求已发送，将在当前动作完成后停止")
        self.stop_button.configure(state=tk.DISABLED)
        self.batch_stop_button.configure(state=tk.DISABLED)

    def _begin_operation(self, cancellable: bool, status: str) -> None:
        self.operation_id += 1
        self.running = True
        self._final_status = status
        self.status_var.set(status)
        self.scan_button.configure(state=tk.DISABLED)
        self.run_button.configure(state=tk.DISABLED)
        self.browser_start_button.configure(state=tk.DISABLED)
        self.browser_check_button.configure(state=tk.DISABLED)
        self.stop_button.configure(state=tk.NORMAL if cancellable else tk.DISABLED)

    def _finish_operation(self, message: str | None = None) -> None:
        self.running = False
        self.stop_event = None
        if message:
            self.status_var.set(message)
        self.scan_button.configure(state=tk.NORMAL)
        self.run_button.configure(state=tk.NORMAL)
        self.browser_start_button.configure(state=tk.NORMAL)
        self.browser_check_button.configure(state=tk.NORMAL)
        self.stop_button.configure(state=tk.DISABLED)
        if hasattr(self, "batch_start_button"):
            self.batch_start_button.configure(state=tk.NORMAL if self.batch_engine_ready else tk.DISABLED)
        if hasattr(self, "batch_stop_button"):
            self.batch_stop_button.configure(state=tk.DISABLED)

    # ------------------------------------------------------------- 消息泵
    def _drain_messages(self) -> None:
        """每次最多处理 200 条消息；还有剩余就继续调度（保持原契约）。"""
        processed = 0
        logs: list[str] = []
        while processed < 200 and not self.messages.empty():
            try:
                message = self.messages.get_nowait()
            except queue.Empty:
                break
            processed += 1
            kind, op_id, value = message[0], message[1], message[2]
            if op_id != self.operation_id:
                # 过期消息：连接类检查或旧任务结果，忽略（不释放新操作的状态位）。
                continue
            if kind == "log":
                logs.append(str(value))
            elif kind == "long_log":
                logs.append(str(value))
            elif kind == "status":
                # 定时器状态更新（不受 operation_id 过滤）
                if hasattr(self, "schedule_builtin_status_var"):
                    self.schedule_builtin_status_var.set(str(value))
            elif kind == "event":
                if isinstance(value, RunEvent):
                    self._handle_run_event(value)
            elif kind == "connection":
                status_text, color = value
                self.conn_status_var.set(status_text)
                self._append_log(f"[连接] {status_text}\n")
            elif kind == "browser_done":
                self._finish_operation(str(value))
            elif kind == "done":
                code, error = value
                self._handle_worker_done(code, error)
        if logs:
            self._append_log("".join(logs))
        flush_logs()
        if not self.messages.empty():
            self.root.after(50, self._drain_messages)

    def _handle_run_event(self, event: RunEvent) -> None:
        """单账号 + 批量事件同一条流水线（字段全部防御式访问）。"""
        kind = getattr(event, "kind", "")
        self.stage_var.set(getattr(event, "stage", "-") or "-")
        page = getattr(event, "page", "-")
        total_pages = getattr(event, "total_pages", "-")
        if page not in (None, "-"):
            self.page_var.set(str(page))
        if total_pages not in (None, "-"):
            self.total_pages_var.set(str(total_pages))

        message = str(getattr(event, "message", "") or "")
        if message:
            self._append_log(message + "\n")

        summary: RunSummary | None = getattr(event, "summary", None)
        if summary is not None and hasattr(summary, "status"):
            self._update_summary(summary)

        if kind == "page_scan" or getattr(event, "stage", "") in ("扫描列表", "SCANNING_PAGE"):
            self.stage_var.set("扫描列表")
            stats = getattr(event, "page_scan_stats", None)
            if stats is not None:
                try:
                    self.candidates_var.set(str(getattr(stats, "down_count", "-")))
                except Exception:  # noqa: BLE001
                    pass

        if kind == "waiting_human":
            self.need_human_var.set(str(int(self.need_human_var.get() or 0) + 1))
            account = getattr(event, "account_id", None) or "-"
            reason = str(message or "待人工处理（验证码/短信）")
            if hasattr(self, "batch_human_tree"):
                self.batch_human_tree.insert("", tk.END, values=(account, reason))

        if kind == "slider_failed":
            self.need_human_var.set(str(int(self.need_human_var.get() or 0) + 1))
            account = getattr(event, "account_id", None) or "-"
            reason = "滑块验证失败，等待人工处理"
            if hasattr(self, "batch_human_tree"):
                self.batch_human_tree.insert("", tk.END, values=(account, reason))

        if getattr(event, "account_id", None):
            self.batch_account_var.set(f"当前账号: {event.account_id}")
            self._upsert_batch_summary(event)

    def _upsert_batch_summary(self, event: RunEvent) -> None:
        account = str(getattr(event, "account_id", "-") or "-")
        status = str(getattr(event, "status", RunStatus.PROCESSING_ITEM) or "") if hasattr(event, "status") else "-"
        if hasattr(self, "batch_summary_tree"):
            for item in self.batch_summary_tree.get_children():
                values = self.batch_summary_tree.item(item, "values")
                if values and values[0] == account:
                    self.batch_summary_tree.item(item, values=(*values[:1], status, *values[2:]))
                    return
            self.batch_summary_tree.insert("", tk.END, values=(account, status, "0", "0", "0"))

    def _handle_worker_done(self, code: int, error: object) -> None:
        if code == 0:
            if isinstance(error, RunSummary):
                self._update_summary(error)
                self._finish_operation("任务完成")
            elif isinstance(error, dict):
                self._final_status = f"批量完成: {len(error.get('accounts', []))} 个账号"
                self.status_var.set(self._final_status)
                self._finish_operation()
            else:
                self._final_status = "任务完成（退出码 0）"
                self.status_var.set(self._final_status)
                self._finish_operation()
        else:
            self.status_var.set(f"任务失败: {error}")
            self._append_log(f"[失败] {error}\n")
            self._finish_operation()

    def _update_summary(self, summary: RunSummary) -> None:
        def _num(name: str, default: str = "0") -> str:
            value = getattr(summary, name, None)
            return default if value is None else str(value)

        self.processed_var.set(_num("processed"))
        self.done_var.set(_num("done", "-"))
        self.skipped_var.set(_num("skipped"))
        self.failed_var.set(_num("failed"))
        need_human = getattr(summary, "need_human", None)
        self.need_human_var.set("0" if need_human is None else str(need_human))
        stage = getattr(summary, "stage", None)
        if stage:
            self.stage_var.set(str(stage))

    # ------------------------------------------------------------- 日志工具
    def _append_log(self, text: str) -> None:
        self.log.configure(state=tk.NORMAL)
        if self.log.index("end-1c") != "1.0":
            self.log.insert(tk.END, text)
        else:
            self.log.insert(tk.END, text.lstrip("\n"))
        # 行数上限 5000
        try:
            line_count = int(self.log.index("end-1c").split(".")[0])
            if line_count > 5000:
                self.log.delete("1.0", f"{line_count - 4999}.0")
        except (tk.TclError, ValueError):
            pass
        # 单行字符上限 500000
        try:
            if self.log.count("1.0", "end-1c", "chars")[0] > 500_000:
                self.log.delete("1.0", f"end-{500_000}c")
        except (tk.TclError, IndexError):
            pass
        self.log.see(tk.END)
        self.log.configure(state=tk.DISABLED)

    def _clear_log(self) -> None:
        self.log.configure(state=tk.NORMAL)
        self.log.delete("1.0", tk.END)
        self.log.configure(state=tk.DISABLED)

    @staticmethod
    def _demo() -> None:  # pragma: no cover - 仅自检
        return None


def main() -> None:
    root = tk.Tk()
    AutoListerApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()