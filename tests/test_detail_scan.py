"""结构化详情扫描与控件处理测试。"""

import unittest

from _playwright_stub import install_playwright_stub

install_playwright_stub()

from meituan_lister.domain.models import CategoryPath, DetailScan, FieldProbe
from meituan_lister.pages.edit_form import classify_control


class ControlClassificationTests(unittest.TestCase):
    def test_classifies_supported_controls_in_safe_order(self) -> None:
        cases = [
            ({"readonly": True, "tag": "input"}, "readonly"),
            ({"disabled": True, "tag": "input"}, "readonly"),
            ({"type": "file"}, "upload"),
            ({"classes": "roo-upload"}, "upload"),
            ({"type": "radio"}, "radio"),
            ({"type": "checkbox"}, "checkbox"),
            ({"classes": "roo-cascader"}, "cascader"),
            ({"placeholder": "请选择", "tag": "input"}, "select"),
            ({"classes": "roo-selector", "tag": "input"}, "select"),
            ({"tag": "textarea"}, "textarea"),
            ({"tag": "input", "type": "text"}, "text"),
            ({"tag": "div"}, "unknown"),
        ]
        for metadata, expected in cases:
            with self.subTest(metadata=metadata):
                self.assertEqual(classify_control(metadata), expected)
    def test_origin_controls_are_explicitly_configured(self) -> None:
        from meituan_lister.pages import selectors as selectors

        self.assertIn("label.control-label", selectors.ORIGIN_GROUP)
        self.assertIn("label.control-label", selectors.ORIGIN_LABEL)
        self.assertIn("placeholder='请选择'", selectors.ORIGIN_INPUT)
        self.assertIn("国产", selectors.ORIGIN_OPTION)
    def test_origin_selection_requires_scanned_field(self) -> None:
        from meituan_lister.pages import edit_form

        self.assertIn("scan", edit_form.select_origin_domestic.__annotations__)


class DetailModelTests(unittest.TestCase):
    def test_red_fields_are_derived(self) -> None:
        path = CategoryPath("日用百货(药)", "日用品", "卫生消杀")
        scan = DetailScan(
            product_key="1",
            title="酒精棉",
            current_category=path,
            target_category=path,
            fields=(
                FieldProbe("生产企业", "text", is_red=True),
                FieldProbe("可选说明", "text"),
            ),
        )
        self.assertEqual([field.label for field in scan.red_fields], ["生产企业"])


if __name__ == "__main__":
    unittest.main()
