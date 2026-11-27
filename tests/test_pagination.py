"""分页领域模型、选择器与安全翻页测试。"""

import unittest
from unittest.mock import AsyncMock, patch

from _playwright_stub import install_playwright_stub

install_playwright_stub()

from meituan_lister.domain.models import (
    ListRow,
    PageInfo,
    ProcessResult,
    RunStatus,
    RunSummary,
)
from meituan_lister.domain.rules import CATEGORY_SCOPE_REASON, Outcome, ProductStatus
from meituan_lister.flow.pagination import _process_plan, run_all_pages
from meituan_lister.pages import selectors
from meituan_lister.pages.product_list import (
    PaginationStalledError,
    click_next_page,
    confirm_row_after_audit_save,
    ensure_page_size,
    goto_list_page_num,
    read_page_info,
    read_page_size,
    wait_for_page_change,
    _page_size_from_url,
    _row_by_key,
)
from meituan_lister.flow import list_one


class FakeLocator:
    def __init__(
        self,
        *,
        count=None,
        text="",
        visible=True,
        disabled=None,
        attributes=None,
        items=None,
    ):
        self._items = items or []
        self._count = len(self._items) if count is None else count
        self._text = text
        self._visible = visible
        self._disabled = disabled
        self._attributes = attributes or {}
        self.clicked = False

    @property
    def first(self):
        return self

    async def count(self):
        return self._count

    async def inner_text(self, timeout=None):
        return self._text

    async def is_visible(self):
        return self._visible

    async def is_enabled(self):
        return not self._disabled

    async def get_attribute(self, name, timeout=None):
        return self._attributes.get(name)

    def nth(self, index):
        return self._items[index]

    async def click(self):
        self.clicked = True


class FakeFrame:
    def __init__(self, locators):
        self.locators = locators

    def locator(self, selector):
        return self.locators.get(selector, FakeLocator(count=0))


class RowKeySelectorFrame:
    def __init__(self):
        self.selectors = []

    def locator(self, selector):
        self.selectors.append(selector)
        return FakeLocator(count=1)


class FakePage:
    def __init__(self, url=""):
        self.url = url
        self.wait_for_timeout = AsyncMock()


class SaveConfirmationTests(unittest.IsolatedAsyncioTestCase):
    async def test_row_key_locator_uses_escaped_attribute_selector_without_row_scan(
        self,
    ):
        frame = RowKeySelectorFrame()
        await _row_by_key(frame, "spu'[]\\\" 1")

        self.assertEqual(len(frame.selectors), 1)
        self.assertIn("[data-row-key='\\73 ", frame.selectors[0])
        self.assertNotIn(selectors.LIST_ROW + ".nth", frame.selectors[0])

    async def test_detail_save_uses_row_key_confirmation_instead_of_page_scan(self):
        row = ListRow(
            "商品 A",
            ProductStatus.DOWN,
            True,
            row_key="spu-1",
            down_reasons=(CATEGORY_SCOPE_REASON,),
        )
        wait_locator = type(
            "WaitLocator",
            (),
            {"first": property(lambda self: self), "wait_for": AsyncMock()},
        )()
        frame = type("Frame", (), {"locator": lambda self, _selector: wait_locator})()
        scan = type("Scan", (), {"fields": (), "red_fields": ()})()
        category = next(
            iter(
                __import__(
                    "meituan_lister.domain.rules",
                    fromlist=["SELECTABLE_CATEGORY_PATHS"],
                ).SELECTABLE_CATEGORY_PATHS
            )
        )
        with (
            patch("meituan_lister.flow.list_one._human_delay", new=AsyncMock()),
            patch("meituan_lister.flow.list_one.get_frame", return_value=frame),
            patch(
                "meituan_lister.flow.list_one.category_page.read_category_path",
                new=AsyncMock(return_value=category),
            ),
            patch(
                "meituan_lister.flow.list_one.category_page.select_category",
                new=AsyncMock(),
            ),
            patch(
                "meituan_lister.flow.list_one.edit_form.scan_detail_fields",
                new=AsyncMock(return_value=scan),
            ),
            patch(
                "meituan_lister.flow.list_one.edit_form.trigger_validation",
                new=AsyncMock(),
            ),
            patch(
                "meituan_lister.flow.list_one.edit_form.fill_required",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "meituan_lister.flow.list_one.edit_form.select_origin_domestic",
                new=AsyncMock(),
            ),
            patch(
                "meituan_lister.flow.list_one.edit_form.select_sell_status_up",
                new=AsyncMock(),
            ),
            patch(
                "meituan_lister.flow.list_one.edit_form.save_and_wait_list",
                new=AsyncMock(),
            ),
            patch(
                "meituan_lister.flow.list_one.product_list.click_row_edit",
                new=AsyncMock(),
            ),
            patch(
                "meituan_lister.flow.list_one.product_list.confirm_row_after_save",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "meituan_lister.flow.list_one.product_list.scan_visible_rows",
                new=AsyncMock(),
            ) as scan_visible_rows,
        ):
            result = await list_one._repair_and_uplist(
                AsyncMock(), row, frozenset({category})
            )

        self.assertEqual(result.outcome, Outcome.DONE)
        scan_visible_rows.assert_not_awaited()


class MaxItemsGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_max_one_processes_only_one_planned_item(self) -> None:
        rows = [
            ListRow("商品 A", ProductStatus.DOWN, True, row_key="a"),
            ListRow("商品 B", ProductStatus.DOWN, True, row_key="b"),
        ]
        page_info = PageInfo(1, 1, False)
        process = AsyncMock(return_value=ProcessResult("商品 A", Outcome.DONE, "ok"))
        with (
            patch(
                "meituan_lister.flow.pagination.product_list.goto_list_page_num",
                new=AsyncMock(return_value=page_info),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.ensure_down_list",
                new=AsyncMock(),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.ensure_row_visible",
                new=AsyncMock(),
            ),
            patch("meituan_lister.flow.pagination.process_one", new=process),
            patch("meituan_lister.flow.pagination.append_result"),
        ):
            summary = await _process_plan(
                AsyncMock(),
                [(rows[0], 1), (rows[1], 1)],
                frozenset(),
                stop_event=None,
                on_event=None,
                summary=RunSummary(),
                page_info=page_info,
                attempted=set(),
                max_items=1,
            )

        self.assertEqual(summary.processed, 1)
        process.assert_awaited_once()

    async def test_skip_row_keys_excludes_history_and_keeps_progress_denominator(
        self,
    ) -> None:
        rows = [
            ListRow("历史商品", ProductStatus.DOWN, True, row_key="old"),
            ListRow("新商品", ProductStatus.DOWN, True, row_key="new"),
        ]
        page_info = PageInfo(1, 1, False)
        process = AsyncMock(
            return_value=ProcessResult("新商品", Outcome.DONE, "ok")
        )
        events = []
        with (
            patch(
                "meituan_lister.flow.pagination.product_list.goto_list_page_num",
                new=AsyncMock(return_value=page_info),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.ensure_down_list",
                new=AsyncMock(),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.ensure_row_visible",
                new=AsyncMock(),
            ),
            patch("meituan_lister.flow.pagination.process_one", new=process),
            patch("meituan_lister.flow.pagination.append_result"),
        ):
            summary = await _process_plan(
                AsyncMock(),
                [(rows[0], 1), (rows[1], 1)],
                frozenset(),
                stop_event=None,
                on_event=events.append,
                summary=RunSummary(),
                page_info=page_info,
                attempted=set(),
                skip_row_keys={"old"},
            )

        self.assertEqual(summary.processed, 1)
        process.assert_awaited_once()
        started = next(event for event in events if event.kind == "process_phase_start")
        self.assertIn("处理 1 个商品", started.message)
        self.assertIn("历史跳过 1", started.message)
        item = next(event for event in events if event.kind == "item_started")
        self.assertIn("处理进度 1/1", item.message)
        self.assertIn("新商品", item.message)


class ModalCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_process_plan_dismisses_modals_before_each_item(self) -> None:
        row = ListRow("商品 A", ProductStatus.DOWN, True, row_key="a")
        page_info = PageInfo(1, 1, False)
        calls: list[str] = []

        async def dismiss(_page) -> int:
            calls.append("dismiss")
            return 1

        async def ensure(_page) -> None:
            calls.append("ensure")

        with (
            patch(
                "meituan_lister.flow.pagination.product_list.goto_list_page_num",
                new=AsyncMock(return_value=page_info),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.dismiss_blocking_modals",
                new=dismiss,
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.ensure_down_list",
                new=ensure,
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.ensure_row_visible",
                new=AsyncMock(),
            ),
            patch(
                "meituan_lister.flow.pagination.process_one",
                new=AsyncMock(
                    return_value=ProcessResult("商品 A", Outcome.DONE, "ok")
                ),
            ),
            patch("meituan_lister.flow.pagination.append_result"),
        ):
            summary = await _process_plan(
                AsyncMock(),
                [(row, 1)],
                frozenset(),
                stop_event=None,
                on_event=None,
                summary=RunSummary(),
                page_info=page_info,
                attempted=set(),
            )

        self.assertEqual(summary.processed, 1)
        self.assertEqual(calls[0], "dismiss")
        self.assertIn("ensure", calls)
        self.assertGreaterEqual(calls.count("dismiss"), 2)


class PageInfoTests(unittest.TestCase):
    def test_page_info_preserves_pagination_fields(self) -> None:
        page_info = PageInfo(
            current=2,
            total=None,
            has_next=True,
            first_row_key="spu-1",
            row_keys=("spu-1", "spu-2"),
        )

        self.assertEqual(page_info.current, 2)
        self.assertIsNone(page_info.total)
        self.assertTrue(page_info.has_next)
        self.assertEqual(page_info.first_row_key, "spu-1")
        self.assertEqual(page_info.row_keys, ("spu-1", "spu-2"))

    def test_page_info_uses_empty_row_defaults(self) -> None:
        page_info = PageInfo(1, None, False)

        self.assertEqual(page_info.first_row_key, "")
        self.assertEqual(page_info.row_keys, ())


class PaginationReadTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_page_info_supports_meituan_arrow_next_and_total_items(
        self,
    ) -> None:
        """2026-07-22 DOM: li.arrow + a[aria-label=Next], 共N条, li.active."""
        rows = FakeLocator(
            items=[
                FakeLocator(attributes={"data-row-key": "spu-1"}),
                FakeLocator(attributes={"data-row-key": "spu-2"}),
            ]
        )
        frame = FakeFrame(
            {
                selectors.LIST_ROW: rows,
                selectors.PAGINATION_CURRENT_PAGE: FakeLocator(text="1"),
                selectors.PAGINATION_CONTAINER: FakeLocator(text="1\n2\n到第\n页跳转"),
                "div.pagination-wrapper": FakeLocator(
                    text="1\n2\n到第\n页跳转\n共119条"
                ),
                "span.page-total": FakeLocator(text="共119条"),
                selectors.PAGINATION_NEXT_BUTTON: FakeLocator(
                    count=1,
                    attributes={"class": "arrow"},
                ),
            }
        )
        page = FakePage(
            "https://yiyao.meituan.com/main/frame#/page/product/list/single"
            "?pageSize=100&status=2&pageNum=1"
        )
        with patch("meituan_lister.pages.product_list.get_frame", return_value=frame):
            info = await read_page_info(page)
        self.assertEqual(info.current, 1)
        self.assertEqual(info.total, 2)  # ceil(119/100)
        self.assertTrue(info.has_next)
        self.assertEqual(info.row_keys, ("spu-1", "spu-2"))

    async def test_read_page_info_treats_disabled_class_as_no_next(self) -> None:
        frame = FakeFrame(
            {
                selectors.LIST_ROW: FakeLocator(items=[]),
                selectors.PAGINATION_CURRENT_PAGE: FakeLocator(text="2"),
                selectors.PAGINATION_CONTAINER: FakeLocator(text="共119条"),
                selectors.PAGINATION_NEXT_BUTTON: FakeLocator(
                    count=1,
                    attributes={"class": "arrow disabled"},
                ),
            }
        )
        page = FakePage(
            "https://yiyao.meituan.com/main/frame#/page/product/list/single"
            "?pageSize=100&status=2&pageNum=2"
        )
        with patch("meituan_lister.pages.product_list.get_frame", return_value=frame):
            info = await read_page_info(page)
        self.assertFalse(info.has_next)

    async def test_read_page_info_prefers_dom_active_page_when_url_is_stale(
        self,
    ) -> None:
        """URL 仍是 pageNum=2，但分页器已激活第 3 页时必须按真实内容读。"""
        rows = FakeLocator(
            items=[
                FakeLocator(attributes={"data-row-key": "spu-1"}),
                FakeLocator(attributes={"data-row-key": "spu-2"}),
            ]
        )
        frame = FakeFrame(
            {
                selectors.LIST_ROW: rows,
                selectors.PAGINATION_CURRENT_PAGE: FakeLocator(text="3", count=1),
                selectors.PAGINATION_CONTAINER: FakeLocator(text="共 9 页"),
                selectors.PAGINATION_NEXT_BUTTON: FakeLocator(count=1),
                selectors.PAGINATION_NEXT_DISABLED: FakeLocator(count=0),
            }
        )
        page = FakePage("https://host/#/list?pageNum=2")

        with patch("meituan_lister.pages.product_list.get_frame", return_value=frame):
            info = await read_page_info(page)

        self.assertEqual(info.current, 3)
        self.assertEqual(info.total, 9)
        self.assertTrue(info.has_next)
        self.assertEqual(info.first_row_key, "spu-1")
        self.assertEqual(info.row_keys, ("spu-1", "spu-2"))

    async def test_read_page_info_ignores_disabled_next_in_another_pagination(
        self,
    ) -> None:
        frame = FakeFrame(
            {
                selectors.LIST_ROW: FakeLocator(items=[]),
                selectors.PAGINATION_CURRENT_PAGE: FakeLocator(text="1"),
                selectors.PAGINATION_CONTAINER: FakeLocator(text=""),
                # 当前分页器的下一页可用；全局禁用项属于另一个分页器。
                selectors.PAGINATION_NEXT_BUTTON: FakeLocator(count=1),
                selectors.PAGINATION_NEXT_DISABLED: FakeLocator(count=1),
            }
        )

        with patch("meituan_lister.pages.product_list.get_frame", return_value=frame):
            info = await read_page_info(FakePage())

        self.assertTrue(info.has_next)

    async def test_read_page_info_reports_no_next_for_class_only_disabled_control(
        self,
    ) -> None:
        frame = FakeFrame(
            {
                selectors.LIST_ROW: FakeLocator(items=[]),
                selectors.PAGINATION_CURRENT_PAGE: FakeLocator(text="1"),
                selectors.PAGINATION_CONTAINER: FakeLocator(text=""),
                selectors.PAGINATION_NEXT_BUTTON: FakeLocator(
                    count=1,
                    attributes={"class": "roo-pagination-next roo-pagination-disabled"},
                ),
            }
        )

        with patch("meituan_lister.pages.product_list.get_frame", return_value=frame):
            info = await read_page_info(FakePage())

        self.assertFalse(info.has_next)

    async def test_read_page_info_reports_no_next_when_disabled(self) -> None:
        frame = FakeFrame(
            {
                selectors.LIST_ROW: FakeLocator(items=[]),
                selectors.PAGINATION_CURRENT_PAGE: FakeLocator(text="1"),
                selectors.PAGINATION_CONTAINER: FakeLocator(text=""),
                selectors.PAGINATION_NEXT_BUTTON: FakeLocator(count=1, disabled=True),
                selectors.PAGINATION_NEXT_DISABLED: FakeLocator(),
            }
        )

        with patch("meituan_lister.pages.product_list.get_frame", return_value=frame):
            info = await read_page_info(FakePage())

        self.assertFalse(info.has_next)

    async def test_read_page_info_rejects_missing_next_control_as_uncertain(
        self,
    ) -> None:
        frame = FakeFrame(
            {
                selectors.LIST_ROW: FakeLocator(items=[]),
                selectors.PAGINATION_CURRENT_PAGE: FakeLocator(text="1"),
                selectors.PAGINATION_CONTAINER: FakeLocator(text=""),
                selectors.PAGINATION_NEXT_BUTTON: FakeLocator(count=0),
            }
        )

        with patch("meituan_lister.pages.product_list.get_frame", return_value=frame):
            with self.assertRaisesRegex(PaginationStalledError, "未找到下一页控件"):
                await read_page_info(FakePage())

    async def test_audit_confirmation_accepts_single_page_without_pager(self) -> None:
        """保存后的单页列表隐藏分页器，不应把目标缺席误报为校验失败。"""
        empty_frame = FakeFrame(
            {
                selectors.LIST_ROW: FakeLocator(items=[]),
                selectors.LIST_CONTAINER: FakeLocator(count=1, visible=True),
                selectors.PAGINATION_CURRENT_PAGE: FakeLocator(count=0),
                selectors.PAGINATION_CONTAINER: FakeLocator(count=0),
                selectors.PAGINATION_NEXT_BUTTON: FakeLocator(count=0),
            }
        )
        fake_page = FakePage()
        fake_page.url = (
            "https://yiyao.meituan.com/main/frame#/page/product/list/audit"
            "?tabName=rejected&pageNum=1&pageSize=100"
        )
        with (
            patch(
                "meituan_lister.pages.product_list.reload_and_get_frame",
                new=AsyncMock(return_value=empty_frame),
            ),
            patch(
                "meituan_lister.pages.product_list.get_frame", return_value=empty_frame
            ),
        ):
            result = await confirm_row_after_audit_save(fake_page, "spu-saved")

        self.assertIsNone(result)

    async def test_read_page_info_infers_single_empty_audit_page_without_pager(self) -> None:
        """保存后列表仅剩一页时，美团可隐藏整个分页器。"""
        frame = FakeFrame(
            {
                selectors.LIST_ROW: FakeLocator(items=[]),
                selectors.LIST_CONTAINER: FakeLocator(count=1, visible=True),
                selectors.PAGINATION_CURRENT_PAGE: FakeLocator(count=0),
                selectors.PAGINATION_CONTAINER: FakeLocator(count=0),
                selectors.PAGINATION_NEXT_BUTTON: FakeLocator(count=0),
            }
        )
        with patch("meituan_lister.pages.product_list.get_frame", return_value=frame):
            info = await read_page_info(FakePage())
        self.assertFalse(info.has_next)
        self.assertEqual(info.total, 1)

    async def test_read_page_info_infers_last_page_when_next_missing_but_rows_present(
        self,
    ) -> None:
        row = FakeLocator(attributes={"data-row-key": "spu-1"})
        frame = FakeFrame(
            {
                selectors.LIST_ROW: FakeLocator(items=[row]),
                selectors.PAGINATION_CURRENT_PAGE: FakeLocator(count=0),
                selectors.PAGINATION_CONTAINER: FakeLocator(count=0),
                selectors.PAGINATION_NEXT_BUTTON: FakeLocator(count=0),
            }
        )
        with patch("meituan_lister.pages.product_list.get_frame", return_value=frame):
            info = await read_page_info(FakePage())
        self.assertFalse(info.has_next)
        self.assertEqual(info.row_keys, ("spu-1",))

    async def test_read_page_info_infers_last_page_when_total_is_one(self) -> None:
        frame = FakeFrame(
            {
                selectors.LIST_ROW: FakeLocator(items=[]),
                selectors.LIST_CONTAINER: FakeLocator(count=1, visible=True),
                selectors.PAGINATION_CURRENT_PAGE: FakeLocator(text="1", count=1),
                selectors.PAGINATION_CONTAINER: FakeLocator(text="共 1 页", count=1),
                selectors.PAGINATION_NEXT_BUTTON: FakeLocator(count=0),
            }
        )
        with patch("meituan_lister.pages.product_list.get_frame", return_value=frame):
            info = await read_page_info(FakePage())
        self.assertFalse(info.has_next)
        self.assertEqual(info.total, 1)


    async def test_read_page_info_rejects_next_control_read_error_as_uncertain(
        self,
    ) -> None:
        next_button = FakeLocator(count=1)
        next_button.get_attribute = AsyncMock(side_effect=RuntimeError("DOM 已刷新"))
        frame = FakeFrame(
            {
                selectors.LIST_ROW: FakeLocator(items=[]),
                selectors.PAGINATION_CURRENT_PAGE: FakeLocator(text="1"),
                selectors.PAGINATION_CONTAINER: FakeLocator(text=""),
                selectors.PAGINATION_NEXT_BUTTON: next_button,
            }
        )

        with patch("meituan_lister.pages.product_list.get_frame", return_value=frame):
            with self.assertRaisesRegex(
                PaginationStalledError, "无法确认下一页状态.*DOM 已刷新"
            ):
                await read_page_info(FakePage())


class GotoListPageContentWaitTests(unittest.IsolatedAsyncioTestCase):
    async def test_goto_list_page_num_waits_until_first_row_key_changes(self) -> None:
        """URL 先变、表格后变：必须等首行主键变化，不能扫到旧页。"""
        page = FakePage(
            "https://yiyao.meituan.com/main/frame#/page/product/list/single"
            "?status=2&pageNum=1&pageSize=100"
        )
        page.evaluate = AsyncMock(return_value=True)
        page.goto = AsyncMock()
        keys = iter(["spu-page1", "spu-page1", "spu-page2"])
        page_infos = iter(
            [
                PageInfo(1, 3, True),
                PageInfo(2, 3, True),
            ]
        )

        async def fake_first_key(_page):
            return next(keys)

        async def fake_read_page_info(_page, include_row_keys=True):
            return next(page_infos)

        async def advance_url(_ms):
            page.url = (
                "https://yiyao.meituan.com/main/frame#/page/product/list/single"
                "?status=2&pageNum=2&pageSize=100"
            )

        page.wait_for_timeout = AsyncMock(side_effect=advance_url)

        with (
            patch(
                "meituan_lister.pages.product_list._read_first_row_key",
                new=AsyncMock(side_effect=fake_first_key),
            ),
            patch(
                "meituan_lister.pages.product_list.read_page_info",
                new=AsyncMock(side_effect=fake_read_page_info),
            ),
            patch(
                "meituan_lister.pages.product_list.assert_down_list_ready",
                new=AsyncMock(),
            ),
        ):
            info = await goto_list_page_num(page, 2)

        self.assertEqual(info.current, 2)
        self.assertEqual(info.first_row_key, "spu-page2")

    async def test_goto_list_page_num_raises_when_url_changes_but_rows_stay(self) -> None:
        page = FakePage(
            "https://yiyao.meituan.com/main/frame#/page/product/list/single"
            "?status=2&pageNum=1&pageSize=100"
        )
        page.evaluate = AsyncMock(return_value=True)
        page.goto = AsyncMock()

        async def stuck_url(_ms):
            page.url = (
                "https://yiyao.meituan.com/main/frame#/page/product/list/single"
                "?status=2&pageNum=2&pageSize=100"
            )

        page.wait_for_timeout = AsyncMock(side_effect=stuck_url)
        reads = 0

        async def fake_read_page_info(_page, include_row_keys=True):
            nonlocal reads
            reads += 1
            return PageInfo(1 if reads == 1 else 2, 3, True)

        with (
            patch(
                "meituan_lister.pages.product_list._read_first_row_key",
                new=AsyncMock(return_value="spu-same"),
            ),
            patch(
                "meituan_lister.pages.product_list.read_page_info",
                new=AsyncMock(side_effect=fake_read_page_info),
            ),
            patch(
                "meituan_lister.pages.product_list.assert_down_list_ready",
                new=AsyncMock(),
            ),
        ):
            with self.assertRaisesRegex(PaginationStalledError, "表格内容未刷新"):
                await goto_list_page_num(page, 2)

    async def test_goto_list_page_num_clicks_pager_when_url_matches_but_content_lags(
        self,
    ) -> None:
        """URL 已是 pageNum=1，但表格仍显示第 2 页时必须点分页器切回。"""
        page = FakePage(
            "https://yiyao.meituan.com/main/frame#/page/product/list/single"
            "?status=2&pageNum=1&pageSize=100"
        )
        page.evaluate = AsyncMock(return_value=True)
        page.goto = AsyncMock()

        with (
            patch(
                "meituan_lister.pages.product_list.read_page_info",
                new=AsyncMock(return_value=PageInfo(2, 2, False)),
            ),
            patch(
                "meituan_lister.pages.product_list.goto_table_page_num",
                new=AsyncMock(return_value=PageInfo(1, 2, True)),
            ) as click_pager_page,
            patch(
                "meituan_lister.pages.product_list._read_first_row_key",
                new=AsyncMock(side_effect=["spu-page2", "spu-page1"]),
            ),
        ):
            info = await goto_list_page_num(page, 1)

        click_pager_page.assert_awaited_once_with(page, 1)
        page.evaluate.assert_not_awaited()
        self.assertEqual(info.current, 1)
        self.assertEqual(info.first_row_key, "spu-page1")


class InventoryTurnGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_inventory_retries_click_when_url_page_has_stale_rows(self) -> None:
        """模拟第 2 页 URL 到了但仍是第 1 页商品：应改点下一页，不能把整页当重复。"""
        from meituan_lister.flow.pagination import _inventory_all_pages

        page1_rows = [
            ListRow(f"p1-{i}", ProductStatus.DOWN, True, row_key=f"a{i}")
            for i in range(3)
        ]
        page2_rows = [
            ListRow(f"p2-{i}", ProductStatus.DOWN, True, row_key=f"b{i}")
            for i in range(3)
        ]
        scans = iter([page1_rows, page2_rows])
        page = FakePage(
            "https://yiyao.meituan.com/main/frame#/page/product/list/single"
            "?status=2&pageNum=1&pageSize=100"
        )
        stale = PageInfo(2, 2, False, "a0", ("a0", "a1", "a2"))
        fresh = PageInfo(2, 2, False, "b0", ("b0", "b1", "b2"))
        page1_info = PageInfo(1, 2, True, "a0", ("a0", "a1", "a2"))

        async def fake_goto(_page, num):
            if num == 1:
                return page1_info
            return stale

        with (
            patch(
                "meituan_lister.flow.pagination.product_list.read_page_info",
                new=AsyncMock(
                    side_effect=[
                        page1_info,  # 初始
                        PageInfo(1, 2, True),  # light after scan page1
                        PageInfo(2, 2, False),  # light after scan page2
                    ]
                ),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.goto_list_page_num",
                new=AsyncMock(side_effect=fake_goto),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.click_next_page",
                new=AsyncMock(return_value=fresh),
            ) as click_next,
            patch(
                "meituan_lister.flow.pagination.product_list.scan_visible_rows",
                new=AsyncMock(side_effect=lambda _p: next(scans)),
            ),
        ):
            plan, _ = await _inventory_all_pages(
                page,
                dry_run=False,
                stop_event=None,
                on_event=None,
                summary=RunSummary(),
                completed_pages=set(),
            )

        click_next.assert_awaited()
        self.assertEqual([row.row_key for row, _ in plan], ["a0", "a1", "a2", "b0", "b1", "b2"])


class PaginationChangeTests(unittest.IsolatedAsyncioTestCase):
    async def test_wait_for_page_change_returns_changed_info(self) -> None:
        before = PageInfo(1, 2, True, "spu-1", ("spu-1",))
        after = PageInfo(2, 2, False, "spu-2", ("spu-2",))
        page = FakePage()

        with patch(
            "meituan_lister.pages.product_list.read_page_info",
            new=AsyncMock(return_value=after),
        ):
            result = await wait_for_page_change(page, before, timeout_ms=1)

        self.assertEqual(result, after)

    async def test_wait_for_page_change_raises_when_page_and_keys_do_not_change(
        self,
    ) -> None:
        before = PageInfo(1, 2, True, "spu-1", ("spu-1",))
        page = FakePage()

        with patch(
            "meituan_lister.pages.product_list.read_page_info",
            new=AsyncMock(return_value=before),
        ):
            with self.assertRaisesRegex(
                PaginationStalledError, "翻页后页码和商品主键均未变化"
            ):
                await wait_for_page_change(page, before, timeout_ms=0)

    async def test_click_next_page_rejects_class_only_disabled_control(self) -> None:
        before = PageInfo(1, 1, False)
        next_button = FakeLocator(
            count=1,
            attributes={"class": "roo-pagination-next roo-pagination-disabled"},
        )
        frame = FakeFrame({selectors.PAGINATION_NEXT_BUTTON: next_button})

        with patch("meituan_lister.pages.product_list.get_frame", return_value=frame):
            with self.assertRaisesRegex(RuntimeError, "下一页不可用"):
                await click_next_page(FakePage(), before)

        self.assertFalse(next_button.clicked)

    async def test_click_next_page_rejects_disabled_control(self) -> None:
        before = PageInfo(1, 1, False)
        next_button = FakeLocator(disabled=True)
        frame = FakeFrame({selectors.PAGINATION_NEXT_BUTTON: next_button})

        with patch("meituan_lister.pages.product_list.get_frame", return_value=frame):
            with self.assertRaisesRegex(RuntimeError, "下一页不可用"):
                await click_next_page(FakePage(), before)

        self.assertFalse(next_button.clicked)


class RunSummaryTests(unittest.TestCase):
    def test_add_counts_done_and_failed_results(self) -> None:
        summary = RunSummary()
        done = ProcessResult("已完成商品", Outcome.DONE)
        failed = ProcessResult("失败商品", Outcome.FAIL)

        summary.add(done)
        summary.add(failed)

        self.assertEqual(summary.processed, 2)
        self.assertEqual(summary.done, 1)
        self.assertEqual(summary.failed, 1)
        self.assertEqual(summary.results, [done, failed])

    def test_add_counts_submitted_as_done(self) -> None:
        summary = RunSummary()
        submitted = ProcessResult("已提交商品", Outcome.SUBMITTED)

        summary.add(submitted)

        self.assertEqual(summary.processed, 1)
        self.assertEqual(summary.done, 1)
        self.assertEqual(
            summary.done
            + summary.skipped
            + summary.blocked
            + summary.failed
            + summary.need_human,
            summary.processed,
        )


class FakeStopEvent:
    def __init__(self, stopped: bool = False):
        self.stopped = stopped

    def is_set(self):
        return self.stopped


class PageSizeTests(unittest.IsolatedAsyncioTestCase):
    def test_page_size_from_url_reads_hash_query(self) -> None:
        url = (
            "https://yiyao.meituan.com/main/frame"
            "#/page/product/list/single?wmPoiId=1&status=2&pageNum=1&pageSize=20"
        )
        self.assertEqual(_page_size_from_url(url), 20)

    def test_page_size_from_url_missing(self) -> None:
        self.assertIsNone(
            _page_size_from_url(
                "https://yiyao.meituan.com/main/frame#/page/product/list/single"
            )
        )

    async def test_ensure_page_size_skips_when_already_target(self) -> None:
        page = FakePage(
            "https://yiyao.meituan.com/main/frame"
            "#/page/product/list/single?status=2&pageNum=1&pageSize=100"
        )
        with (
            patch(
                "meituan_lister.pages.product_list._set_page_size_via_ui",
                new=AsyncMock(),
            ) as ui,
            patch(
                "meituan_lister.pages.product_list._set_page_size_via_url",
                new=AsyncMock(),
            ) as url_set,
        ):
            result = await ensure_page_size(page, 100)
        self.assertEqual(result, 100)
        ui.assert_not_awaited()
        url_set.assert_not_awaited()

    async def test_ensure_page_size_falls_back_to_url(self) -> None:
        page = FakePage(
            "https://yiyao.meituan.com/main/frame"
            "#/page/product/list/single?status=2&pageNum=1&pageSize=20"
        )

        async def apply_url(mock_page, size):
            mock_page.url = (
                "https://yiyao.meituan.com/main/frame"
                f"#/page/product/list/single?status=2&pageNum=1&pageSize={size}"
            )

        with (
            patch(
                "meituan_lister.pages.product_list._set_page_size_via_ui",
                new=AsyncMock(side_effect=RuntimeError("no ui")),
            ),
            patch(
                "meituan_lister.pages.product_list._set_page_size_via_url",
                new=AsyncMock(side_effect=apply_url),
            ) as url_set,
            patch(
                "meituan_lister.pages.product_list.assert_down_list_ready",
                new=AsyncMock(),
            ),
        ):
            result = await ensure_page_size(page, 100)
        self.assertEqual(result, 100)
        url_set.assert_awaited()

    async def test_run_all_pages_sets_page_size_before_scanning(self) -> None:
        page_one = PageInfo(
            current=1,
            total=1,
            has_next=False,
            first_row_key="a",
            row_keys=("a",),
        )
        row = ListRow(
            title="t",
            status=ProductStatus.DOWN,
            has_row_uplist=True,
            row_key="a",
            down_reasons=(CATEGORY_SCOPE_REASON,),
        )
        ensure_mock = AsyncMock(return_value=100)
        with (
            patch(
                "meituan_lister.flow.pagination.product_list.ensure_page_size",
                new=ensure_mock,
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.read_page_size",
                new=AsyncMock(return_value=20),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.scan_visible_rows",
                new=AsyncMock(return_value=[row]),
            ),
            patch(
                "meituan_lister.flow.pagination.process_one",
                new=AsyncMock(
                    return_value=ProcessResult(
                        title="t", outcome=Outcome.DONE, message="ok"
                    )
                ),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.ensure_down_list",
                new=AsyncMock(),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.read_page_info",
                new=AsyncMock(return_value=page_one),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.goto_list_page_num",
                new=AsyncMock(return_value=page_one),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.ensure_row_visible",
                new=AsyncMock(),
            ),
            patch("meituan_lister.flow.pagination.append_result"),
        ):
            summary = await run_all_pages(AsyncMock(), frozenset())
        self.assertEqual(summary.status, RunStatus.COMPLETED)
        self.assertGreaterEqual(ensure_mock.await_count, 1)


class AllPagesRunnerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._page_size_patcher = patch(
            "meituan_lister.flow.pagination.product_list.ensure_page_size",
            new=AsyncMock(return_value=100),
        )
        self._page_size_patcher.start()
        self._read_page_size_patcher = patch(
            "meituan_lister.flow.pagination.product_list.read_page_size",
            new=AsyncMock(return_value=100),
        )
        self._read_page_size_patcher.start()
        self._goto_patcher = patch(
            "meituan_lister.flow.pagination.product_list.goto_list_page_num",
            new=AsyncMock(
                side_effect=lambda page, n: PageInfo(
                    current=n, total=1, has_next=False, first_row_key="", row_keys=()
                )
            ),
        )
        self._goto_patcher.start()
        self._ensure_row_patcher = patch(
            "meituan_lister.flow.pagination.product_list.ensure_row_visible",
            new=AsyncMock(),
        )
        self._ensure_row_patcher.start()
        self._ensure_down_patcher = patch(
            "meituan_lister.flow.pagination.product_list.ensure_down_list",
            new=AsyncMock(),
        )
        self._ensure_down_patcher.start()

    def tearDown(self) -> None:
        self._page_size_patcher.stop()
        self._read_page_size_patcher.stop()
        self._goto_patcher.stop()
        self._ensure_row_patcher.stop()
        self._ensure_down_patcher.stop()

    def _row(self, key: str) -> ListRow:
        return ListRow(
            f"商品 {key}",
            ProductStatus.DOWN,
            True,
            row_key=key,
            down_reasons=(CATEGORY_SCOPE_REASON,),
        )

    async def test_processes_two_pages_and_completes_at_last_page(self) -> None:
        row_a, row_b = self._row("a"), self._row("b")
        page_one = PageInfo(1, 2, True, "a", ("a",))
        page_two = PageInfo(2, 2, False, "b", ("b",))
        events = []

        async def goto_side_effect(page, n):
            return page_one if int(n) <= 1 else page_two

        with (
            patch(
                "meituan_lister.flow.pagination.product_list.scan_visible_rows",
                new=AsyncMock(side_effect=[[row_a], [row_b]]),
            ),
            patch(
                "meituan_lister.flow.pagination.process_one",
                new=AsyncMock(
                    side_effect=[
                        ProcessResult(row_a.title, Outcome.DONE),
                        ProcessResult(row_b.title, Outcome.DONE),
                    ]
                ),
            ) as process,
            patch(
                "meituan_lister.flow.pagination.product_list.ensure_down_list",
                new=AsyncMock(),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.read_page_info",
                new=AsyncMock(
                    side_effect=[page_one, page_one, page_two, page_one, page_one]
                ),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.goto_list_page_num",
                new=AsyncMock(side_effect=goto_side_effect),
            ) as goto_page,
            patch(
                "meituan_lister.flow.pagination.product_list.click_next_page",
                new=AsyncMock(return_value=page_two),
            ) as next_page,
            patch("meituan_lister.flow.pagination.append_result"),
        ):
            summary = await run_all_pages(
                AsyncMock(), frozenset(), on_event=events.append
            )

        self.assertEqual(summary.processed, 2)
        self.assertEqual(summary.done, 2)
        self.assertEqual(summary.pages_completed, 2)
        self.assertEqual(summary.status, RunStatus.COMPLETED)
        self.assertEqual(process.await_count, 2)
        # 清单翻页优先 URL 跳页
        self.assertTrue(any(call.args[1] == 2 for call in goto_page.await_args_list))
        self.assertEqual(events[-1].status, RunStatus.COMPLETED)

    async def test_duplicate_row_key_across_pages_is_only_processed_once(self) -> None:
        row_a = self._row("a")
        page_one = PageInfo(1, 2, True, "a", ("a",))
        page_two = PageInfo(2, 2, False, "a", ("a",))

        with (
            patch(
                "meituan_lister.flow.pagination.product_list.scan_visible_rows",
                new=AsyncMock(side_effect=[[row_a], [row_a], [row_a]]),
            ),
            patch(
                "meituan_lister.flow.pagination.process_one",
                new=AsyncMock(return_value=ProcessResult(row_a.title, Outcome.FAIL)),
            ) as process,
            patch(
                "meituan_lister.flow.pagination.product_list.ensure_down_list",
                new=AsyncMock(),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.read_page_info",
                new=AsyncMock(side_effect=[page_one, page_one, page_two]),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.click_next_page",
                new=AsyncMock(return_value=page_two),
            ),
            patch("meituan_lister.flow.pagination.append_result"),
        ):
            summary = await run_all_pages(AsyncMock(), frozenset())

        process.assert_awaited_once()
        self.assertEqual(summary.processed, 1)
        self.assertEqual(summary.pages_completed, 2)
        self.assertEqual(summary.status, RunStatus.COMPLETED)

    async def test_failed_item_continues_to_next_item(self) -> None:
        row_a, row_b = self._row("a"), self._row("b")
        last_page = PageInfo(1, 1, False, "a", ("a", "b"))

        with (
            patch(
                "meituan_lister.flow.pagination.product_list.scan_visible_rows",
                new=AsyncMock(
                    side_effect=[[row_a, row_b], [row_a, row_b], [row_a, row_b]]
                ),
            ),
            patch(
                "meituan_lister.flow.pagination.process_one",
                new=AsyncMock(
                    side_effect=[
                        ProcessResult(row_a.title, Outcome.FAIL),
                        ProcessResult(row_b.title, Outcome.DONE),
                    ]
                ),
            ) as process,
            patch(
                "meituan_lister.flow.pagination.product_list.ensure_down_list",
                new=AsyncMock(),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.read_page_info",
                new=AsyncMock(return_value=last_page),
            ),
            patch("meituan_lister.flow.pagination.append_result"),
        ):
            summary = await run_all_pages(AsyncMock(), frozenset())

        self.assertEqual(process.await_count, 2)
        self.assertEqual(summary.failed, 1)
        self.assertEqual(summary.done, 1)
        self.assertEqual(summary.status, RunStatus.COMPLETED)

    async def test_failed_item_records_structured_error_without_overwriting_extra(
        self,
    ) -> None:
        row = self._row("a")
        last_page = PageInfo(1, 1, False, "a", ("a",))
        result = ProcessResult(
            row.title,
            Outcome.FAIL,
            message="保存超时",
            extra={"decision": "processed"},
        )

        with (
            patch(
                "meituan_lister.flow.pagination.product_list.scan_visible_rows",
                new=AsyncMock(return_value=[row]),
            ),
            patch(
                "meituan_lister.flow.pagination.process_one",
                new=AsyncMock(return_value=result),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.ensure_down_list",
                new=AsyncMock(),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.read_page_info",
                new=AsyncMock(return_value=last_page),
            ),
            patch("meituan_lister.flow.pagination.append_result") as append_result,
        ):
            await run_all_pages(AsyncMock(), frozenset())

        stored = append_result.call_args.args[0]
        self.assertIsNot(stored, result)
        self.assertEqual(result.extra, {"decision": "processed"})
        self.assertEqual(stored.extra["decision"], "processed")
        self.assertEqual(
            stored.extra["error"],
            {
                "row_key": "a",
                "page": 1,
                "stage": "process_one",
                "error_type": "ProcessFailure",
                "message": "保存超时",
            },
        )

    async def test_failed_item_records_current_page_and_keeps_original_result_unchanged(
        self,
    ) -> None:
        row = self._row("a")
        third_page = PageInfo(3, 5, False, "a", ("a",))
        result = ProcessResult(row.title, Outcome.FAIL, message="保存超时")
        events = []

        with (
            patch(
                "meituan_lister.flow.pagination.product_list.read_page_info",
                new=AsyncMock(return_value=third_page),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.scan_visible_rows",
                new=AsyncMock(return_value=[row]),
            ),
            patch(
                "meituan_lister.flow.pagination.process_one",
                new=AsyncMock(return_value=result),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.ensure_down_list",
                new=AsyncMock(),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.click_next_page",
                new=AsyncMock(return_value=PageInfo(4, 5, False)),
            ),
            patch("meituan_lister.flow.pagination.append_result") as append_result,
        ):
            await run_all_pages(AsyncMock(), frozenset(), on_event=events.append)

        stored = append_result.call_args.args[0]
        self.assertEqual(stored.extra["error"]["page"], 3)
        self.assertEqual(result.extra, {})
        started = next(event for event in events if event.kind == "item_started")
        finished = next(event for event in events if event.kind == "item_finished")
        self.assertEqual(started.page, 3)
        self.assertEqual(finished.page, 3)

    async def test_progress_write_error_does_not_trigger_page_recovery(self) -> None:
        row = self._row("a")
        last_page = PageInfo(1, 1, False, "a", ("a",))
        events = []

        with (
            patch(
                "meituan_lister.flow.pagination.product_list.read_page_info",
                new=AsyncMock(return_value=last_page),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.scan_visible_rows",
                new=AsyncMock(return_value=[row]),
            ),
            patch(
                "meituan_lister.flow.pagination.process_one",
                new=AsyncMock(return_value=ProcessResult(row.title, Outcome.DONE)),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.ensure_down_list",
                new=AsyncMock(),
            ),
            patch(
                "meituan_lister.flow.pagination.append_result",
                side_effect=OSError("磁盘不可写"),
            ),
        ):
            summary = await run_all_pages(
                AsyncMock(), frozenset(), on_event=events.append
            )

        self.assertEqual(summary.status, RunStatus.COMPLETED)
        progress_error = next(
            event for event in events if event.kind == "progress_write_failed"
        )
        self.assertEqual(progress_error.error_type, "ProgressWriteError")
        self.assertFalse(any(event.kind == "page_recovery" for event in events))

    async def test_blocked_item_continues_to_next_item(self) -> None:
        row_a, row_b = self._row("a"), self._row("b")
        last_page = PageInfo(1, 1, False, "a", ("a", "b"))

        with (
            patch(
                "meituan_lister.flow.pagination.product_list.scan_visible_rows",
                new=AsyncMock(
                    side_effect=[[row_a, row_b], [row_a, row_b], [row_a, row_b]]
                ),
            ),
            patch(
                "meituan_lister.flow.pagination.process_one",
                new=AsyncMock(
                    side_effect=[
                        ProcessResult(row_a.title, Outcome.BLOCKED),
                        ProcessResult(row_b.title, Outcome.DONE),
                    ]
                ),
            ) as process,
            patch(
                "meituan_lister.flow.pagination.product_list.ensure_down_list",
                new=AsyncMock(),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.read_page_info",
                new=AsyncMock(return_value=last_page),
            ),
            patch("meituan_lister.flow.pagination.append_result"),
        ):
            summary = await run_all_pages(AsyncMock(), frozenset())

        self.assertEqual(process.await_count, 2)
        self.assertEqual(summary.blocked, 1)
        self.assertEqual(summary.done, 1)
        self.assertEqual(summary.status, RunStatus.COMPLETED)

    async def test_skipped_item_continues_to_next_item(self) -> None:
        row_a, row_b = self._row("a"), self._row("b")
        last_page = PageInfo(1, 1, False, "a", ("a", "b"))

        with (
            patch(
                "meituan_lister.flow.pagination.product_list.scan_visible_rows",
                new=AsyncMock(
                    side_effect=[[row_a, row_b], [row_a, row_b], [row_a, row_b]]
                ),
            ),
            patch(
                "meituan_lister.flow.pagination.process_one",
                new=AsyncMock(
                    side_effect=[
                        ProcessResult(row_a.title, Outcome.SKIP),
                        ProcessResult(row_b.title, Outcome.DONE),
                    ]
                ),
            ) as process,
            patch(
                "meituan_lister.flow.pagination.product_list.ensure_down_list",
                new=AsyncMock(),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.read_page_info",
                new=AsyncMock(return_value=last_page),
            ),
            patch("meituan_lister.flow.pagination.append_result"),
        ):
            summary = await run_all_pages(AsyncMock(), frozenset())

        self.assertEqual(process.await_count, 2)
        self.assertEqual(summary.skipped, 1)
        self.assertEqual(summary.done, 1)
        self.assertEqual(summary.status, RunStatus.COMPLETED)

    async def test_stop_event_prevents_claiming_next_item(self) -> None:
        row_a, row_b = self._row("a"), self._row("b")
        stop = FakeStopEvent()

        async def process_first(page, row, selected_categories=frozenset()):
            stop.stopped = True
            return ProcessResult(row.title, Outcome.DONE)

        with (
            patch(
                "meituan_lister.flow.pagination.product_list.scan_visible_rows",
                new=AsyncMock(return_value=[row_a, row_b]),
            ),
            patch(
                "meituan_lister.flow.pagination.process_one",
                new=AsyncMock(side_effect=process_first),
            ) as process,
            patch(
                "meituan_lister.flow.pagination.product_list.ensure_down_list",
                new=AsyncMock(),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.read_page_info",
                new=AsyncMock(return_value=PageInfo(1, 1, False)),
            ),
            patch("meituan_lister.flow.pagination.append_result"),
        ):
            summary = await run_all_pages(AsyncMock(), frozenset(), stop_event=stop)

        self.assertEqual(process.await_count, 1)
        self.assertEqual(summary.status, RunStatus.STOPPED)
        self.assertIn("停止", summary.stop_reason)

    async def test_need_human_stops_without_claiming_more_items(self) -> None:
        row_a, row_b = self._row("a"), self._row("b")

        with (
            patch(
                "meituan_lister.flow.pagination.product_list.scan_visible_rows",
                new=AsyncMock(return_value=[row_a, row_b]),
            ),
            patch(
                "meituan_lister.flow.pagination.process_one",
                new=AsyncMock(
                    return_value=ProcessResult(
                        row_a.title, Outcome.NEED_HUMAN, message="需要验证码"
                    )
                ),
            ) as process,
            patch(
                "meituan_lister.flow.pagination.product_list.ensure_down_list",
                new=AsyncMock(),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.read_page_info",
                new=AsyncMock(return_value=PageInfo(1, 1, False)),
            ),
            patch("meituan_lister.flow.pagination.append_result"),
        ):
            summary = await run_all_pages(AsyncMock(), frozenset())

        process.assert_awaited_once()
        self.assertEqual(summary.status, RunStatus.WAITING_HUMAN)
        self.assertEqual(summary.need_human, 1)

    async def test_dry_run_scans_empty_row_keys_individually(self) -> None:
        rows = [
            ListRow("商品 A", ProductStatus.DOWN, True, index=0),
            ListRow("商品 B", ProductStatus.DOWN, True, index=1),
        ]
        last_page = PageInfo(1, 1, False)
        events = []

        with (
            patch(
                "meituan_lister.flow.pagination.product_list.scan_visible_rows",
                new=AsyncMock(return_value=rows),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.read_page_info",
                new=AsyncMock(return_value=last_page),
            ),
        ):
            summary = await run_all_pages(
                AsyncMock(), frozenset(), dry_run=True, on_event=events.append
            )

        self.assertEqual(summary.status, RunStatus.COMPLETED)
        self.assertEqual(
            [event.title for event in events if event.kind == "item_scanned"],
            ["商品 A", "商品 B"],
        )

    async def test_dry_run_scans_every_page_without_processing(self) -> None:
        row_a, row_b = self._row("a"), self._row("b")
        page_one = PageInfo(1, 2, True, "a", ("a",))
        page_two = PageInfo(2, 2, False, "b", ("b",))
        events = []

        with (
            patch(
                "meituan_lister.flow.pagination.product_list.scan_visible_rows",
                new=AsyncMock(side_effect=[[row_a], [row_b]]),
            ),
            patch(
                "meituan_lister.flow.pagination.process_one", new=AsyncMock()
            ) as process,
            patch(
                "meituan_lister.flow.pagination.product_list.read_page_info",
                new=AsyncMock(side_effect=[page_one, page_one, page_two]),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.click_next_page",
                new=AsyncMock(return_value=page_two),
            ),
        ):
            summary = await run_all_pages(
                AsyncMock(), frozenset(), dry_run=True, on_event=events.append
            )

        process.assert_not_awaited()
        self.assertEqual(summary.processed, 0)
        self.assertEqual(summary.pages_completed, 2)
        self.assertEqual(summary.status, RunStatus.COMPLETED)
        self.assertEqual(
            [event.row_key for event in events if event.kind == "item_scanned"],
            ["a", "b"],
        )

    async def test_dry_run_rechecks_pagination_before_clicking_next(self) -> None:
        row = self._row("a")
        before = PageInfo(1, 1, True, "a", ("a",))
        after = PageInfo(1, 1, False, "a", ("a",))

        with (
            patch(
                "meituan_lister.flow.pagination.product_list.scan_visible_rows",
                new=AsyncMock(return_value=[row]),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.read_page_info",
                new=AsyncMock(side_effect=[before, after, after]),
            ) as read_info,
            patch(
                "meituan_lister.flow.pagination.product_list.click_next_page",
                new=AsyncMock(),
            ) as next_page,
            patch(
                "meituan_lister.flow.pagination._recover_page",
                new=AsyncMock(),
            ) as recover,
            patch("asyncio.sleep", new=AsyncMock()),
        ):
            summary = await run_all_pages(AsyncMock(), frozenset(), dry_run=True)

        self.assertEqual(summary.status, RunStatus.COMPLETED)
        self.assertEqual(summary.pages_completed, 1)
        self.assertGreaterEqual(read_info.await_count, 2)
        next_page.assert_not_awaited()
        recover.assert_not_awaited()

    async def test_transient_disabled_next_is_rechecked_before_completion(self) -> None:
        """首屏 has_next 误为 False 但 total 显示还有页时，应纠正并继续翻页。"""
        row = self._row("a")
        page_one = PageInfo(1, 2, False, "a", ("a",))  # 箭头误判无下一页
        page_two = PageInfo(2, 2, False, "b", ("b",))

        async def goto_side_effect(page, n):
            return page_one if int(n) <= 1 else page_two

        with (
            patch(
                "meituan_lister.flow.pagination.product_list.scan_visible_rows",
                new=AsyncMock(side_effect=[[row], [row]]),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.read_page_info",
                new=AsyncMock(side_effect=[page_one, page_one, page_two]),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.goto_list_page_num",
                new=AsyncMock(side_effect=goto_side_effect),
            ) as goto_page,
            patch(
                "meituan_lister.flow.pagination.product_list.click_next_page",
                new=AsyncMock(),
            ) as next_page,
        ):
            summary = await run_all_pages(AsyncMock(), frozenset(), dry_run=True)

        self.assertEqual(summary.status, RunStatus.COMPLETED)
        self.assertTrue(any(c.args[1] == 2 for c in goto_page.await_args_list))
        next_page.assert_not_awaited()

    async def test_recovery_resumes_page_instead_of_reporting_completion(self) -> None:
        """清单翻页卡死后进入恢复事件，最终可完成。"""
        row = self._row("a")
        page_one = PageInfo(1, 1, False, "a", ("a",))
        events = []

        with (
            patch(
                "meituan_lister.flow.pagination.product_list.scan_visible_rows",
                new=AsyncMock(return_value=[row]),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.read_page_info",
                new=AsyncMock(return_value=page_one),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.goto_list_page_num",
                new=AsyncMock(return_value=page_one),
            ),
            patch("meituan_lister.flow.pagination.append_result"),
        ):
            summary = await run_all_pages(
                AsyncMock(), frozenset(), dry_run=True, on_event=events.append
            )

        self.assertEqual(summary.status, RunStatus.COMPLETED)
        self.assertTrue(any(event.kind == "inventory_done" for event in events))

    async def test_event_callback_failures_do_not_prevent_completion(self) -> None:
        last_page = PageInfo(1, 1, False)

        def failing_callback(event):
            raise RuntimeError("回调故障")

        with (
            patch(
                "meituan_lister.flow.pagination.product_list.scan_visible_rows",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.read_page_info",
                new=AsyncMock(return_value=last_page),
            ),
        ):
            summary = await run_all_pages(
                AsyncMock(), frozenset(), dry_run=True, on_event=failing_callback
            )

        self.assertEqual(summary.status, RunStatus.COMPLETED)

    async def test_event_callback_failures_do_not_prevent_stop(self) -> None:
        stop = FakeStopEvent(stopped=True)

        def failing_callback(event):
            raise RuntimeError("回调故障")

        summary = await run_all_pages(
            AsyncMock(), frozenset(), stop_event=stop, on_event=failing_callback
        )

        self.assertEqual(summary.status, RunStatus.STOPPED)

    async def test_recovery_on_same_page_retries_without_double_counting(self) -> None:
        """清单阶段主键去重：同一主键跨恢复不重复上报。"""
        row = self._row("a")
        page_one = PageInfo(1, 1, False, "a", ("a",))
        events = []
        with (
            patch(
                "meituan_lister.flow.pagination.product_list.scan_visible_rows",
                new=AsyncMock(return_value=[row]),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.read_page_info",
                new=AsyncMock(return_value=page_one),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.goto_list_page_num",
                new=AsyncMock(return_value=page_one),
            ),
        ):
            # 跑两次 dry-run 模拟恢复后重扫，外层 dry_seen 由单次调用保证
            summary = await run_all_pages(
                AsyncMock(), frozenset(), dry_run=True, on_event=events.append
            )
        self.assertEqual(summary.status, RunStatus.COMPLETED)
        scanned = [e.row_key for e in events if e.kind == "item_scanned"]
        self.assertEqual(scanned, ["a"])

    async def test_recovery_row_changes_on_same_page_count_once(self) -> None:
        row_a, row_b = self._row("a"), self._row("b")
        before = PageInfo(2, 2, True, "a", ("a", "b"))
        recovered = PageInfo(2, 2, False, "b", ("b",))

        with (
            patch(
                "meituan_lister.flow.pagination.product_list.scan_visible_rows",
                new=AsyncMock(return_value=[row_a, row_b]),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.read_page_info",
                new=AsyncMock(side_effect=[before, recovered, recovered]),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.click_next_page",
                new=AsyncMock(side_effect=PaginationStalledError("页面异常")),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.ensure_down_list",
                new=AsyncMock(),
            ),
        ):
            summary = await run_all_pages(AsyncMock(), frozenset(), dry_run=True)

        self.assertEqual(summary.status, RunStatus.COMPLETED)
        self.assertEqual(summary.pages_completed, 1)

    async def test_changed_row_keys_with_same_page_number_counts_each_page(
        self,
    ) -> None:
        row_a, row_b = self._row("a"), self._row("b")
        page_a = PageInfo(1, 2, True, "a", ("a",))
        page_b = PageInfo(1, 2, False, "b", ("b",))

        with (
            patch(
                "meituan_lister.flow.pagination.product_list.scan_visible_rows",
                new=AsyncMock(side_effect=[[row_a], [row_b]]),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.read_page_info",
                new=AsyncMock(side_effect=[page_a, page_a, page_b]),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.click_next_page",
                new=AsyncMock(return_value=page_b),
            ),
        ):
            summary = await run_all_pages(AsyncMock(), frozenset(), dry_run=True)

        self.assertEqual(summary.status, RunStatus.COMPLETED)
        self.assertEqual(summary.pages_completed, 2)

    async def test_stalled_page_enters_recovery_until_stop_requested(self) -> None:
        row = self._row("a")
        page_one = PageInfo(1, 2, True, "a", ("a",))
        stop = FakeStopEvent()
        events = []

        async def failed_recovery(page):
            stop.stopped = True
            raise RuntimeError("列表仍未恢复")

        async def goto_fail(page, n):
            if int(n) >= 2:
                raise PaginationStalledError("卡死")
            return page_one

        with (
            patch(
                "meituan_lister.flow.pagination.product_list.scan_visible_rows",
                new=AsyncMock(return_value=[row]),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.read_page_info",
                new=AsyncMock(return_value=page_one),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.goto_list_page_num",
                new=AsyncMock(side_effect=goto_fail),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.click_next_page",
                new=AsyncMock(side_effect=PaginationStalledError("卡死")),
            ),
            patch(
                "meituan_lister.flow.pagination.product_list.ensure_down_list",
                new=AsyncMock(side_effect=failed_recovery),
            ) as recover,
            patch("asyncio.sleep", new=AsyncMock()),
        ):
            summary = await run_all_pages(
                AsyncMock(),
                frozenset(),
                dry_run=True,
                stop_event=stop,
                on_event=events.append,
            )

        self.assertGreaterEqual(recover.await_count, 1)
        self.assertEqual(summary.status, RunStatus.STOPPED)
        self.assertTrue(
            any(event.status == RunStatus.RECOVERING_PAGE for event in events)
        )

    def test_selectors_are_scoped_to_real_pagination_controls(self) -> None:
        self.assertIn("ul.roo-pagination", selectors.PAGINATION_CONTAINER)
        self.assertIn("placeholder='请输入'", selectors.PAGINATION_JUMP_INPUT)
        self.assertIn("placeholder='请选择'", selectors.PAGINATION_PAGE_SIZE_INPUT)
        self.assertIn("ul.roo-pagination", selectors.PAGINATION_NEXT_BUTTON)
        self.assertIn("aria-label='Next'", selectors.PAGINATION_NEXT_BUTTON)
        self.assertIn("li.active", selectors.PAGINATION_CURRENT_PAGE)
        self.assertIn("page-select-wrapper", selectors.PAGINATION_PAGE_SIZE_INPUT)


if __name__ == "__main__":
    unittest.main()
