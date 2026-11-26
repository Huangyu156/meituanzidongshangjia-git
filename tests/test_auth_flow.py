"""登录、验证和账号切换回归测试。"""

import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from _playwright_stub import install_playwright_stub

install_playwright_stub()

from meituan_lister.accounts import AccountConfig, AccountsConfig, CredentialSettings, PolicyConfig
from meituan_lister.pages import selectors as S
from meituan_lister.pages.product_list import detect_access_state, logout_account, wait_for_access_state
from meituan_lister.pages.slider import slide_with_human_fallback


class _Locator:
    def __init__(self, *, count=0, visible=False):
        self._count = count
        self._visible = visible
        self.first = self

    async def count(self):
        return self._count

    async def is_visible(self, **_kwargs):
        return self._visible


class AccessStateTests(unittest.IsolatedAsyncioTestCase):
    async def test_detects_login_form_without_login_text(self):
        page = MagicMock()
        page.url = "https://waimaie.meituan.com/new_fe/login_gw#/login"
        page.locator.side_effect = lambda selector: {
            S.LOGIN_ACCOUNT_INPUT: _Locator(count=1, visible=True),
            S.LOGIN_PASSWORD_INPUT: _Locator(count=1, visible=True),
            S.SLIDER_CONTAINER: _Locator(count=0),
        }.get(selector, _Locator())
        page.get_by_text.return_value = _Locator()

        self.assertEqual(await detect_access_state(page), "login_required")

    async def test_business_route_ignores_generic_security_text_when_no_visible_challenge(self):
        page = MagicMock()
        page.url = "https://yiyao.meituan.com/main/frame#/page/product/list/single"
        page.locator.return_value = _Locator()
        page.get_by_text.return_value = _Locator(count=1, visible=True)

        self.assertEqual(await detect_access_state(page), "authenticated")

    async def test_tiny_visible_announcement_is_not_treated_as_slider(self):
        class TinyVisibleLocator(_Locator):
            def nth(self, _index):
                return self

            async def bounding_box(self):
                return {"x": 0, "y": 0, "width": 1, "height": 1}

        page = MagicMock()
        page.url = "https://yiyao.meituan.com/main/frame#/page/product/list/single"
        page.locator.side_effect = lambda selector: (
            TinyVisibleLocator(count=1, visible=True)
            if selector == S.SLIDER_CONTAINER
            else _Locator()
        )
        page.get_by_text.return_value = _Locator()

        self.assertEqual(await detect_access_state(page), "authenticated")

    async def test_unknown_page_is_not_treated_as_authenticated(self):
        page = MagicMock()
        page.url = "https://example.invalid/unknown"
        page.locator.return_value = _Locator()
        page.get_by_text.return_value = _Locator()

        self.assertEqual(await detect_access_state(page), "unknown")


class AccessStateWaitTests(unittest.IsolatedAsyncioTestCase):
    async def test_waits_through_initial_navigation_unknown_state(self):
        page = MagicMock()
        page.wait_for_timeout = AsyncMock()
        with patch(
            "meituan_lister.pages.product_list.detect_access_state",
            new=AsyncMock(side_effect=["unknown", "unknown", "login_required"]),
        ):
            result = await wait_for_access_state(page, timeout_seconds=2)
        self.assertEqual(result, "login_required")
        self.assertEqual(page.wait_for_timeout.await_count, 2)


class CredentialBindingTests(unittest.IsolatedAsyncioTestCase):
    async def test_batch_autofill_does_not_fallback_to_global_credentials(self):
        from meituan_lister import batch

        account = AccountConfig(
            id="account-2",
            name="门店二",
            credential=CredentialSettings(mode="autofill"),
        )
        page = AsyncMock()
        with (
            patch("meituan_lister.batch.product_list.detect_access_state", new=AsyncMock(return_value="login_required")),
            patch("meituan_lister.batch.load_credentials", return_value=None) as load,
            patch("meituan_lister.batch.login_dual", new=AsyncMock()) as login,
        ):
            with self.assertRaises(batch.ManualAccessRequiredError):
                await batch._ensure_authenticated(page, account, None)

        load.assert_called_once_with(
            path=Path.home() / "AppData" / "Local" / "MeituanAutoLister" / "credentials-account-2.json"
        )
        login.assert_not_awaited()


class SliderResultTests(unittest.IsolatedAsyncioTestCase):
    async def test_slider_disappearance_is_not_success_without_success_probe(self):
        page = MagicMock()
        success_probe = AsyncMock(return_value=False)
        with (
            patch("meituan_lister.pages.slider.detect_slider", new=AsyncMock(return_value=False)),
        ):
            result = await slide_with_human_fallback(
                page,
                max_retries=1,
                wait_for_human_seconds=0,
                success_probe=success_probe,
            )

        self.assertEqual(result, "manual")
        success_probe.assert_awaited_once()


class LogoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_logout_handles_confirmation_before_final_state_check(self):
        page = MagicMock()
        page.wait_for_timeout = AsyncMock()
        page.context.clear_cookies = AsyncMock()
        page.goto = AsyncMock()

        opener = _Locator(count=1, visible=True)
        opener.click = AsyncMock()
        menu = _Locator(count=1, visible=True)
        logout_item = _Locator(count=1, visible=True)
        logout_item.click = AsyncMock()
        confirm = _Locator(count=1, visible=True)
        confirm.click = AsyncMock()

        def locator(selector):
            if "acctinfo-dropmenu-container" in selector:
                return menu
            if "acctinfo-container" in selector or "ai-avatar" in selector:
                return opener
            if "role='dialog'" in selector or "ȷ���˳�" in selector:
                return confirm
            if "btn-logout" in selector or "�˳�" in selector:
                return logout_item
            return _Locator()

        page.locator.side_effect = locator
        with patch(
            "meituan_lister.pages.product_list.detect_access_state",
            new=AsyncMock(side_effect=["authenticated", "login_required"]),
        ):
            result = await logout_account(page)

        self.assertTrue(result)
        confirm.click.assert_awaited_once()


class BatchSkipTests(unittest.IsolatedAsyncioTestCase):
    async def test_account_failure_is_skipped_and_next_account_runs(self):
        from meituan_lister import batch

        accounts = (
            AccountConfig(id="a", name="A"),
            AccountConfig(id="b", name="B"),
        )
        first = batch.AccountOutcome(
            account=accounts[0],
            failure_type="SLIDER_FAILED",
            slider_failed=True,
            message="slider failed",
        )
        second = batch.AccountOutcome(account=accounts[1])
        calls = []

        async def fake_account(account, **_kwargs):
            calls.append(account.id)
            return first if account.id == "a" else second

        config = AccountsConfig(
            accounts=accounts,
            policy=PolicyConfig(
                on_login_failure="skip",
                on_manual_block="skip",
                on_slider_failure="skip",
                between_accounts_delay_seconds=0,
            ),
        )
        with (
            patch("meituan_lister.batch._run_account_once", new=fake_account),
            patch("meituan_lister.batch._warn_shared_profiles"),
        ):
            result = await batch._run_batch_async(config, dry_run=True, on_event=None, stop_event=None)

        self.assertEqual(calls, ["a", "b"])
        self.assertEqual(result.status, batch.RunStatus.COMPLETED)


if __name__ == "__main__":
    unittest.main()
