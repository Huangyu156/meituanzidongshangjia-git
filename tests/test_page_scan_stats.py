"""候选清单及页面统计测试。"""

import unittest

from meituan_lister.domain.models import ListRow
from meituan_lister.domain.rules import (
    CATEGORY_SCOPE_REASON,
    REVIEW_REJECTED_REASON,
    ProductStatus,
)
from meituan_lister.flow.pagination import _page_scan_stats
from meituan_lister.pages.product_list import pick_actionable


class PageScanStatsTests(unittest.TestCase):
    def test_candidates_only_require_down_and_stable_key(self):
        rows = [
            ListRow("无按钮", ProductStatus.DOWN, False, row_key="one"),
            ListRow("无原因", ProductStatus.DOWN, True, row_key="two"),
            ListRow("无主键", ProductStatus.DOWN, True),
            ListRow("审核", ProductStatus.REJECTED, True, row_key="three"),
        ]
        self.assertEqual([row.row_key for row in pick_actionable(rows)], ["one", "two"])

    def test_stats_captures_reason_and_dedup_details(self):
        rows = [
            ListRow(
                "经营",
                ProductStatus.DOWN,
                True,
                row_key="one",
                down_reasons=(CATEGORY_SCOPE_REASON,),
            ),
            ListRow(
                "审核",
                ProductStatus.DOWN,
                False,
                row_key="two",
                down_reasons=(REVIEW_REJECTED_REASON,),
            ),
            ListRow("缺键", ProductStatus.DOWN, False),
        ]
        stats = _page_scan_stats(rows, pick_actionable(rows), {"one"})
        self.assertEqual(stats.visible_rows, 3)
        self.assertEqual(stats.down_rows, 3)
        self.assertEqual(stats.down_missing_row_key, 1)
        self.assertEqual(stats.with_row_uplist, 1)
        self.assertEqual(stats.without_row_uplist, 2)
        self.assertEqual(stats.category_scope_reasons, 1)
        self.assertEqual(stats.review_reasons, 1)
        self.assertEqual(stats.candidates_before_dedup, 2)
        self.assertEqual(stats.added, 1)
        self.assertEqual(stats.duplicates, 1)
        self.assertEqual(stats.hard_excluded, 1)

    def test_stats_deduplicates_repeated_keys_within_the_same_page(self):
        rows = [
            ListRow("首次", ProductStatus.DOWN, False, row_key="same"),
            ListRow("重复", ProductStatus.DOWN, True, row_key="same"),
            ListRow("新增", ProductStatus.DOWN, False, row_key="new"),
        ]

        stats = _page_scan_stats(rows, pick_actionable(rows), set())

        self.assertEqual(stats.candidates_before_dedup, 3)
        self.assertEqual(stats.added, 2)
        self.assertEqual(stats.duplicates, 1)
