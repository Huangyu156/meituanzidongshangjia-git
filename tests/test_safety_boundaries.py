"""安全边界回归测试。"""

import unittest
from unittest.mock import AsyncMock

from _playwright_stub import install_playwright_stub

install_playwright_stub()

from main import build_parser
from meituan_lister.browser.cdp import find_merchant_page
from meituan_lister.domain.models import ListRow
from meituan_lister.domain.rules import Outcome, ProductStatus
from meituan_lister.flow.list_one import process_one


class FakePage:
    def __init__(self, title: str, url: str) -> None:
        self._title = title
        self.url = url
        self.brought_to_front = False

    async def title(self) -> str:
        return self._title

    async def bring_to_front(self) -> None:
        self.brought_to_front = True


class FakeContext:
    def __init__(self, pages: list[FakePage]) -> None:
        self.pages = pages


class FakeBrowser:
    def __init__(self, pages: list[FakePage]) -> None:
        self.contexts = [FakeContext(pages)]


class SafetyBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_process_one_skips_reviewing_row_without_clicking(self) -> None:
        page = AsyncMock()
        row = ListRow("审核中商品", ProductStatus.IN_REVIEW, True)

        result = await process_one(page, row)

        self.assertEqual(result.outcome, Outcome.SKIP)
        page.assert_not_awaited()

    async def test_merchant_page_does_not_fallback_to_unrelated_single_tab(
        self,
    ) -> None:
        page = FakePage("无关页面", "https://example.com")

        with self.assertRaises(RuntimeError):
            await find_merchant_page(FakeBrowser([page]))

        self.assertFalse(page.brought_to_front)

    def test_max_argument_accepts_positive_integer(self) -> None:
        parser = build_parser()

        args = parser.parse_args(["--max", "50"])

        self.assertEqual(args.max, 50)


if __name__ == "__main__":
    unittest.main()
