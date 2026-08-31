"""浏览器启动器测试。"""

import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import app
from meituan_lister.browser.launcher import (
    build_chrome_args,
    classify_cdp_response,
    ensure_chrome,
    profile_dir,
    open_product_list,
)


class LauncherTests(unittest.TestCase):
    def test_profile_dir_uses_local_app_data(self):
        self.assertEqual(
            profile_dir(r"C:\Users\A"),
            Path(r"C:\Users\A\MeituanAutoLister\ChromeProfile"),
        )

    def test_build_chrome_args_contains_cdp_profile_and_product_list(self):
        args = build_chrome_args(Path(r"C:\Chrome"), "http://127.0.0.1:9222")
        self.assertIn("--remote-debugging-port=9222", args)
        custom = build_chrome_args(Path(r"C:\\Chrome"), "http://127.0.0.1:9333")
        self.assertIn("--remote-debugging-port=9333", custom)
        self.assertIn("--user-data-dir=C:\\Chrome", args)
        self.assertIn("--profile-directory=Default", args)
        self.assertTrue(args[-1].startswith("https://yiyao.meituan.com/main/frame#"))

    def test_classify_cdp_response_rejects_non_chrome(self):
        self.assertEqual(classify_cdp_response({"Browser": "Firefox/1"}), "foreign")
        self.assertEqual(classify_cdp_response({"Browser": "Chrome/150"}), "chrome")

    def test_foreign_port_is_not_taken_over(self):
        with (
            patch(
                "meituan_lister.browser.launcher.probe_cdp",
                return_value={"Browser": "Firefox/1"},
            ),
            patch("meituan_lister.browser.launcher.subprocess.Popen") as popen,
        ):
            result = ensure_chrome(timeout_seconds=0)
        self.assertFalse(result.ok)
        popen.assert_not_called()

    def test_running_chrome_is_reused(self):
        with (
            patch(
                "meituan_lister.browser.launcher.probe_cdp",
                return_value={"Browser": "Chrome/150"},
            ),
            patch("meituan_lister.browser.launcher.subprocess.Popen") as popen,
        ):
            result = ensure_chrome()
        self.assertTrue(result.ok)
        self.assertTrue(result.reused)
        popen.assert_not_called()

    def test_app_rejects_invalid_cdp_endpoints(self):
        gui = app.AutoListerApp.__new__(app.AutoListerApp)
        for endpoint in (
            "ftp://127.0.0.1:9222",
            "http:///9222",
            "http://127.0.0.1:not-a-port",
            "http://127.0.0.1:65536",
        ):
            gui.cdp_var = type("Var", (), {"get": lambda self, value=endpoint: value})()
            with patch.object(app.messagebox, "showerror") as showerror:
                self.assertIsNone(gui._get_endpoint())
            showerror.assert_called_once()

    def test_app_browser_worker_recovers_when_ensure_chrome_raises(self):
        import queue

        gui = app.AutoListerApp.__new__(app.AutoListerApp)
        gui.messages = queue.Queue()
        gui.operation_id = 3
        with patch.object(app, "ensure_chrome", side_effect=RuntimeError("测试异常")):
            gui._start_browser_worker("http://127.0.0.1:9222", 3)
        self.assertEqual(
            gui.messages.get_nowait(), ("connection", 3, ("未连接", app.DANGER))
        )
        kind, operation_id, message = gui.messages.get_nowait()
        self.assertEqual((kind, operation_id), ("browser_done", 3))
        self.assertIn("测试异常", message)

    def test_app_browser_worker_reports_manual_access_without_ready_state(self):
        import queue
        from meituan_lister.browser.launcher import LaunchResult

        gui = app.AutoListerApp.__new__(app.AutoListerApp)
        gui.messages = queue.Queue()
        with (
            patch.object(
                app, "ensure_chrome", return_value=LaunchResult(True, "Chrome 已启动")
            ),
            patch.object(
                app,
                "open_product_list",
                new=AsyncMock(return_value=LaunchResult(False, "请人工完成登录")),
            ),
        ):
            gui._start_browser_worker("http://127.0.0.1:9222", 3)

        self.assertEqual(
            gui.messages.get_nowait(),
            ("connection", 3, ("已启动，需登录", app.MEITUAN)),
        )
        kind, op, message = gui.messages.get_nowait()
        self.assertEqual((kind, op), ("browser_done", 3))
        self.assertIn("请人工完成登录", message)


if __name__ == "__main__":
    unittest.main()
