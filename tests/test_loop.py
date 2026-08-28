"""当前页循环单元测试。"""

import unittest
from unittest.mock import AsyncMock, patch

from _playwright_stub import install_playwright_stub

install_playwright_stub()

from meituan_lister.domain.models import ListRow, ProcessResult
from meituan_lister.domain.rules import CATEGORY_SCOPE_REASON, Outcome, ProductStatus
from meituan_lister.flow.loop import run_current_page_loop


def _actionable_row(row_key: str) -> ListRow:
    """创建可安全处理的已下架行。"""
    return ListRow(
        f"商品 {row_key}",
        ProductStatus.DOWN,
        True,
        row_key=row_key,
        down_reasons=(CATEGORY_SCOPE_REASON,),
    )


class CurrentPageLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_processes_one_row_then_stops_when_page_is_empty(self) -> None:
        row = _actionable_row("product-a")
        result = ProcessResult("商品 A", Outcome.DONE, message="成功")

        with (
            patch(
                "meituan_lister.flow.loop.product_list.scan_visible_rows",
                new=AsyncMock(side_effect=[[row], [row], []]),
            ),
            patch(
                "meituan_lister.flow.loop.process_one",
                new=AsyncMock(return_value=result),
            ) as process,
            patch(
                "meituan_lister.flow.loop.product_list.ensure_down_list",
                new=AsyncMock(),
            ),
            patch("meituan_lister.flow.loop.append_result"),
            patch("meituan_lister.flow.loop.log_line"),
        ):
            summary = await run_current_page_loop(AsyncMock())

        self.assertEqual(summary.processed, 1)
        self.assertEqual(summary.results, [result])
        self.assertEqual(summary.stop_reason, "当前页无可操作商品")
        process.assert_awaited_once()

    async def test_dry_run_never_processes_a_row(self) -> None:
        row = _actionable_row("product-a")

        with (
            patch(
                "meituan_lister.flow.loop.product_list.scan_visible_rows",
                new=AsyncMock(return_value=[row]),
            ),
            patch(
                "meituan_lister.flow.loop.process_one",
                new=AsyncMock(),
            ) as process,
            patch("meituan_lister.flow.loop.log_line"),
        ):
            summary = await run_current_page_loop(AsyncMock(), dry_run=True)

        self.assertEqual(summary.processed, 0)
        self.assertEqual(summary.stop_reason, "dry_run")
        process.assert_not_awaited()

    async def test_does_not_process_reviewing_or_rejected_rows(self) -> None:
        rows = [
            ListRow("审核中商品", ProductStatus.IN_REVIEW, True),
            ListRow("驳回商品", ProductStatus.REJECTED, True),
        ]

        with (
            patch(
                "meituan_lister.flow.loop.product_list.scan_visible_rows",
                new=AsyncMock(side_effect=[rows, rows]),
            ),
            patch(
                "meituan_lister.flow.loop.process_one",
                new=AsyncMock(),
            ) as process,
            patch("meituan_lister.flow.loop.log_line"),
        ):
            summary = await run_current_page_loop(AsyncMock())

        self.assertEqual(summary.processed, 0)
        self.assertEqual(summary.stop_reason, "当前页无可操作商品")
        process.assert_not_awaited()

    async def test_blocked_item_returns_to_list_and_continues(self) -> None:
        row_a = _actionable_row("a")
        row_b = _actionable_row("b")
        blocked = ProcessResult("阻断商品", Outcome.BLOCKED, message="缺条码")
        done = ProcessResult("成功商品", Outcome.DONE, message="成功")

        with (
            patch(
                "meituan_lister.flow.loop.product_list.scan_visible_rows",
                new=AsyncMock(
                    side_effect=[
                        [row_a, row_b],
                        [row_a, row_b],
                        [row_b],
                        [],
                    ]
                ),
            ),
            patch(
                "meituan_lister.flow.loop.process_one",
                new=AsyncMock(side_effect=[blocked, done]),
            ) as process,
            patch(
                "meituan_lister.flow.loop.product_list.ensure_down_list",
                new=AsyncMock(),
            ) as ensure_list,
            patch("meituan_lister.flow.loop.append_result"),
            patch("meituan_lister.flow.loop.log_line"),
        ):
            summary = await run_current_page_loop(AsyncMock())

        self.assertEqual(summary.processed, 2)
        self.assertEqual(
            [result.outcome for result in summary.results],
            [Outcome.BLOCKED, Outcome.DONE],
        )
        self.assertEqual(process.await_count, 2)
        self.assertEqual(ensure_list.await_count, 2)

    async def test_processes_more_than_fifty_distinct_rows(self) -> None:
        rows = [_actionable_row(str(index)) for index in range(51)]
        results = [
            ProcessResult(row.title, Outcome.DONE, message="成功") for row in rows
        ]

        with (
            patch(
                "meituan_lister.flow.loop.product_list.scan_visible_rows",
                new=AsyncMock(side_effect=[rows, *[rows] * 51, []]),
            ),
            patch(
                "meituan_lister.flow.loop.process_one",
                new=AsyncMock(side_effect=results),
            ) as process,
            patch(
                "meituan_lister.flow.loop.product_list.ensure_down_list",
                new=AsyncMock(),
            ),
            patch("meituan_lister.flow.loop.append_result"),
            patch("meituan_lister.flow.loop.log_line"),
        ):
            summary = await run_current_page_loop(AsyncMock())

        self.assertEqual(summary.processed, 51)
        self.assertEqual(process.await_count, 51)
        self.assertEqual(summary.stop_reason, "当前页无可操作商品")

    async def test_failures_do_not_stop_remaining_candidates(self) -> None:
        rows = [_actionable_row(str(index)) for index in range(4)]
        results = [
            ProcessResult(row.title, Outcome.FAIL, message="页面暂时异常")
            for row in rows[:3]
        ] + [ProcessResult(rows[3].title, Outcome.DONE, message="成功")]

        with (
            patch(
                "meituan_lister.flow.loop.product_list.scan_visible_rows",
                new=AsyncMock(side_effect=[rows, *[rows] * 4, []]),
            ),
            patch(
                "meituan_lister.flow.loop.process_one",
                new=AsyncMock(side_effect=results),
            ) as process,
            patch(
                "meituan_lister.flow.loop.product_list.ensure_down_list",
                new=AsyncMock(),
            ),
            patch("meituan_lister.flow.loop.append_result"),
            patch("meituan_lister.flow.loop.log_line"),
        ):
            summary = await run_current_page_loop(AsyncMock())

        self.assertEqual(summary.processed, 4)
        self.assertEqual(process.await_count, 4)
        self.assertEqual(
            [result.outcome for result in summary.results],
            [Outcome.FAIL, Outcome.FAIL, Outcome.FAIL, Outcome.DONE],
        )


if __name__ == "__main__":
    unittest.main()
