"""深色监控台的无 Tk 依赖行为测试。"""

import queue
import threading
import tkinter as tk
import unittest
from unittest.mock import AsyncMock, patch

import main
from app import AutoListerApp
from meituan_lister.domain.models import (
    ProcessResult,
    RunEvent,
    RunStatus,
    RunSummary,
)
from meituan_lister.domain.rules import Outcome


class _Var:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class _Button:
    def __init__(self):
        self.state = None

    def configure(self, **kwargs):
        self.state = kwargs.get("state", self.state)


class _Badge:
    def __init__(self):
        self.foreground = None

    def configure(self, **kwargs):
        self.foreground = kwargs.get("foreground", self.foreground)


class _Root:
    def __init__(self):
        self.after_calls = []

    def after(self, *args):
        self.after_calls.append(args)


class _FakeLog:
    def __init__(self, lines):
        self.lines = list(lines)
        self.deleted = []
        self.inserted = []

    def configure(self, **_kwargs):
        return None

    def insert(self, _index, text):
        self.inserted.append(text)
        self.lines.extend(text.splitlines())

    def see(self, _index):
        return None

    def index(self, _index):
        if not self.lines:
            return "1.0"
        return f"{len(self.lines)}.{len(self.lines[-1])}"

    def count(self, _start, _end, _unit):
        return (len("\n".join(self.lines)),)

    def delete(self, start, end):
        self.deleted.append((start, end))
        if "chars" in end:
            character_count = int(end.split("+")[1].split()[0])
            joined = "\n".join(self.lines)[character_count:]
            self.lines = joined.split("\n") if joined else []
            return
        end_line = int(end.split(".")[0])
        del self.lines[: end_line - 1]


def _make_app() -> AutoListerApp:
    app = AutoListerApp.__new__(AutoListerApp)
    app.running = False
    app.operation_id = 0
    app.stop_event = None
    app.cdp_var = _Var("http://127.0.0.1:9222")
    app.category_vars = {
        "日用百货(药) > 日用品 > 生活日用": _Var(True),
        "日用百货(药) > 日用品 > 卫生消杀": _Var(False),
    }
    app.status_var = _Var("就绪")
    app.page_var = _Var("-")
    app.total_pages_var = _Var("-")
    app.page_candidates_var = _Var("0")
    app.candidates_var = _Var("0")
    app.exclusions_var = _Var("-")
    app.processed_var = _Var("0")
    app.done_var = _Var("0")
    app.skipped_var = _Var("0")
    app.failed_var = _Var("0")
    app.audit_total_var = _Var("0")
    app.audit_done_var = _Var("0")
    app.audit_manual_var = _Var("0")
    app.uplist_success_var = _Var("0")
    app.uplist_failed_var = _Var("0")
    app.llm_rewritten_var = _Var("0")
    app.llm_failed_var = _Var("0")
    app.llm_status_var = _Var("未配置")
    app.current_title_var = _Var("等待任务")
    app.row_key_var = _Var("-")
    app.stage_var = _Var("就绪")
    app.scan_button = _Button()
    app.run_button = _Button()
    app.stop_button = _Button()
    app.browser_start_button = _Button()
    app.browser_check_button = _Button()
    app._append_log = lambda *_args: None
    return app


class EndpointTests(unittest.TestCase):
    def test_get_endpoint_returns_valid_trimmed_address(self) -> None:
        app = _make_app()
        app.cdp_var = _Var("  http://127.0.0.1:9222  ")

        self.assertEqual(app._get_endpoint(), "http://127.0.0.1:9222")

    def test_start_rejects_invalid_address_without_starting_thread(self) -> None:
        app = _make_app()
        app.cdp_var = _Var("not-a-cdp-address")

        with (
            patch("app.messagebox.showerror") as showerror,
            patch("app.threading.Thread") as thread,
        ):
            app._start(dry_run=True)

        self.assertEqual(showerror.call_count, 1)
        self.assertIn("http/https", showerror.call_args.args[1])
        thread.assert_not_called()

    def test_start_does_not_require_category_selection(self) -> None:
        app = _make_app()
        app.category_vars = {"日用百货(药) > 日用品 > 生活日用": _Var(False)}

        with (
            patch("app.messagebox.showerror") as showerror,
            patch("app.threading.Thread") as thread,
        ):
            app._start(dry_run=True)

        showerror.assert_not_called()
        thread.assert_called_once()

    def test_start_passes_categories_without_max_argument(self) -> None:
        app = _make_app()

        with patch("app.threading.Thread") as thread:
            app._start(dry_run=True)

        argv, stop_event, operation_id = thread.call_args.kwargs["args"]
        self.assertNotIn("--max", argv)
        self.assertNotIn("max_items", argv)
        self.assertNotIn("--categories", argv)
        self.assertIn("--dry-run", argv)
        self.assertIn("--phase", argv)
        self.assertEqual(argv[argv.index("--phase") + 1], "all")
        self.assertIsInstance(stop_event, threading.Event)
        self.assertEqual(operation_id, app.operation_id)

    def test_execute_uses_gui_batch_limit(self) -> None:
        app = _make_app()

        with (
            patch("app.messagebox.askyesno", return_value=True),
            patch("app.threading.Thread") as thread,
        ):
            app._start(dry_run=False)

        argv, _stop_event, _operation_id = thread.call_args.kwargs["args"]
        self.assertIn("--execute", argv)
        self.assertIn("--phase", argv)
        self.assertEqual(argv[argv.index("--phase") + 1], "all")
        self.assertEqual(argv[argv.index("--max") + 1], "1000")

    def test_start_resets_previous_run_stats(self) -> None:
        app = _make_app()
        app.processed_var.set("9")
        app.audit_total_var.set("4")
        app.uplist_success_var.set("3")
        app.current_title_var.set("上一轮商品")

        with patch("app.threading.Thread"):
            app._start(dry_run=True)

        self.assertEqual(app.processed_var.get(), "0")
        self.assertEqual(app.audit_total_var.get(), "0")
        self.assertEqual(app.uplist_success_var.get(), "0")
        self.assertEqual(app.current_title_var.get(), "等待任务")


class RuntimeStateTests(unittest.TestCase):
    def test_request_stop_sets_threading_event(self) -> None:
        app = _make_app()
        app.running = True
        app.stop_event = threading.Event()

        app._request_stop()

        self.assertTrue(app.stop_event.is_set())
        self.assertEqual(app.status_var.get(), "停止请求已发送，将在当前动作完成后停止")
        self.assertEqual(app.stop_button.state, "disabled")

    def test_busy_state_disables_stop_when_operation_is_not_cancellable(self) -> None:
        app = _make_app()

        app._set_running(True, "检测连接中")

        self.assertEqual(app.operation_id, 1)
        self.assertEqual(app.scan_button.state, "disabled")
        self.assertEqual(app.run_button.state, "disabled")
        self.assertEqual(app.browser_start_button.state, "disabled")
        self.assertEqual(app.browser_check_button.state, "disabled")
        self.assertEqual(app.stop_button.state, "disabled")

    def test_cancellable_running_state_enables_stop_and_idle_disables_it(self) -> None:
        app = _make_app()

        app._set_running(True, "运行中", cancellable=True)
        self.assertEqual(app.stop_button.state, "normal")

        app._set_running(False, "就绪")
        self.assertEqual(app.scan_button.state, "normal")
        self.assertEqual(app.run_button.state, "normal")
        self.assertEqual(app.stop_button.state, "disabled")

    def test_check_connection_starts_non_cancellable_operation(self) -> None:
        app = _make_app()

        with patch("app.threading.Thread") as thread:
            app._check_connection()

        self.assertTrue(app.running)
        self.assertEqual(app.stop_button.state, "disabled")
        self.assertEqual(thread.call_args.kwargs["args"], (app.cdp_var.get(), 1))

    def test_start_browser_starts_non_cancellable_operation(self) -> None:
        app = _make_app()

        with patch("app.threading.Thread") as thread:
            app._start_browser()

        self.assertTrue(app.running)
        self.assertEqual(app.stop_button.state, "disabled")
        self.assertEqual(thread.call_args.kwargs["args"], (app.cdp_var.get(), 1))

    def test_run_event_updates_page_item_stage_and_summary(self) -> None:
        app = _make_app()
        app.running = True
        summary = RunSummary(
            processed=9,
            done=5,
            skipped=2,
            blocked=1,
            failed=1,
            need_human=1,
            actionable_total=98,
            status=RunStatus.PROCESSING_ITEM,
        )
        event = RunEvent(
            kind="item_finished",
            status=RunStatus.PROCESSING_ITEM,
            page=3,
            total_pages=8,
            row_key="row-17",
            title="测试商品",
            stage="done",
            message="上架成功",
            summary=summary,
        )

        app._handle_run_event(event)

        self.assertEqual(app.page_var.get(), "3")
        self.assertEqual(app.total_pages_var.get(), "8")
        self.assertEqual(app.current_title_var.get(), "测试商品")
        self.assertEqual(app.row_key_var.get(), "row-17")
        self.assertEqual(app.stage_var.get(), "完成")
        self.assertEqual(app.processed_var.get(), "9")
        self.assertEqual(app.done_var.get(), "5")
        self.assertEqual(app.skipped_var.get(), "3")
        self.assertEqual(app.failed_var.get(), "1")
        self.assertEqual(app.candidates_var.get(), "98")

    def test_recovery_event_keeps_task_running(self) -> None:
        app = _make_app()
        app.running = True

        app._handle_run_event(
            RunEvent(
                kind="page_recovery",
                status=RunStatus.RECOVERING_PAGE,
                page=2,
                stage="recovering_page",
                message="页面暂时不可用",
            )
        )

        self.assertTrue(app.running)
        self.assertEqual(app.status_var.get(), "页面恢复中：页面暂时不可用")

    def test_waiting_human_shows_exact_message(self) -> None:
        app = _make_app()
        app.running = True
        event = RunEvent(
            kind="waiting_human",
            status=RunStatus.WAITING_HUMAN,
            title="待确认商品",
            message="详情页出现未知必填项：批准文号",
        )

        with patch("app.messagebox.showwarning") as warning:
            app._handle_run_event(event)

        warning.assert_called_once_with(
            "需要人工介入", "详情页出现未知必填项：批准文号"
        )
        self.assertEqual(
            app.status_var.get(), "等待人工介入：详情页出现未知必填项：批准文号"
        )

    def test_done_after_waiting_human_does_not_replace_precise_status(self) -> None:
        app = _make_app()
        app.running = True
        app.status_var.set("等待人工介入：精确原因")
        app._final_status = RunStatus.WAITING_HUMAN

        with patch("app.messagebox.showwarning") as warning:
            app._handle_worker_done(2)

        warning.assert_not_called()
        self.assertFalse(app.running)
        self.assertEqual(app.status_var.get(), "等待人工介入：精确原因")

    def test_completed_event_and_worker_done_keep_completed_status(self) -> None:
        app = _make_app()
        app.running = True
        event = RunEvent(
            kind="completed",
            status=RunStatus.COMPLETED,
            page=4,
            total_pages=4,
            message="全部分页处理完成",
        )

        app._handle_run_event(event)
        app._handle_worker_done(0)

        self.assertFalse(app.running)
        self.assertEqual(app._final_status, RunStatus.COMPLETED)
        self.assertEqual(app.status_var.get(), "全部分页处理完成")

    def test_stopped_event_and_worker_done_keep_stopped_status(self) -> None:
        app = _make_app()
        app.running = True
        event = RunEvent(
            kind="stopped",
            status=RunStatus.STOPPED,
            page=2,
            total_pages=5,
            message="收到停止请求",
        )

        app._handle_run_event(event)
        app._handle_worker_done(0)

        self.assertFalse(app.running)
        self.assertEqual(app._final_status, RunStatus.STOPPED)
        self.assertEqual(app.status_var.get(), "已安全停止")

    def test_run_worker_passes_stop_event_and_event_callback_to_amain(self) -> None:
        app = _make_app()
        app.messages = queue.Queue()
        app.operation_id = 7
        stop_event = threading.Event()
        run_event = RunEvent(kind="page_scan", status=RunStatus.SCANNING_PAGE)

        async def fake_amain(argv, *, stop_event, on_event, on_log):
            self.assertEqual(argv, ["--dry-run"])
            self.assertIs(stop_event, expected_stop_event)
            on_log("连接 CDP: 测试地址")
            on_event(run_event)
            return 0

        expected_stop_event = stop_event
        with patch("app.amain", new=fake_amain):
            app._run_worker(["--dry-run"], stop_event, 7)

        self.assertEqual(app.messages.get_nowait(), ("log", 7, "连接 CDP: 测试地址\n"))
        self.assertEqual(app.messages.get_nowait(), ("event", 7, run_event))
        self.assertEqual(app.messages.get_nowait(), ("done", 7, (0, "")))

    def test_run_worker_does_not_redirect_process_streams(self) -> None:
        app = _make_app()
        app.messages = queue.Queue()
        stop_event = threading.Event()

        with (
            patch("app.amain", new=AsyncMock(return_value=0)) as amain,
            patch("app.contextlib.redirect_stdout") as redirect_stdout,
            patch("app.contextlib.redirect_stderr") as redirect_stderr,
        ):
            app._run_worker(["--dry-run"], stop_event, 5)

        redirect_stdout.assert_not_called()
        redirect_stderr.assert_not_called()
        self.assertTrue(callable(amain.await_args.kwargs["on_log"]))
        self.assertEqual(app.messages.get_nowait(), ("done", 5, (0, "")))

    def test_drain_messages_routes_event_then_schedules_next_drain(self) -> None:
        app = _make_app()
        app.messages = queue.Queue()
        app.root = _Root()
        event = RunEvent(kind="page_scan", status=RunStatus.SCANNING_PAGE)
        received = []
        app.operation_id = 3
        app._handle_run_event = received.append
        app.messages.put(("event", 3, event))

        app._drain_messages()

        self.assertEqual(received, [event])
        self.assertEqual(len(app.root.after_calls), 1)
        delay, callback = app.root.after_calls[0]
        self.assertEqual(delay, 50)
        self.assertEqual(callback, app._drain_messages)

    def test_log_messages_are_flushed_before_following_event(self) -> None:
        app = _make_app()
        app.messages = queue.Queue()
        app.root = _Root()
        app.operation_id = 6
        visible = []
        app._append_log = visible.append
        event = RunEvent(
            kind="page_recovery",
            status=RunStatus.RECOVERING_PAGE,
            message="处理事件",
        )
        original_handle = app._handle_run_event

        def handle(run_event):
            visible.append(f"事件:{run_event.message}")
            original_handle(run_event)

        app._handle_run_event = handle
        app.messages.put(("log", 6, "连接日志\n"))
        app.messages.put(("event", 6, event))

        app._drain_messages()

        self.assertEqual(visible[:2], ["连接日志\n", "事件:处理事件"])

    def test_stale_browser_done_does_not_unlock_new_operation(self) -> None:
        app = _make_app()
        app.messages = queue.Queue()
        app.root = _Root()
        app.operation_id = 2
        app.running = True
        app.status_var.set("新任务运行中")
        app.messages.put(("browser_done", 1, "旧任务完成"))

        app._drain_messages()

        self.assertTrue(app.running)
        self.assertEqual(app.status_var.get(), "新任务运行中")

    def test_stale_done_error_does_not_replace_new_operation(self) -> None:
        app = _make_app()
        app.messages = queue.Queue()
        app.root = _Root()
        app.operation_id = 9
        app.running = True
        app.status_var.set("新任务运行中")
        app.messages.put(("done", 8, (1, "旧任务精确错误")))

        with patch("app.messagebox.showwarning") as warning:
            app._drain_messages()

        warning.assert_not_called()
        self.assertTrue(app.running)
        self.assertEqual(app.status_var.get(), "新任务运行中")

    def test_connection_worker_exception_always_unlocks_current_operation(self) -> None:
        app = _make_app()
        app.messages = queue.Queue()

        with patch("app.probe_cdp", side_effect=RuntimeError("探测失败")):
            app._check_connection_worker("http://127.0.0.1:9222", 4)

        connection_message = app.messages.get_nowait()
        self.assertEqual(connection_message[:2], ("connection", 4))
        self.assertEqual(connection_message[2][1], "#FF6B6B")
        kind, operation_id, message = app.messages.get_nowait()
        self.assertEqual((kind, operation_id), ("browser_done", 4))
        self.assertTrue(message)

    def test_worker_error_is_carried_in_done_payload(self) -> None:
        app = _make_app()
        app.messages = queue.Queue()
        stop_event = threading.Event()

        async def failing_amain(*_args, **_kwargs):
            raise RuntimeError("当前任务失败")

        with patch("app.amain", new=failing_amain):
            app._run_worker(["--dry-run"], stop_event, 12)

        self.assertEqual(
            app.messages.get_nowait(),
            ("done", 12, (1, "RuntimeError: 当前任务失败")),
        )

    def test_drain_processes_at_most_batch_limit_and_schedules_again(self) -> None:
        app = _make_app()
        app.messages = queue.Queue()
        app.root = _Root()
        app.operation_id = 1
        received = []
        app._handle_run_event = received.append
        event = RunEvent(kind="page_scan", status=RunStatus.SCANNING_PAGE)
        for _ in range(205):
            app.messages.put(("event", 1, event))

        app._drain_messages()

        self.assertEqual(len(received), 200)
        self.assertEqual(app.messages.qsize(), 5)
        self.assertEqual(len(app.root.after_calls), 1)

    def test_append_log_trims_lines_beyond_limit(self) -> None:
        app = _make_app()
        app.log = _FakeLog([f"旧日志{i}" for i in range(5000)])
        app._append_log = AutoListerApp._append_log.__get__(app)

        app._append_log("新日志\n")

        self.assertEqual(len(app.log.lines), 5000)
        self.assertEqual(app.log.deleted, [("1.0", "2.0")])
        self.assertEqual(app.log.inserted, ["新日志\n"])

    def test_append_log_trims_long_single_line_by_character_limit(self) -> None:
        app = _make_app()
        app.log = _FakeLog([])
        app._append_log = AutoListerApp._append_log.__get__(app)

        app._append_log("超" * 500_001)

        self.assertTrue(app.log.deleted)
        self.assertLessEqual(len("".join(app.log.lines)), 500_000)


class RealTkLayoutTests(unittest.TestCase):
    def test_960_by_650_keeps_log_and_stop_button_visible(self) -> None:
        root = tk.Tk()
        try:
            app = AutoListerApp(root)
            # 停止按钮位于单账号页签，显式选中后验证该页签的窄窗口布局。
            app.notebook.select(app.stop_button.master.master.master)
            root.geometry("960x650+0+0")
            root.update_idletasks()
            root.update()

            # 总览页承载日志。
            app.notebook.select(app.notebook.tabs()[0])
            root.update_idletasks()
            root.update()
            self.assertGreater(app.log.winfo_width(), 500)
            self.assertGreaterEqual(app.log.winfo_height(), 100)

            # 单账号页承载安全停止按钮。
            app.notebook.select(app.stop_button.master.master.master)
            root.update_idletasks()
            root.update()
            self.assertGreater(app.stop_button.winfo_width(), 50)
            self.assertGreater(app.stop_button.winfo_height(), 10)
            self.assertEqual(app.stop_button.winfo_ismapped(), 1)
        finally:
            root.destroy()


class MainEventBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_amain_passes_external_stop_event_and_callback_unchanged(
        self,
    ) -> None:
        summary = RunSummary(
            status=RunStatus.COMPLETED,
            stop_reason="全部分页处理完成",
        )
        playwright = AsyncMock()
        page = AsyncMock()
        stop_event = threading.Event()
        events = []
        on_event = events.append

        with (
            patch(
                "main.attach_browser",
                new=AsyncMock(return_value=(playwright, object())),
            ),
            patch("main.find_merchant_page", new=AsyncMock(return_value=page)),
            patch(
                "main.product_list.assert_authenticated_ready",
                new=AsyncMock(),
            ),
            patch(
                "main.run_audit_rejected",
                new=AsyncMock(return_value=RunSummary(status=RunStatus.COMPLETED)),
            ) as run_audit,
            patch(
                "main.run_all_pages", new=AsyncMock(return_value=summary)
            ) as run_all_pages,
        ):
            exit_code = await main.amain(
                ["--dry-run", "--phase", "audit"],
                stop_event=stop_event,
                on_event=on_event,
            )

        self.assertEqual(exit_code, 0)
        run_all_pages.assert_not_awaited()
        self.assertIs(run_audit.await_args.kwargs["stop_event"], stop_event)
        self.assertIs(run_audit.await_args.kwargs["on_event"], on_event)

    async def test_downlist_only_phase_skips_audit_and_scans(self) -> None:
        down_summary = RunSummary(status=RunStatus.COMPLETED, stop_reason="只读扫描完成")
        with (
            patch("main.attach_browser", new=AsyncMock(return_value=(AsyncMock(), object()))),
            patch("main.find_merchant_page", new=AsyncMock(return_value=AsyncMock())),
            patch("main.product_list.assert_authenticated_ready", new=AsyncMock()),
            patch("main.product_list.ensure_down_list", new=AsyncMock()),
            patch("main.run_audit_rejected", new=AsyncMock()) as run_audit,
            patch("main.run_all_pages", new=AsyncMock(return_value=down_summary)) as run_all,
        ):
            code = await main.amain(["--dry-run", "--phase", "downlist"])

        self.assertEqual(code, 0)
        run_audit.assert_not_awaited()
        run_all.assert_awaited_once()
        self.assertTrue(run_all.await_args.kwargs["dry_run"])

    async def test_downlist_execute_skips_historically_handled_rows(self) -> None:
        down_summary = RunSummary(status=RunStatus.COMPLETED, stop_reason="完成")
        with (
            patch("main.attach_browser", new=AsyncMock(return_value=(AsyncMock(), object()))),
            patch("main.find_merchant_page", new=AsyncMock(return_value=AsyncMock())),
            patch("main.product_list.assert_authenticated_ready", new=AsyncMock()),
            patch("main.product_list.ensure_down_list", new=AsyncMock()),
            patch("main.handled_row_keys", return_value={"old-1"}) as handled,
            patch("main.run_all_pages", new=AsyncMock(return_value=down_summary)) as run_all,
        ):
            code = await main.amain(
                ["--execute", "--max", "6", "--phase", "downlist"]
            )

        self.assertEqual(code, 0)
        handled.assert_called_once_with("downlist")
        self.assertEqual(run_all.await_args.kwargs["skip_row_keys"], {"old-1"})

    async def test_downlist_retry_handled_processes_history_again(self) -> None:
        down_summary = RunSummary(status=RunStatus.COMPLETED, stop_reason="完成")
        with (
            patch("main.attach_browser", new=AsyncMock(return_value=(AsyncMock(), object()))),
            patch("main.find_merchant_page", new=AsyncMock(return_value=AsyncMock())),
            patch("main.product_list.assert_authenticated_ready", new=AsyncMock()),
            patch("main.product_list.ensure_down_list", new=AsyncMock()),
            patch("main.handled_row_keys", return_value={"old-1"}) as handled,
            patch("main.run_all_pages", new=AsyncMock(return_value=down_summary)) as run_all,
        ):
            code = await main.amain(
                [
                    "--execute",
                    "--max",
                    "6",
                    "--phase",
                    "downlist",
                    "--retry-handled",
                ]
            )

        self.assertEqual(code, 0)
        handled.assert_not_called()
        self.assertEqual(run_all.await_args.kwargs["skip_row_keys"], set())

    async def test_amain_logs_unfinished_audit_items_before_downlist(self) -> None:
        audit_summary = RunSummary(
            status=RunStatus.COMPLETED,
            processed=2,
            audit_total=2,
            audit_manual=2,
            stop_reason="目标驳回商品处理完成",
        )
        audit_summary.results = [
            ProcessResult(
                "甲品牌红糖姜枣茶",
                Outcome.NEED_HUMAN,
                message="缺少是否保健品、最小包装单位、包装单位",
                extra={
                    "row_key": "10000000001",
                    "phase": "audit_rejected",
                    "stage": "audit_blocking_after_rewrite",
                },
            ),
            ProcessResult(
                "甲品牌老红糖块",
                Outcome.NEED_HUMAN,
                message="缺少是否保健品、最小包装单位、包装单位",
                extra={
                    "row_key": "10000000002",
                    "phase": "audit_rejected",
                    "stage": "audit_blocking_after_rewrite",
                },
            ),
        ]
        down_summary = RunSummary(status=RunStatus.COMPLETED, stop_reason="完成")
        logs = []
        with (
            patch("main.attach_browser", new=AsyncMock(return_value=(AsyncMock(), object()))),
            patch("main.find_merchant_page", new=AsyncMock(return_value=AsyncMock())),
            patch("main.product_list.assert_authenticated_ready", new=AsyncMock()),
            patch("main.product_list.ensure_down_list", new=AsyncMock()),
            patch("main.run_audit_rejected", new=AsyncMock(return_value=audit_summary)),
            patch("main.run_all_pages", new=AsyncMock(return_value=down_summary)) as run_all,
        ):
            code = await main.amain(
                ["--execute", "--max", "3"],
                on_log=logs.append,
            )

        self.assertEqual(code, 0)
        run_all.assert_awaited_once()
        self.assertTrue(any(
            "审核未完成" in line
            and "SPUID=10000000001" in line
            and "甲品牌红糖姜枣茶" in line
            for line in logs
        ))
        self.assertTrue(any("SPUID=10000000002" in line for line in logs))

    async def test_amain_reports_connection_attachment_and_summary_to_log_callback(
        self,
    ) -> None:
        summary = RunSummary(status=RunStatus.COMPLETED, stop_reason="全部分页处理完成")
        playwright = AsyncMock()
        page = AsyncMock()
        page.title.return_value = "商家后台"
        page.url = "https://merchant.example/list"
        logs = []

        with (
            patch(
                "main.attach_browser",
                new=AsyncMock(return_value=(playwright, object())),
            ),
            patch("main.find_merchant_page", new=AsyncMock(return_value=page)),
            patch(
                "main.product_list.assert_authenticated_ready",
                new=AsyncMock(),
            ),
            patch(
                "main.run_audit_rejected",
                new=AsyncMock(return_value=RunSummary(status=RunStatus.COMPLETED)),
            ),
            patch("main.run_all_pages", new=AsyncMock(return_value=summary)),
        ):
            await main.amain(
                ["--dry-run", "--categories", "日用百货(药) > 日用品 > 生活日用"],
                on_log=logs.append,
            )

        self.assertEqual(logs[0], "连接 CDP: http://127.0.0.1:9222")
        self.assertIn("已附着标签: title='商家后台'", logs[1])
        self.assertTrue(any("摘要: 已处理=0" in line for line in logs))

    async def test_cleanup_failure_after_success_is_logged_and_keeps_success(
        self,
    ) -> None:
        summary = RunSummary(status=RunStatus.COMPLETED, stop_reason="全部分页处理完成")
        playwright = AsyncMock()
        playwright.stop.side_effect = RuntimeError("清理失败")
        page = AsyncMock()
        logs = []

        with (
            patch(
                "main.attach_browser",
                new=AsyncMock(return_value=(playwright, object())),
            ),
            patch("main.find_merchant_page", new=AsyncMock(return_value=page)),
            patch(
                "main.product_list.assert_authenticated_ready",
                new=AsyncMock(),
            ),
            patch(
                "main.run_audit_rejected",
                new=AsyncMock(return_value=RunSummary(status=RunStatus.COMPLETED)),
            ),
            patch("main.run_all_pages", new=AsyncMock(return_value=summary)),
        ):
            exit_code = await main.amain(
                ["--dry-run", "--categories", "日用百货(药) > 日用品 > 生活日用"],
                on_log=logs.append,
            )

        self.assertEqual(exit_code, 0)
        self.assertIn("停止 Playwright 驱动失败: 清理失败", logs[-1])

    async def test_cleanup_failure_does_not_replace_primary_error(self) -> None:
        playwright = AsyncMock()
        playwright.stop.side_effect = RuntimeError("清理失败")
        logs = []

        with (
            patch(
                "main.attach_browser",
                new=AsyncMock(return_value=(playwright, object())),
            ),
            patch(
                "main.find_merchant_page",
                new=AsyncMock(side_effect=ValueError("主流程失败")),
            ),
        ):
            with self.assertRaisesRegex(ValueError, "主流程失败"):
                await main.amain(
                    ["--dry-run", "--categories", "日用百货(药) > 日用品 > 生活日用"],
                    on_log=logs.append,
                )

        self.assertIn("停止 Playwright 驱动失败: 清理失败", logs[-1])


if __name__ == "__main__":
    unittest.main()
