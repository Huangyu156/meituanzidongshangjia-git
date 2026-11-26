"""类目选择辅助逻辑单元测试。"""

import unittest

from _playwright_stub import install_playwright_stub

install_playwright_stub()

from meituan_lister.pages.category import (
    preferred_category_paths,
    score_category_option,
    searchable_category_keyword,
)
from meituan_lister.domain.models import CategoryPath


class CategoryHelperTests(unittest.TestCase):
    def test_search_keyword_removes_parentheses(self) -> None:
        self.assertEqual(searchable_category_keyword("日用百货(药)"), "日用百货")
        self.assertEqual(searchable_category_keyword("医疗器械（药）"), "医疗器械")
        self.assertEqual(searchable_category_keyword("康复理疗"), "康复理疗")

    def test_preferred_paths_include_full_and_leaf(self) -> None:
        paths = preferred_category_paths("生活日用")
        self.assertIn("日用百货(药) > 日用品 > 生活日用", paths)
        self.assertEqual(paths[-1], "生活日用")

    def test_score_prefers_full_path_over_leaf_only(self) -> None:
        leaf = "生活日用"
        pref = preferred_category_paths(leaf)
        full = "日用百货(药) > 日用品 > 生活日用"
        only = leaf
        s_full = score_category_option(full, leaf, pref)
        s_only = score_category_option(only, leaf, pref)
        self.assertIsNotNone(s_full)
        self.assertIsNotNone(s_only)
        self.assertLess(s_full, s_only)  # type: ignore[arg-type]

    def test_score_rejects_unrelated_category(self) -> None:
        pref = preferred_category_paths("生活日用")
        self.assertIsNone(
            score_category_option("医疗器械(药) > 康复理疗 > 轮椅", "生活日用", pref)
        )

    def test_pressure_belt_full_path_is_supported(self) -> None:
        target = CategoryPath("医疗器械(药)", "康复理疗", "压力带")
        paths = preferred_category_paths(target)
        self.assertEqual(paths[0], "医疗器械(药) > 康复理疗 > 压力带")
        self.assertEqual(
            score_category_option(
                "医疗器械(药) > 康复理疗 > 压力带",
                target.level3,
                paths,
            ),
            0,
        )


if __name__ == "__main__":
    unittest.main()
