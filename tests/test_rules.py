"""业务规则单元测试。"""

import unittest

from _playwright_stub import install_playwright_stub

install_playwright_stub()

from meituan_lister.domain.models import CategoryPath, ListRow
from meituan_lister.domain.rules import (
    CATEGORY_SCOPE_REASON,
    REVIEW_REJECTED_REASON,
    SELECTABLE_CATEGORY_PATHS,
    ProductStatus,
    is_category_scope_target,
    match_leaf,
    target_category_for_title,
)
from meituan_lister.pages.product_list import _parse_status, pick_actionable


class CategoryRuleTests(unittest.TestCase):
    def test_category_path_round_trip_and_selectable_paths(self) -> None:
        path = CategoryPath("日用百货(药)", "日用品", "卫生消杀")
        self.assertEqual(path.display, "日用百货(药) > 日用品 > 卫生消杀")
        self.assertEqual(CategoryPath.parse(path.display), path)
        self.assertIn(path, SELECTABLE_CATEGORY_PATHS)

    def test_target_category_uses_title_recommendation(self) -> None:
        self.assertEqual(
            target_category_for_title("一次性酒精棉片").display,
            "日用百货(药) > 日用品 > 卫生消杀",
        )

    def test_matches_known_category_keywords(self) -> None:
        self.assertEqual(match_leaf("一次性酒精棉片"), "卫生消杀")
        self.assertEqual(match_leaf("医用耳棉签"), "五官用品")
        self.assertEqual(match_leaf("暖贴发热贴"), "保暖用品")

    def test_unknown_product_uses_default_leaf(self) -> None:
        self.assertEqual(match_leaf("家用护理支撑带"), "生活日用")


class ActionableRuleTests(unittest.TestCase):
    def test_sold_out_is_distinct_from_unknown(self) -> None:
        self.assertEqual(_parse_status("已售罄"), ProductStatus.SOLD_OUT)

    def test_only_category_scope_down_row_is_actionable(self) -> None:
        rows = [
            ListRow(
                "A",
                ProductStatus.DOWN,
                True,
                row_key="a",
                down_reasons=(CATEGORY_SCOPE_REASON,),
            ),
            ListRow(
                "B",
                ProductStatus.DOWN,
                False,
                row_key="b",
                down_reasons=(CATEGORY_SCOPE_REASON,),
            ),
            ListRow(
                "C",
                ProductStatus.IN_REVIEW,
                True,
                row_key="c",
                down_reasons=(CATEGORY_SCOPE_REASON,),
            ),
            ListRow(
                "D",
                ProductStatus.REJECTED,
                True,
                row_key="d",
                down_reasons=(REVIEW_REJECTED_REASON,),
            ),
            ListRow(
                "E",
                ProductStatus.DOWN,
                True,
                row_key="",
                down_reasons=(CATEGORY_SCOPE_REASON,),
            ),
            ListRow(
                "F",
                ProductStatus.DOWN,
                True,
                row_key="f",
                down_reasons=(REVIEW_REJECTED_REASON,),
            ),
            ListRow(
                "G",
                ProductStatus.DOWN,
                True,
                row_key="g",
                down_reasons=(CATEGORY_SCOPE_REASON, REVIEW_REJECTED_REASON),
            ),
            ListRow("H", ProductStatus.DOWN, True, row_key="h"),
        ]

        self.assertEqual(
            [row.title for row in pick_actionable(rows)], ["A", "B", "F", "G", "H"]
        )

    def test_category_scope_reason_classifier_is_fail_closed(self) -> None:
        self.assertTrue(is_category_scope_target((CATEGORY_SCOPE_REASON,)))
        self.assertFalse(is_category_scope_target((REVIEW_REJECTED_REASON,)))
        self.assertFalse(
            is_category_scope_target((CATEGORY_SCOPE_REASON, REVIEW_REJECTED_REASON))
        )
        self.assertFalse(is_category_scope_target((CATEGORY_SCOPE_REASON, "未知原因")))
        self.assertFalse(is_category_scope_target(()))


if __name__ == "__main__":
    unittest.main()
