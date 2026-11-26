"""安全约束的 TDD 红灯测试。"""

import unittest
from unittest.mock import ANY, AsyncMock, call, patch

from _playwright_stub import install_playwright_stub

install_playwright_stub()

import main
from meituan_lister.browser.cdp import find_merchant_page
from meituan_lister.domain.models import ListRow, ProcessResult, RunStatus, RunSummary
from meituan_lister.domain.rules import CATEGORY_SCOPE_REASON, Outcome, ProductStatus
from meituan_lister.flow.list_one import process_one
from meituan_lister.flow.loop import run_current_page_loop
from meituan_lister.pages import edit_form, product_list
from meituan_lister.pages import selectors as S
from meituan_lister.pages.product_list import pick_actionable, pick_uplist_candidates


class SelectorReadinessTests(unittest.TestCase):
    def test_validate_ready_rejects_when_selector_gate_is_false(self) -> None:
        with patch.object(S, "SELECTORS_READY", False):
            with self.assertRaises(RuntimeError):
                S.validate_ready()

    def test_validate_ready_rejects_true_gate_with_missing_required_selector(
        self,
    ) -> None:
        with (
            patch.object(S, "SELECTORS_READY", True),
            patch.object(S, "LIST_CONTAINER", ""),
        ):
            with self.assertRaisesRegex(RuntimeError, "LIST_CONTAINER"):
                S.validate_ready()


class CommandSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_invocation_rejects_before_connecting_cdp(self) -> None:
        with patch("main.attach_browser", new=AsyncMock()) as attach_browser:
            with self.assertRaises(RuntimeError):
                await main.amain([])

        attach_browser.assert_not_awaited()

    async def test_execute_rejects_unready_selectors_before_connecting_cdp(
        self,
    ) -> None:
        with (
            patch.object(S, "SELECTORS_READY", False),
            patch("main.attach_browser", new=AsyncMock()) as attach_browser,
        ):
            with self.assertRaises(RuntimeError):
                await main.amain(["--execute"])

        attach_browser.assert_not_awaited()

    async def test_dry_run_runs_all_pages_without_max_items(self) -> None:
        summary = RunSummary(
            processed=3,
            done=2,
            blocked=1,
            pages_completed=2,
            stop_reason="全部分页处理完成",
            status=RunStatus.COMPLETED,
        )
        playwright = AsyncMock()
        page = AsyncMock()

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
            patch(
                "main.run_all_pages", new=AsyncMock(return_value=summary)
            ) as run_all_pages,
        ):
            exit_code = await main.amain(
                ["--dry-run", "--categories", "日用百货(药) > 日用品 > 生活日用"]
            )

        self.assertEqual(exit_code, 0)
        self.assertEqual(
            run_all_pages.await_args.kwargs["selected_categories"],
            frozenset(main.SELECTABLE_CATEGORY_PATHS[:1]),
        )
        self.assertTrue(run_all_pages.await_args.kwargs["dry_run"])
        self.assertNotIn("max_items", run_all_pages.await_args.kwargs)

    async def test_execute_requires_explicit_max_before_connecting_cdp(self) -> None:
        categories = "日用百货(药) > 日用品 > 生活日用"
        with patch("main.attach_browser", new=AsyncMock()) as attach_browser:
            with self.assertRaisesRegex(RuntimeError, "--max"):
                await main.amain(["--execute", "--categories", categories])

        attach_browser.assert_not_awaited()

    async def test_execute_passes_explicit_max_to_processing(self) -> None:
        categories = "日用百货(药) > 日用品 > 生活日用"
        summary = RunSummary(
            status=RunStatus.COMPLETED, stop_reason="达到安全处理上限 1 个"
        )
        playwright = AsyncMock()
        page = AsyncMock()
        with (
            patch.object(S, "validate_ready"),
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
            patch(
                "main.run_all_pages", new=AsyncMock(return_value=summary)
            ) as run_all_pages,
        ):
            exit_code = await main.amain(
                ["--execute", "--max", "1", "--categories", categories]
            )

        self.assertEqual(exit_code, 0)
        self.assertEqual(run_all_pages.await_args.kwargs["max_items"], 1)

    def test_max_rejects_zero_negative_and_non_integer(self) -> None:
        categories = "日用百货(药) > 日用品 > 生活日用"
        for value in ("0", "-1", "abc"):
            with self.assertRaises(SystemExit):
                main.build_parser().parse_args(
                    ["--execute", "--max", value, "--categories", categories]
                )

    async def test_cli_stops_before_scanning_when_login_requires_human_action(
        self,
    ) -> None:
        playwright = AsyncMock()
        page = AsyncMock()
        with (
            patch(
                "main.attach_browser",
                new=AsyncMock(return_value=(playwright, object())),
            ),
            patch("main.find_merchant_page", new=AsyncMock(return_value=page)),
            patch(
                "main.product_list.assert_authenticated_ready",
                new=AsyncMock(
                    side_effect=product_list.ManualAccessRequiredError("请人工完成登录")
                ),
            ),
            patch("main.run_all_pages", new=AsyncMock()) as run_all_pages,
        ):
            exit_code = await main.amain(
                ["--dry-run", "--categories", "日用百货(药) > 日用品 > 生活日用"]
            )

        self.assertEqual(exit_code, 2)
        run_all_pages.assert_not_awaited()


class ProcessOneSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_process_one_skips_reviewing_row_without_page_action(self) -> None:
        row = ListRow("审核中商品", ProductStatus.IN_REVIEW, True)

        with patch(
            "meituan_lister.flow.list_one._repair_and_uplist", new=AsyncMock()
        ) as repair:
            result = await process_one(object(), row)

        self.assertEqual(result.outcome, Outcome.SKIP)
        repair.assert_not_awaited()

    async def test_process_one_skips_rejected_row_without_page_action(self) -> None:
        row = ListRow("审核驳回商品", ProductStatus.REJECTED, True)

        with patch(
            "meituan_lister.flow.list_one._repair_and_uplist", new=AsyncMock()
        ) as repair:
            result = await process_one(object(), row)

        self.assertEqual(result.outcome, Outcome.SKIP)
        repair.assert_not_awaited()

    async def test_process_one_skips_down_row_without_row_level_uplist(self) -> None:
        row = ListRow("无行级上架商品", ProductStatus.DOWN, False)

        with patch(
            "meituan_lister.flow.list_one._repair_and_uplist", new=AsyncMock()
        ) as repair:
            result = await process_one(object(), row)

        self.assertEqual(result.outcome, Outcome.SKIP)
        repair.assert_not_awaited()


class UplistCandidateSafetyTests(unittest.TestCase):
    def test_downlist_phase_excludes_rejected_and_in_review_rows(self) -> None:
        rows = [
            ListRow("已下架商品", ProductStatus.DOWN, True, row_key="down-1"),
            ListRow("审核驳回商品", ProductStatus.REJECTED, False, row_key="rejected-1"),
            ListRow("审核中商品", ProductStatus.IN_REVIEW, False, row_key="review-1"),
        ]

        candidates = pick_uplist_candidates(rows)

        self.assertEqual([row.title for row in candidates], ["已下架商品"])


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


class MerchantPageSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_merchant_title_on_untrusted_domain_is_rejected(self) -> None:
        page = FakePage("美团商家后台", "https://example.com/merchant")

        with self.assertRaises(RuntimeError):
            await find_merchant_page(FakeBrowser([page]))

        self.assertFalse(page.brought_to_front)


class PresenceLocator:
    def __init__(self, visible: bool) -> None:
        self.visible = visible

    @property
    def first(self) -> "PresenceLocator":
        return self

    async def count(self) -> int:
        return int(self.visible)

    async def is_visible(self) -> bool:
        return self.visible


class ListContextPage:
    def __init__(self, visible_selectors: dict[str, bool], url: str = "") -> None:
        self.visible_selectors = visible_selectors
        self.url = url

    @property
    def first(self) -> "ListContextPage":
        return self

    def frame_locator(self, _selector: str) -> "ListContextPage":
        return self

    def locator(self, selector: str) -> PresenceLocator:
        return PresenceLocator(self.visible_selectors.get(selector, False))


class DownListContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_empty_url_rejects_active_down_tab_and_list_container(self) -> None:
        page = ListContextPage({"#list": True, ".down-filter.selected": True})

        with patch.multiple(
            S,
            LIST_CONTAINER="#list",
            DOWN_FILTER_SELECTED=".down-filter.selected",
        ):
            with self.assertRaisesRegex(RuntimeError, "缺少商品列表路由"):
                await product_list.assert_down_list_ready(page)

    async def test_down_list_ready_rejects_missing_list_container(self) -> None:
        page = ListContextPage({"#list": False, ".down-filter.selected": True})

        with patch.multiple(
            S,
            LIST_CONTAINER="#list",
            DOWN_FILTER="#down-filter",
            DOWN_FILTER_SELECTED=".down-filter.selected",
        ):
            assert_down_list_ready = getattr(product_list, "assert_down_list_ready")
            with self.assertRaises(RuntimeError):
                await assert_down_list_ready(page)

    async def test_down_list_ready_rejects_unconfirmed_down_filter(self) -> None:
        page = ListContextPage({"#list": True, ".down-filter.selected": False})

        with patch.multiple(
            S,
            LIST_CONTAINER="#list",
            DOWN_FILTER="#down-filter",
            DOWN_FILTER_SELECTED=".down-filter.selected",
        ):
            assert_down_list_ready = getattr(product_list, "assert_down_list_ready")
            with self.assertRaises(RuntimeError):
                await assert_down_list_ready(page)

    async def test_url_without_status_and_rows_rejects_unselected_filter(self) -> None:
        page = ListContextPage(
            {"#list": True, "tr": True, ".down-filter.selected": False},
            "https://yiyao.meituan.com/main/frame#/page/product/list/single",
        )

        with patch.multiple(
            S,
            LIST_ROW="tr",
            LIST_CONTAINER="#list",
            DOWN_FILTER_SELECTED=".down-filter.selected",
        ):
            with self.assertRaises(RuntimeError):
                await product_list.assert_down_list_ready(page)

    async def test_status_two_url_with_list_container_confirms_down_list(self) -> None:
        page = ListContextPage(
            {"#list": True},
            "https://yiyao.meituan.com/main/frame#/page/product/list/single?status=2",
        )

        with patch.multiple(S, LIST_CONTAINER="#list"):
            await product_list.assert_down_list_ready(page)

    async def test_url_without_status_accepts_selected_filter(self) -> None:
        page = ListContextPage(
            {"#list": True, "tr": True, ".down-filter.selected": True},
            "https://yiyao.meituan.com/main/frame#/page/product/list/single",
        )

        with patch.multiple(
            S,
            LIST_ROW="tr",
            LIST_CONTAINER="#list",
            DOWN_FILTER_SELECTED=".down-filter.selected",
        ):
            await product_list.assert_down_list_ready(page)

    async def test_status_two_url_without_list_container_is_rejected(self) -> None:
        page = ListContextPage(
            {"#list": False},
            "https://yiyao.meituan.com/main/frame#/page/product/list/single?status=2",
        )

        with patch.multiple(S, LIST_CONTAINER="#list"):
            with self.assertRaisesRegex(RuntimeError, "列表容器"):
                await product_list.assert_down_list_ready(page)

    async def test_verify_absent_propagates_unconfirmed_down_list_context(self) -> None:
        page = AsyncMock()
        with (
            patch(
                "meituan_lister.pages.product_list.reload_and_get_frame",
                new=AsyncMock(),
            ),
            patch(
                "meituan_lister.pages.product_list.ensure_down_list",
                new=AsyncMock(side_effect=RuntimeError("未确认已下架")),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "未确认已下架"):
                await product_list.verify_absent(page, row_key="spu-1")


class RowIdentityTests(unittest.IsolatedAsyncioTestCase):
    def test_list_row_exposes_stable_row_key(self) -> None:
        row = ListRow("商品 A", ProductStatus.DOWN, True, row_key="product-123")

        self.assertEqual(row.row_key, "product-123")

    def test_actionable_row_without_row_key_is_excluded(self) -> None:
        row = ListRow("商品 A", ProductStatus.DOWN, True, row_key="")

        self.assertEqual(pick_actionable([row]), [])

    async def test_loop_processes_same_title_rows_with_distinct_row_keys(self) -> None:
        first = ListRow(
            "同名商品",
            ProductStatus.DOWN,
            True,
            row_key="product-1",
            down_reasons=(CATEGORY_SCOPE_REASON,),
        )
        second = ListRow(
            "同名商品",
            ProductStatus.DOWN,
            True,
            row_key="product-2",
            down_reasons=(CATEGORY_SCOPE_REASON,),
        )
        first_result = ProcessResult("同名商品", Outcome.DONE, message="第一行完成")
        second_result = ProcessResult("同名商品", Outcome.DONE, message="第二行完成")
        page = object()

        with (
            patch(
                "meituan_lister.flow.loop.product_list.scan_visible_rows",
                new=AsyncMock(
                    side_effect=[[first, second], [first, second], [second], []]
                ),
            ),
            patch(
                "meituan_lister.flow.loop.process_one",
                new=AsyncMock(side_effect=[first_result, second_result]),
            ) as process_one_mock,
            patch(
                "meituan_lister.flow.loop.product_list.ensure_down_list",
                new=AsyncMock(),
            ),
            patch("meituan_lister.flow.loop.append_result"),
            patch("meituan_lister.flow.loop.log_line"),
        ):
            summary = await run_current_page_loop(page)

        self.assertEqual(summary.processed, 2)
        self.assertEqual(
            process_one_mock.await_args_list,
            [call(page, first), call(page, second)],
        )


class RequiredFieldClassificationTests(unittest.TestCase):
    def test_safe_required_selector_excludes_choice_inputs(self) -> None:
        selector = S.SAFE_REQUIRED_INPUT

        self.assertNotIn("input.roo-input,", selector)
        self.assertIn("input.roo-input:not([placeholder='请选择'])", selector)
        self.assertIn("input[type='text']:not([placeholder='请选择'])", selector)

    def _classify(self, label: str, name: str) -> str:
        classify_required_field = getattr(edit_form, "classify_required_field")
        return classify_required_field(label, name)

    def test_generic_placeholder_uses_row_label_instead(self) -> None:
        resolve_label = getattr(edit_form, "resolve_required_field_label")

        self.assertEqual(
            resolve_label(
                placeholder="仅支持输入中文、字母、数字、标点符号(含表情)",
                row_label="生产企业",
            ),
            "生产企业",
        )

    def test_generic_placeholder_without_row_label_is_not_a_field_name(self) -> None:
        resolve_label = getattr(edit_form, "resolve_required_field_label")

        self.assertEqual(
            resolve_label(placeholder="仅支持输入中文、字母、数字、标点符号(含表情)"),
            "",
        )

    def test_classifies_upc_as_ignored(self) -> None:
        self.assertEqual(self._classify("UPC", "upc"), "ignored")

    def test_classifies_barcode_as_ignored(self) -> None:
        self.assertEqual(self._classify("条码", "barcode"), "ignored")

    def test_classifies_brand_as_ignored_for_separate_selection(self) -> None:
        self.assertEqual(self._classify("品牌", "brand"), "ignored")

    def test_classifies_requested_text_fields_as_safe_autofill(self) -> None:
        for label in (
            "产品名称",
            "批准文号",
            "生产企业",
            "生产厂家",
            "生产厂商",
            "使用方法",
            "使用说明",
            "用法用量",
            "有效期",
            "贮藏",
            "储藏",
            "储存",
            "产品储存条件",
        ):
            with self.subTest(label=label):
                self.assertEqual(self._classify(label, ""), "safe_autofill")

    def test_classifies_unknown_required_text_field_as_safe_autofill(self) -> None:
        self.assertEqual(
            self._classify("未知必填项", "unknown_required"), "safe_autofill"
        )

    def test_classifies_explicit_package_note_as_safe_autofill(self) -> None:
        self.assertEqual(self._classify("包装说明", "package_note"), "safe_autofill")


if __name__ == "__main__":
    unittest.main()
