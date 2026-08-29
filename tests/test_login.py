"""保守登录辅助测试。"""

import unittest
from unittest.mock import AsyncMock, patch

from meituan_lister.pages.login import ManualAccessRequiredError, login_with_credentials


class LoginTests(unittest.IsolatedAsyncioTestCase):
    async def test_skips_when_access_is_already_ready(self):
        page = object()
        with patch(
            "meituan_lister.pages.login.detect_access_state",
            new=AsyncMock(return_value="ready"),
        ):
            await login_with_credentials(page, "account", "password")

    async def test_refuses_when_verification_is_present(self):
        page = object()
        with patch(
            "meituan_lister.pages.login.detect_access_state",
            new=AsyncMock(return_value="verification_required"),
        ):
            with self.assertRaises(ManualAccessRequiredError):
                await login_with_credentials(page, "account", "password")

    async def test_refreshes_login_page_before_locating_form_controls(self):
        page = AsyncMock()
        account_input = AsyncMock()
        password_input = AsyncMock()
        agreement_checkbox = AsyncMock()
        agreement_checkbox.is_checked.side_effect = (False, True)
        submit_button = AsyncMock()

        async def click_login():
            self.assertEqual(
                agreement_checkbox.check.await_count,
                1,
                "必须勾选隐私协议后才允许提交登录。",
            )

        submit_button.click.side_effect = click_login

        async def unique_visible(_page, _selector, name):
            self.assertEqual(
                page.reload.await_count,
                1,
                "登录页必须先刷新一次，再查找账号、密码和登录按钮。",
            )
            return {
                "账号输入框": account_input,
                "密码输入框": password_input,
                "隐私协议复选框": agreement_checkbox,
                "登录按钮": submit_button,
            }[name]

        async def unique_existing(_page, _selector, name):
            return agreement_checkbox

        async def access_state(_page):
            return "ready" if submit_button.click.await_count else "login_required"

        with (
            patch(
                "meituan_lister.pages.login.detect_access_state",
                side_effect=access_state,
            ),
            patch(
                "meituan_lister.pages.login._unique_visible",
                side_effect=unique_visible,
            ),
            patch(
                "meituan_lister.pages.login._unique_existing",
                side_effect=unique_existing,
            ),
        ):
            await login_with_credentials(page, "account", "password")

        page.reload.assert_awaited_once_with(wait_until="domcontentloaded")

    async def test_checks_privacy_agreement_before_submitting_login(self):
        page = AsyncMock()
        account_input = AsyncMock()
        password_input = AsyncMock()
        agreement_checkbox = AsyncMock()
        agreement_checkbox.is_checked.side_effect = (False, True)
        submit_button = AsyncMock()

        async def click_login():
            self.assertEqual(
                agreement_checkbox.check.await_count,
                1,
                "必须勾选隐私协议后才允许提交登录。",
            )

        submit_button.click.side_effect = click_login

        async def unique_visible(_page, _selector, name):
            return {
                "账号输入框": account_input,
                "密码输入框": password_input,
                "隐私协议复选框": agreement_checkbox,
                "登录按钮": submit_button,
            }[name]

        async def unique_existing(_page, _selector, name):
            return agreement_checkbox

        async def access_state(_page):
            return "ready" if submit_button.click.await_count else "login_required"

        with (
            patch(
                "meituan_lister.pages.login.detect_access_state",
                side_effect=access_state,
            ),
            patch(
                "meituan_lister.pages.login._unique_visible",
                side_effect=unique_visible,
            ),
            patch(
                "meituan_lister.pages.login._unique_existing",
                side_effect=unique_existing,
            ),
        ):
            await login_with_credentials(page, "account", "password")

        agreement_checkbox.check.assert_awaited_once_with()
        self.assertGreaterEqual(account_input.fill.await_count, 1)
        self.assertGreaterEqual(password_input.fill.await_count, 1)
        self.assertGreaterEqual(agreement_checkbox.check.await_count, 1)
        self.assertEqual(submit_button.click.await_count, 1)
