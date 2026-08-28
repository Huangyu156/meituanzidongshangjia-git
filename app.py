"""Windows 图形界面：深色总览监控台（v1.3.0 基于 v1.2.9 增量扩展）。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk
from urllib.parse import urlsplit

from main import amain
from meituan_lister.accounts import load_accounts
from meituan_lister.batch import run_batch
from meituan_lister.browser.launcher import (
    classify_cdp_response,
    ensure_chrome,
    open_product_list,
    probe_cdp,
)
from meituan_lister.domain.models import RunEvent, RunStatus, RunSummary
from meituan_lister.domain.rules import SELECTABLE_CATEGORY_PATHS
from meituan_lister.schedule import schedule_status, start_schedule, stop_schedule
from meituan_lister.security.credentials import (
    CredentialError,
    clear_credentials,
    load_credentials,
    save_credentials,
)

_BG = "#0b1120"
_PANEL = "#111827"
_CARD = "#172033"
_TEXT = "#e5e7eb"
_MUTED = "#94a3b8"
_ACCENT = "#38bdf8"
_OK = "#4ade80"
_WARN = "#fbbf24"
_ERROR = "#b91c1c"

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
        self.running = False
        self.operation_id = 0
        self.stop_event: threading.Event | None = None
        self._final_status: RunStatus | None = None
        self._schedule_thread: threading.Thread | None = None

        root.title("美团买药商品处理监控台 v1.3.0")
        root.geometry("1180x820")
        root.minsize(960, 650)
        root.configure(background=_BG)
        self._configure_style()
        self._build_ui()
        self.root.after(100, self._drain_messages)

    def _configure_style(self) -> None:
        style = ttk.Style(self.root)
        with contextlib.suppress(tk.TclError):
            style.theme_use("clam")
        style.configure(".", background=_BG, foreground=_TEXT, fieldbackground=_CARD)
        style.configure("Panel.TFrame", background=_PANEL)
        style.configure("Card.TFrame", background=_CARD)
        style.configure("TLabel", background=_BG, foreground=_TEXT)
        style.configure("Panel.TLabel", background=_PANEL, foreground=_TEXT)
        style.configure("Muted.TLabel", background=_PANEL, foreground=_MUTED)
        style.configure("Title.TLabel", background=_BG, foreground=_TEXT, font=("Microsoft YaHei UI", 16, "bold"))
        style.configure("Stat.TLabel", background=_CARD, foreground=_TEXT, font=("Consolas", 18, "bold"))
        style.configure("StatName.TLabel", background=_CARD, foreground=_MUTED)
        style.configure("TLabelframe", background=_PANEL, foreground=_TEXT, bordercolor="#334155")
        style.configure("TLabelframe.Label", background=_PANEL, foreground=_MUTED)
        style.configure("TCheckbutton", background=_PANEL, foreground=_TEXT)
        style.map("TCheckbutton", background=[("active", _PANEL)])
        style.configure("TEntry", fieldbackground=_CARD, foreground=_TEXT, insertcolor=_TEXT)
        style.configure("TButton", background="#24324a", foreground=_TEXT, padding=(10, 7))
        style.map("TButton", background=[("active", "#334766"), ("disabled", "#182235")])
        style.configure("Accent.TButton", background="#0369a1", foreground="#ffffff")
        style.map("Accent.TButton", background=[("active", "#0284c7")])
        style.configure("Stop.TButton", background="#991b1b", foreground="#ffffff")
        style.configure("TNotebook", background=_BG, borderwidth=0, tabmargins=(4, 2, 4, 0))
        style.configure("TNotebook.Tab", background=_PANEL, foreground=_MUTED, padding=(12, 5))
        style.map("TNotebook.Tab", background=[("selected", _CARD)], foreground=[("selected", _TEXT)])
        style.configure("Treeview", background=_PANEL, fieldbackground=_PANEL, foreground=_TEXT, rowheight=24)
        style.configure("Treeview.Heading", background=_CARD, foreground=_TEXT)
        style.map("Treeview", background=[("selected", "#334155")], foreground=[("selected", _TEXT)])

    def _build_ui(self) -> None:
        # ---- 顶部标题栏
        top = ttk.Frame(self.root, style="Panel.TFrame", padding=(16, 8))
        top.pack(fill=tk.X)
        ttk.Label(top, text="美团买药 · 商品处理监控台", style="Title.TLabel").pack(side=tk.LEFT)
        self.status_var = tk.StringVar(value="就绪")
        tk.Label(top, textvariable=self.status_var, background=_PANEL, foreground=_ACCENT,
                 font=("Microsoft YaHei UI", 11, "bold")).pack(side=tk.RIGHT)

        # ---- 统计卡
        stats = ttk.Frame(self.root, style="Panel.TFrame", padding=(12, 5))
        stats.pack(fill=tk.X, padx=12, pady=(6, 5))
        self.page_var = tk.StringVar(value="-")
        self.total_pages_var = tk.StringVar(value="-")
        self.page_candidates_var = tk.StringVar(value="0")
        self.candidates_var = tk.StringVar(value="0")
        self.exclusions_var = tk.StringVar(value="-")
        self.processed_var = tk.StringVar(value="0")
        self.done_var = tk.StringVar(value="0")
        self.skipped_var = tk.StringVar(value="0")
        self.failed_var = tk.StringVar(value="0")
        stat_items = (
            ("当前页", self.page_var), ("总页数", self.total_pages_var),
            ("本页候选", self.page_candidates_var), ("累计候选", self.candidates_var),
            ("已处理", self.processed_var), ("成功", self.done_var),
            ("跳过/阻断", self.skipped_var), ("失败", self.failed_var),
        )
        for column, (name, variable) in enumerate(stat_items):
            card = ttk.Frame(stats, style="Card.TFrame", padding=(14, 5))
            card.grid(row=0, column=column, sticky="nsew", padx=4)
            stats.columnconfigure(column, weight=1, minsize=100)
            ttk.Label(card, text=name, style="StatName.TLabel").pack()
            ttk.Label(card, textvariable=variable, style="Stat.TLabel").pack()

        # ---- Notebook 多标签页
        notebook_frame = ttk.Frame(self.root)
        notebook_frame.pack(fill=tk.BOTH, expand=True, padx=12, pady=(0, 6))
        self.notebook = ttk.Notebook(notebook_frame)
        self.notebook.pack(fill=tk.BOTH, expand=True)
        self._build_single_tab()
        self._build_accounts_tab()
        self._build_batch_tab()
        self._build_schedule_tab()

        # ---- 日志区
        log_panel = ttk.Frame(self.root, style="Panel.TFrame", padding=3)
        log_panel.pack(fill=tk.BOTH, expand=True, padx=12, pady=(0, 10))
        self.log = tk.Text(log_panel, height=8, wrap=tk.WORD, font=("Consolas", 10),
                           state=tk.DISABLED, background="#050914", foreground="#cbd5e1",
                           insertbackground=_TEXT, relief=tk.FLAT)
        scroll = ttk.Scrollbar(log_panel, orient=tk.VERTICAL, command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        self.log.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)

    # ================================================================ 单账号手动
    def _build_single_tab(self) -> None:
        tab = ttk.Frame(self.notebook, style="Panel.TFrame", padding=10)
        self.notebook.add(tab, text="单账号手动")

        left = ttk.Frame(tab, style="Panel.TFrame")
        left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 8))
        right = ttk.Frame(tab, style="Panel.TFrame")
        right.pack(side=tk.RIGHT, fill=tk.BOTH, expand=True)

        # 浏览器连接
        conn_box = ttk.LabelFrame(left, text="浏览器连接", style="Panel.TFrame")
        conn_box.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(conn_box, text="CDP 地址:").grid(row=0, column=0, sticky="w", padx=6, pady=4)
        self.cdp_var = tk.StringVar(value="http://127.0.0.1:9222")
        ttk.Entry(conn_box, textvariable=self.cdp_var, width=40).grid(row=0, column=1, sticky="we", padx=6, pady=4)
        conn_box.columnconfigure(1, weight=1)
        btn_frame = ttk.Frame(conn_box, style="Panel.TFrame")
        btn_frame.grid(row=1, column=0, columnspan=2, sticky="w", padx=6, pady=(0, 6))
        ttk.Button(btn_frame, text="一键启动浏览器", command=self._start_browser).pack(side=tk.LEFT, padx=2)
        ttk.Button(btn_frame, text="检测连接", command=self._check_connection).pack(side=tk.LEFT, padx=2)
        self.connection_badge = tk.Label(btn_frame, textvariable=tk.StringVar(value="未连接"),
                                         background=_PANEL, foreground=_ERROR)
        self.connection_badge.pack(side=tk.LEFT, padx=6)

        # 凭据区
        cred_box = ttk.LabelFrame(left, text="登录凭据（DPAPI 本机加密）", style="Panel.TFrame")
        cred_box.pack(fill=tk.X, pady=(0, 8))
        self.account_var = tk.StringVar()
        self.password_var = tk.StringVar()
        self.credentials_status_var = tk.StringVar(value="登录凭据（本机加密）·未保存")
        ttk.Label(cred_box, text="账号:").grid(row=0, column=0, sticky="w", padx=6, pady=4)
        ttk.Entry(cred_box, textvariable=self.account_var, width=20).grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(cred_box, text="密码:").grid(row=0, column=2, sticky="w", padx=6, pady=4)
        ttk.Entry(cred_box, textvariable=self.password_var, width=20, show="●").grid(row=0, column=3, sticky="w", padx=6)
        ttk.Button(cred_box, text="保存凭据", command=self._save_credentials).grid(row=0, column=4, padx=2)
        ttk.Button(cred_box, text="清除凭据", command=self._clear_credentials).grid(row=0, column=5, padx=2)
        ttk.Label(cred_box, textvariable=self.credentials_status_var, style="Muted.TLabel").grid(
            row=1, column=0, columnspan=6, sticky="w", padx=6, pady=(0, 4))
        self._refresh_credentials_status()

        # 任务控制
        ctrl_box = ttk.LabelFrame(left, text="任务控制", style="Panel.TFrame")
        ctrl_box.pack(fill=tk.X, pady=(0, 8))
        self.scan_button = ttk.Button(ctrl_box, text="只读扫描", command=lambda: self._start(True))
        self.scan_button.pack(side=tk.LEFT, padx=6, pady=6)
        self.run_button = ttk.Button(ctrl_box, text="开始持续处理", style="Accent.TButton",
                                     command=lambda: self._start(False))
        self.run_button.pack(side=tk.LEFT, padx=6, pady=6)
        self.stop_button = ttk.Button(ctrl_box, text="安全停止", style="Stop.TButton",
                                      command=self._request_stop, state=tk.DISABLED)
        self.stop_button.pack(side=tk.LEFT, padx=6, pady=6)

        # 类目选择
        tree = ttk.LabelFrame(left, text="处理类目", style="Panel.TFrame")
        tree.pack(fill=tk.BOTH, expand=True)
        self.category_vars: dict[str, tk.BooleanVar] = {}
        cat_grid = ttk.Frame(tree, style="Panel.TFrame")
        cat_grid.pack(fill=tk.BOTH, expand=True, padx=6, pady=6)
        for index, path in enumerate(SELECTABLE_CATEGORY_PATHS):
            var = tk.BooleanVar(value=False)
            self.category_vars[path.display] = var
            ttk.Checkbutton(cat_grid, text=path.level3, variable=var).grid(row=index // 2, column=index % 2, sticky="w")

        # 当前商品
        current = ttk.Frame(right, style="Panel.TFrame", padding=16)
        current.pack(fill=tk.BOTH, expand=True)
        ttk.Label(current, text="当前商品", style="Panel.TLabel",
                  font=("Microsoft YaHei UI", 12, "bold")).pack(anchor=tk.W)
        self.current_title_var = tk.StringVar(value="等待任务")
        self.row_key_var = tk.StringVar(value="-")
        self.stage_var = tk.StringVar(value="就绪")
        ttk.Label(current, textvariable=self.current_title_var, style="Panel.TLabel",
                  font=("Microsoft YaHei UI", 18, "bold"), wraplength=700).pack(anchor=tk.W, pady=(20, 14))
        for name, variable in (
            ("行标识", self.row_key_var), ("当前阶段", self.stage_var), ("本页排除", self.exclusions_var),
        ):
            row = ttk.Frame(current, style="Card.TFrame", padding=12)
            row.pack(fill=tk.X, pady=5)
            ttk.Label(row, text=name, style="StatName.TLabel", width=10).pack(side=tk.LEFT)
            ttk.Label(row, textvariable=variable, style="Panel.TLabel", background=_CARD).pack(side=tk.LEFT)

    # ================================================================ 账号管理
    def _build_accounts_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(tab, text="账号管理")

        toolbar = ttk.Frame(tab)
        toolbar.pack(fill=tk.X, pady=(0, 6))
        ttk.Button(toolbar, text="新增账号", command=self._account_form_new).pack(side=tk.LEFT, padx=2)
        ttk.Button(toolbar, text="编辑", command=self._account_form_edit).pack(side=tk.LEFT, padx=2)
        ttk.Button(toolbar, text="删除", command=self._account_delete).pack(side=tk.LEFT, padx=2)
        ttk.Button(toolbar, text="刷新", command=self.refresh_account_panel).pack(side=tk.LEFT, padx=2)

        columns = ("id", "name", "enabled", "login_mode", "cdp_port", "profile_dir", "categories", "slider")
        self.account_tree = ttk.Treeview(tab, columns=columns, show="headings", height=8)
        headings = {
            "id": "ID", "name": "名称", "enabled": "启用",
            "login_mode": "登录方式", "cdp_port": "端口",
            "profile_dir": "Profile目录", "categories": "类目数", "slider": "滑块配置",
        }
        widths = {"id": 50, "name": 120, "enabled": 50, "login_mode": 110, "cdp_port": 70,
                  "profile_dir": 220, "categories": 70, "slider": 130}
        for key, text in headings.items():
            self.account_tree.heading(key, text=text)
            self.account_tree.column(key, width=widths[key], anchor="w")
        self.account_tree.pack(fill=tk.BOTH, expand=True)
        self.account_tree.bind("<Double-1>", lambda _e: self._account_form_edit())

        notes = ttk.LabelFrame(tab, text="登录方式说明", style="Panel.TFrame")
        notes.pack(fill=tk.X, pady=(6, 0))
        ttk.Label(notes, text=(
            "autofill：自动填表（DPAPI 密存）\n"
            "browser_saved：Chrome 密码管理器下拉选择\n"
            "manual：手动登录\n"
            "profile：复用已登录 profile"
        ), style="Muted.TLabel", justify=tk.LEFT).pack(anchor="w", padx=8, pady=4)
        self.refresh_account_panel()

    def refresh_account_panel(self) -> None:
        if not hasattr(self, "account_tree"):
            return
        for item in self.account_tree.get_children():
            self.account_tree.delete(item)
        data = _load_accounts_json()
        for account in data.get("accounts", []):
            slider_text = f"重试{account.get('slider_retry', 3)}次/等待{account.get('slider_wait_human', 30)}s"
            self.account_tree.insert("", tk.END, iid=str(account.get("id", "")),
                values=(account.get("id", ""), account.get("name", ""),
                        "是" if account.get("enabled") else "否",
                        account.get("credential", {}).get("mode", "autofill") if isinstance(account.get("credential"), dict) else account.get("login_mode", "autofill"),
                        account.get("cdp_port", ""), account.get("profile_dir", "") or "（自动）",
                        len(account.get("categories") or []), slider_text))

    def _account_form_window(self, title: str) -> tuple[dict, bool]:
        dialog = tk.Toplevel(self.root)
        dialog.title(title)
        dialog.configure(bg=_BG)
        dialog.transient(self.root)
        dialog.resizable(False, False)
        result: dict = {}
        confirmed = {"ok": False}

        fields = {
            "id": tk.StringVar(), "name": tk.StringVar(), "enabled": tk.BooleanVar(value=True),
            "login_mode": tk.StringVar(value="autofill"), "cdp_port": tk.StringVar(value="9221"),
            "profile_dir": tk.StringVar(), "password": tk.StringVar(value=""),
            "slider_retry": tk.StringVar(value="3"), "slider_wait_human": tk.StringVar(value="30"),
        }
        row = 0
        for label, var in (
            ("账号 ID（唯一）", fields["id"]), ("名称", fields["name"]), ("启用", fields["enabled"]),
            ("登录方式", fields["login_mode"]), ("CDP 端口", fields["cdp_port"]),
            ("Profile 目录（留空=自动）", fields["profile_dir"]),
        ):
            ttk.Label(dialog, text=label).grid(row=row, column=0, sticky="w", padx=8, pady=5)
            if label == "启用":
                ttk.Checkbutton(dialog, variable=var).grid(row=row, column=1, sticky="w", padx=8)
            elif label == "登录方式":
                ttk.Combobox(dialog, textvariable=var, values=("autofill", "browser_saved", "manual", "profile"),
                             state="readonly", width=26).grid(row=row, column=1, sticky="w", padx=8)
            else:
                ttk.Entry(dialog, textvariable=var, width=32).grid(row=row, column=1, sticky="w", padx=8)
            row += 1

        ttk.Label(dialog, text="密码（autofill 使用）").grid(row=row, column=0, sticky="w", padx=8, pady=5)
        ttk.Entry(dialog, textvariable=fields["password"], show="*", width=32).grid(row=row, column=1, sticky="w", padx=8)
        row += 1
        ttk.Label(dialog, text="滑块重试次数").grid(row=row, column=0, sticky="w", padx=8, pady=5)
        ttk.Spinbox(dialog, from_=0, to=10, textvariable=fields["slider_retry"], width=8).grid(row=row, column=1, sticky="w", padx=8)
        row += 1
        ttk.Label(dialog, text="滑块人工等待（秒）").grid(row=row, column=0, sticky="w", padx=8, pady=5)
        ttk.Spinbox(dialog, from_=0, to=300, textvariable=fields["slider_wait_human"], width=8).grid(row=row, column=1, sticky="w", padx=8)
        row += 1
        ttk.Label(dialog, text="browser_saved 模式生效", style="Muted.TLabel").grid(row=row, column=0, columnspan=2, sticky="w", padx=8, pady=(0, 4))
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
                messagebox.showerror("参数错误", "CDP 端口必须是 1–65535。", parent=dialog)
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

    def _account_form_new(self) -> None:
        fields, ok = self._account_form_window("新增账号")
        if not ok:
            return
        data = _load_accounts_json()
        for a in data["accounts"]:
            if a.get("id") == fields["id"]:
                messagebox.showerror("参数错误", f"账号 ID {fields['id']} 已存在。")
                return
        data["accounts"].append({
            "id": fields["id"], "name": fields["name"] or fields["id"],
            "enabled": fields["enabled"], "cdp_port": fields["cdp_port"],
            "credential": {"mode": fields["login_mode"]},
            "categories": [], "profile_dir": fields["profile_dir"] or "",
            "slider_retry": fields.get("slider_retry", 3),
            "slider_wait_human": fields.get("slider_wait_human", 30),
        })
        _save_accounts_json(data)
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
        data = _load_accounts_json()
        account = next((a for a in data["accounts"] if str(a.get("id")) == iid), None)
        if account is None:
            return
        fields, ok = self._account_form_window(f"编辑账号 {account['id']}")
        if not ok:
            return
        account["name"] = fields["name"] or account.get("id", "")
        account["enabled"] = fields["enabled"]
        account["cdp_port"] = fields["cdp_port"]
        account["credential"] = {"mode": fields["login_mode"]}
        account["profile_dir"] = fields["profile_dir"]
        account["slider_retry"] = fields.get("slider_retry", 3)
        account["slider_wait_human"] = fields.get("slider_wait_human", 30)
        _save_accounts_json(data)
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
        data = _load_accounts_json()
        before = len(data["accounts"])
        data["accounts"] = [a for a in data["accounts"] if str(a.get("id")) != iid]
        if len(data["accounts"]) == before:
            return
        if not messagebox.askyesno("确认删除", f"确定删除账号 {iid}？"):
            return
        _save_accounts_json(data)
        self.refresh_account_panel()
        self._append_log(f"账号 {iid} 已删除。\n")

    def _save_account_password(self, account_id: str, password: str) -> None:
        path = _CREDS_DIR / f"credentials-{account_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            save_credentials(account_id, password, path=path)
            self._append_log(f"账号 {account_id} 密码已加密保存。\n")
        except CredentialError as exc:
            messagebox.showerror("凭据保存失败", str(exc))

    # ================================================================ 批量控制台
    def _build_batch_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(tab, text="批量控制台")

        toolbar = ttk.Frame(tab)
        toolbar.pack(fill=tk.X, pady=(0, 6))
        self.batch_start_button = ttk.Button(toolbar, text="启动批量", style="Accent.TButton", command=self._batch_start)
        self.batch_start_button.pack(side=tk.LEFT, padx=4)
        self.batch_stop_button = ttk.Button(toolbar, text="停止", command=self._batch_stop, state=tk.DISABLED)
        self.batch_stop_button.pack(side=tk.LEFT, padx=4)
        self.batch_mode_var = tk.StringVar(value="--execute")
        ttk.Combobox(toolbar, textvariable=self.batch_mode_var, values=("--execute", "--dry-run"),
                      state="readonly", width=14).pack(side=tk.LEFT, padx=4)

        self.batch_account_var = tk.StringVar(value="当前账号: -")
        self.batch_stage_var = tk.StringVar(value="阶段: -")
        status_line = ttk.Frame(tab)
        status_line.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(status_line, textvariable=self.batch_account_var, foreground=_ACCENT).pack(side=tk.LEFT, padx=4)
        ttk.Label(status_line, textvariable=self.batch_stage_var).pack(side=tk.LEFT, padx=12)

        self.batch_progress = ttk.Progressbar(tab, mode="determinate", maximum=100)
        self.batch_progress.pack(fill=tk.X, pady=(0, 6))

        middle = ttk.Frame(tab)
        middle.pack(fill=tk.BOTH, expand=True, pady=(0, 6))
        summary_box = ttk.LabelFrame(middle, text="账号汇总", style="Panel.TFrame")
        summary_box.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 4))
        self.batch_summary_tree = ttk.Treeview(summary_box, columns=("account", "status", "done", "skipped", "failed"),
                                                show="headings", height=6)
        for key, text in (("account", "账号"), ("status", "状态"), ("done", "完成"), ("skipped", "跳过"), ("failed", "失败")):
            self.batch_summary_tree.heading(key, text=text)
            self.batch_summary_tree.column(key, width=100 if key != "account" else 120, anchor="w")
        self.batch_summary_tree.pack(fill=tk.BOTH, expand=True, padx=4, pady=4)

        human_box = ttk.LabelFrame(middle, text="待人工处理", style="Panel.TFrame")
        human_box.pack(side=tk.RIGHT, fill=tk.BOTH, expand=True, padx=(4, 0))
        self.batch_human_tree = ttk.Treeview(human_box, columns=("account", "reason"), show="headings", height=6)
        self.batch_human_tree.heading("account", text="账号")
        self.batch_human_tree.heading("reason", text="原因")
        self.batch_human_tree.column("account", width=100, anchor="w")
        self.batch_human_tree.column("reason", width=220, anchor="w")
        self.batch_human_tree.pack(fill=tk.BOTH, expand=True, padx=4, pady=4)

    def _batch_start(self) -> None:
        if self.running:
            messagebox.showwarning("提示", "已有任务在运行。")
            return
        data = _load_accounts_json()
        enabled = [a for a in data.get("accounts", []) if a.get("enabled")]
        if not enabled:
            messagebox.showwarning("提示", "账号管理中没有启用的账号。")
            return
        if not messagebox.askyesno("启动批量", f"将按顺序处理 {len(enabled)} 个账号，确定启动？"):
            return
        self._set_running(True, f"批量运行中（{len(enabled)} 个账号）", cancellable=True)
        self.batch_progress.configure(value=0)
        self.batch_stop_button.configure(state=tk.NORMAL)
        self.batch_start_button.configure(state=tk.DISABLED)
        worker = threading.Thread(target=self._run_batch_worker, args=(str(ACCOUNTS_FILE),),
                                  kwargs={"dry_run": self.batch_mode_var.get() == "--dry-run"}, daemon=True)
        worker.start()

    def _batch_stop(self) -> None:
        if self.stop_event is not None:
            self.stop_event.set()
            self._append_log("停止请求已发送给批量任务。\n")
        self.batch_stop_button.configure(state=tk.DISABLED)

    def _run_batch_worker(self, accounts_file: str, dry_run: bool) -> None:
        stop_event = threading.Event()
        self.stop_event = stop_event

        def on_event(event: RunEvent) -> None:
            self.messages.put(("event", self.operation_id, event))

        try:
            result = run_batch(accounts_file=accounts_file, dry_run=dry_run,
                               on_event=on_event, stop_event=stop_event)
            self.messages.put(("done", self.operation_id, (0, result)))
        except Exception as exc:
            self.messages.put(("done", self.operation_id, (1, f"{type(exc).__name__}: {exc}")))

    # ================================================================ 定时配置
    def _build_schedule_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(tab, text="定时配置")

        builtin_box = ttk.LabelFrame(tab, text="内置定时器（cron 配置）", style="Panel.TFrame")
        builtin_box.pack(fill=tk.X, pady=(0, 8))
        self.schedule_cron_var = tk.StringVar(value="0 9 * * 1-5")
        self.schedule_builtin_status_var = tk.StringVar(value="定时器未启动")

        ttk.Label(builtin_box, text="Cron 表达式:").grid(row=0, column=0, sticky="w", padx=8, pady=6)
        ttk.Entry(builtin_box, textvariable=self.schedule_cron_var, width=22).grid(row=0, column=1, sticky="w", padx=8)
        self.schedule_start_button = ttk.Button(builtin_box, text="启动定时器", command=self._schedule_builtin_start)
        self.schedule_start_button.grid(row=0, column=2, padx=4)
        self.schedule_stop_button = ttk.Button(builtin_box, text="停止定时器", command=self._schedule_builtin_stop,
                                                state=tk.DISABLED)
        self.schedule_stop_button.grid(row=0, column=3, padx=4)
        ttk.Label(builtin_box, textvariable=self.schedule_builtin_status_var, style="Muted.TLabel").grid(
            row=1, column=0, columnspan=4, sticky="w", padx=8, pady=(0, 6))

        ttk.Label(builtin_box, text="示例: 0 9 * * 1-5 = 工作日 9:00   |   30 8 * * * = 每天 8:30",
                  style="Muted.TLabel").grid(row=2, column=0, columnspan=4, sticky="w", padx=8, pady=(0, 6))

    def _schedule_builtin_start(self) -> None:
        cron = self.schedule_cron_var.get().strip()
        if not cron:
            messagebox.showerror("参数错误", "Cron 表达式不能为空。")
            return
        try:
            from croniter import croniter  # noqa: F401
        except ImportError:
            messagebox.showerror("依赖缺失", "内置定时器需要 croniter，请执行: pip install croniter")
            return
        data = _load_accounts_json()
        data.setdefault("policy", {})["schedule_enabled"] = True
        data["policy"]["schedule_cron"] = cron
        _save_accounts_json(data)
        self.schedule_builtin_status_var.set("定时器启动中...")
        self.schedule_start_button.configure(state=tk.DISABLED)
        self._schedule_thread = threading.Thread(target=self._schedule_thread_worker, args=(cron,), daemon=True)
        self._schedule_thread.start()
        self.schedule_stop_button.configure(state=tk.NORMAL)
        self.schedule_builtin_status_var.set(f"定时器已启动，cron={cron}")

    def _schedule_builtin_stop(self) -> None:
        self._schedule_thread = None
        data = _load_accounts_json()
        if "policy" in data:
            data["policy"]["schedule_enabled"] = False
            _save_accounts_json(data)
        self.schedule_start_button.configure(state=tk.NORMAL)
        self.schedule_stop_button.configure(state=tk.DISABLED)
        self.schedule_builtin_status_var.set("定时器已停止")
        self._append_log("内置定时器已停止。\n")

    def _schedule_thread_worker(self, cron: str) -> None:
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
            if self._schedule_thread is None:
                break
            now = time.time()
            if now >= next_trigger:
                self.messages.put(("log", self.operation_id, "[定时器] 触发，启动批量任务...\n"))
                stop_event = threading.Event()
                self.stop_event = stop_event

                def on_event(event: RunEvent) -> None:
                    self.messages.put(("event", self.operation_id, event))

                try:
                    result = run_batch(accounts_file=str(ACCOUNTS_FILE), dry_run=False,
                                       on_event=on_event, stop_event=stop_event)
                    self.messages.put(("log", self.operation_id,
                                       f"[定时器] 完成：处理={result.processed} 成功={result.done}\n"))
                except Exception as exc:
                    self.messages.put(("log", self.operation_id, f"[定时器] 异常: {exc}\n"))
                base = time.localtime(time.time())
                cron_iter = croniter(cron, base)
                next_trigger = cron_iter.get_next(ret_type=float)
            time.sleep(30)

    # ================================================================ 凭据
    def _refresh_credentials_status(self) -> None:
        try:
            loaded = load_credentials()
            self.credentials_status_var.set(
                "已保存凭据：一键启动将自动尝试登录" if loaded else "登录凭据（本机加密）·未保存")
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

    # ================================================================ 连接操作
    def _request_stop(self) -> None:
        if not self.running or self.stop_event is None:
            return
        self.stop_event.set()
        self.stop_button.configure(state=tk.DISABLED)
        self.status_var.set("停止请求已发送，将在当前动作完成后停止")
        self._append_log("已请求安全停止。\n")

    def _check_connection(self) -> None:
        if self.running:
            return
        endpoint = self._get_endpoint()
        if endpoint is None:
            return
        operation_id = self._set_running(True, "检测浏览器连接中")
        threading.Thread(target=self._check_connection_worker, args=(endpoint, operation_id), daemon=True).start()

    def _check_connection_worker(self, endpoint: str, operation_id: int) -> None:
        result = ("未连接", _ERROR, "检测浏览器连接失败。")
        try:
            response = probe_cdp(endpoint)
            if response is None:
                result = ("未连接", _ERROR, "未检测到 Chrome CDP 连接。")
            elif classify_cdp_response(response) == "chrome":
                result = ("已连接", _OK, "Chrome CDP 已连接。")
            else:
                result = ("端口被其他程序占用", _ERROR, "指定端口不是 Chrome。")
        except Exception as exc:
            result = ("未连接", _ERROR, f"检测浏览器连接失败: {exc}")
        finally:
            self.messages.put(("connection", operation_id, result[:2]))
            self.messages.put(("browser_done", operation_id, result[2]))

    def _start_browser(self) -> None:
        if self.running:
            return
        endpoint = self._get_endpoint()
        if endpoint is None:
            return
        operation_id = self._set_running(True, "启动浏览器中")
        self._append_log("\n正在安全启动或复用 Chrome……\n")
        threading.Thread(target=self._start_browser_worker, args=(endpoint, operation_id), daemon=True).start()

    def _start_browser_worker(self, endpoint: str, operation_id: int) -> None:
        try:
            result = ensure_chrome(endpoint)
            if not result.ok:
                self.messages.put(("connection", operation_id, ("未连接", _ERROR)))
                self.messages.put(("browser_done", operation_id, result.message))
                return
            try:
                navigation = asyncio.run(open_product_list(endpoint))
            except Exception as exc:
                self.messages.put(("connection", operation_id, ("未连接", _ERROR)))
                self.messages.put(("browser_done", operation_id, f"{result.message} 打开商品列表失败: {exc}"))
                return
            if not navigation.ok:
                self.messages.put(("connection", operation_id, ("已连接，需人工处理", _WARN)))
                self.messages.put(("browser_done", operation_id, navigation.message))
                return
            self.messages.put(("connection", operation_id, ("已连接", _OK)))
            self.messages.put(("browser_done", operation_id, navigation.message))
        except Exception as exc:
            self.messages.put(("connection", operation_id, ("未连接", _ERROR)))
            self.messages.put(("browser_done", operation_id, f"启动浏览器失败: {exc}"))

    def _get_endpoint(self) -> str | None:
        endpoint = self.cdp_var.get().strip()
        if not endpoint:
            messagebox.showerror("参数错误", "CDP 地址不能为空。")
            return None
        try:
            parsed = urlsplit(endpoint)
        except ValueError:
            messagebox.showerror("参数错误", "CDP 地址必须包含 scheme、主机名和端口。")
            return None
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            messagebox.showerror("参数错误", "CDP 地址必须包含 http/https 和主机名。")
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

    def _start(self, dry_run: bool) -> None:
        if self.running:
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
        operation_id = self._set_running(True, f"{mode}中", cancellable=True)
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
            if kind == "log":
                logs.append(str(value))
            elif kind == "event":
                flush_logs()
                self._handle_run_event(value)
            elif kind == "connection":
                flush_logs()
                status, color = value
                self.connection_badge.configure(text=str(status), foreground=str(color))
            elif kind == "browser_done":
                flush_logs()
                self._append_log(f"{value}\n")
                self._set_running(False, str(value))
            elif kind == "done":
                flush_logs()
                code, error = value
                self._handle_worker_done(int(code), str(error))
        flush_logs()
        self.root.after(50, self._drain_messages)

    def _handle_run_event(self, event: RunEvent) -> None:
        if event.page:
            self.page_var.set(str(event.page))
        if event.total_pages is not None:
            self.total_pages_var.set(str(event.total_pages))
        if event.title:
            self.current_title_var.set(event.title)
        if event.row_key:
            self.row_key_var.set(event.row_key)
        stage_names = {
            "dry_run": "只读扫描", "process_one": "处理中", "done": "完成",
            "submitted": "已提交", "skip": "跳过", "blocked": "阻断",
            "fail": "失败", "need_human": "需要人工", "recovering_page": "恢复页面",
        }
        if event.stage:
            self.stage_var.set(stage_names.get(event.stage, event.stage))
        if event.summary is not None:
            self._update_summary(event.summary)
        if event.page_scan_stats is not None:
            stats = event.page_scan_stats
            self.page_candidates_var.set(str(stats.candidates_before_dedup))
            self.exclusions_var.set("本页排除摘要：" + stats.exclusion_summary())
        if event.message:
            self._append_log(f"[{event.kind}] {event.message}\n")

        if event.status == RunStatus.RECOVERING_PAGE:
            detail = f"：{event.message}" if event.message else ""
            self.status_var.set(f"页面恢复中{detail}")
        elif event.kind == "list_ready":
            self.status_var.set("列表已恢复，继续运行" if self.running else "列表已就绪")
        elif event.status == RunStatus.WAITING_HUMAN:
            self._final_status = event.status
            detail = event.message or "流程报告需要人工介入。"
            self.status_var.set(f"等待人工介入：{detail}")
            messagebox.showwarning("需要人工介入", detail)
        elif event.kind == "slider_failed":
            self._final_status = RunStatus.WAITING_HUMAN
            detail = event.message or "滑块验证失败，需要人工处理。"
            self.status_var.set(f"滑块验证失败：{detail}")
            messagebox.showwarning("滑块验证失败", detail)
        elif event.status == RunStatus.STOP_REQUESTED:
            self.status_var.set("正在安全停止")
        elif event.status == RunStatus.STOPPED:
            self._final_status = event.status
            self.status_var.set("已安全停止")
        elif event.status == RunStatus.COMPLETED:
            self._final_status = event.status
            self.status_var.set("全部分页处理完成")
        elif event.status == RunStatus.PROCESSING_ITEM:
            self.status_var.set("正在处理商品")
        elif event.status == RunStatus.SCANNING_PAGE:
            self.status_var.set("正在扫描分页")

        # 批量事件更新
        if getattr(event, "account_id", None):
            self.batch_account_var.set(f"当前账号: {event.account_id}")
            self._upsert_batch_summary(event)
        if event.kind == "waiting_human" and hasattr(self, "batch_human_tree"):
            self.batch_human_tree.insert("", tk.END, values=(
                getattr(event, "account_id", "-") or "-",
                event.message or "待人工处理"))

    def _upsert_batch_summary(self, event: RunEvent) -> None:
        account = str(getattr(event, "account_id", "-") or "-")
        status = str(getattr(event, "status", RunStatus.PROCESSING_ITEM) or "")
        if not hasattr(self, "batch_summary_tree"):
            return
        for item in self.batch_summary_tree.get_children():
            values = self.batch_summary_tree.item(item, "values")
            if values and values[0] == account:
                self.batch_summary_tree.item(item, values=(*values[:1], status, *values[2:]))
                return
        self.batch_summary_tree.insert("", tk.END, values=(account, status, "0", "0", "0"))

    def _update_summary(self, summary: RunSummary) -> None:
        self.processed_var.set(str(summary.processed))
        self.done_var.set(str(summary.done))
        self.skipped_var.set(str(summary.skipped + summary.blocked))
        self.failed_var.set(str(summary.failed))
        self.candidates_var.set(str(summary.actionable_total))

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
        else:
            detail = error or f"后台流程退出，代码 {code}。"
            status = f"运行失败：{detail}"
            messagebox.showwarning("运行未完成", detail)
        self._set_running(False, status)
        self.stop_event = None
        self.batch_stop_button.configure(state=tk.DISABLED)
        self.batch_start_button.configure(state=tk.NORMAL)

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

    def _set_running(self, running: bool, status: str, *, cancellable: bool = False) -> int:
        if running:
            self.operation_id += 1
        self.running = running
        state = tk.DISABLED if running else tk.NORMAL
        for button in (self.scan_button, self.run_button, self.browser_start_button, self.browser_check_button):
            button.configure(state=state)
        for name in ("save_credentials_button", "clear_credentials_button"):
            button = getattr(self, name, None)
            if button is not None:
                button.configure(state=state)
        self.stop_button.configure(state=tk.NORMAL if running and cancellable else tk.DISABLED)
        self.status_var.set(status)
        return self.operation_id


def main() -> None:
    root = tk.Tk()
    with contextlib.suppress(tk.TclError):
        root.iconname("美团买药商品处理监控台")
    AutoListerApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()