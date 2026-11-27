"""结构化详情扫描与控件处理测试。"""

import html
import os
import unittest
from pathlib import Path

from _playwright_stub import install_playwright_stub

install_playwright_stub()

from meituan_lister.domain.models import CategoryPath, DetailScan, FieldProbe
from meituan_lister.pages.edit_form import (
    brand_candidates,
    brand_option_matches,
    classify_control,
    scan_detail_fields,
    select_medical_device_classification,
    select_origin_domestic,
)


class BrandCandidateTests(unittest.TestCase):
    def test_extracts_bracket_and_latin_brand_tokens(self) -> None:
        self.assertEqual(
            brand_candidates("[甲品牌]晚安胶囊"),
            ("甲品牌",),
        )
        self.assertEqual(
            brand_candidates("AB面膜示例"),
            ("AB",),
        )
        self.assertEqual(
            brand_candidates("【甲品牌】医用固定带"),
            ("甲品牌",),
        )

    def test_does_not_guess_without_source_token(self) -> None:
        self.assertEqual(brand_candidates("左点zdeer鼻炎治疗仪"), ())

    def test_extracts_unbracketed_chinese_brand_before_generic_product(self) -> None:
        self.assertEqual(
            brand_candidates("甲品牌耳背式助听器"),
            ("甲品牌",),
        )
        self.assertEqual(
            brand_candidates("乙品牌妇科护垫巾医用日用卫生巾"),
            ("乙品牌",),
        )
        self.assertEqual(
            brand_candidates("丙品牌红糖姜枣茶200g单罐装"),
            ("丙品牌",),
        )

    def test_english_alias_is_accepted_only_for_unique_search_result(self) -> None:
        self.assertTrue(
            brand_option_matches("ABC", "示例品牌/药品品牌", option_count=1)
        )
        self.assertFalse(
            brand_option_matches("ABC", "示例品牌/药品品牌", option_count=2)
        )
        self.assertTrue(
            brand_option_matches("示例品牌", "示例品牌/药品品牌", option_count=3)
        )
        self.assertFalse(
            brand_option_matches("手术室", "某无关品牌", option_count=1)
        )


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
        self.assertIn("input:not([type='hidden'])", selectors.ORIGIN_INPUT)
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


class ExistingSelectionTests(unittest.IsolatedAsyncioTestCase):
    class _FrameMustNotBeUsed:
        def locator(self, _selector):
            raise AssertionError("已有目标值时不应对字段做任何定位或点击")

    async def test_existing_domestic_origin_is_kept_without_opening_dropdown(
        self,
    ) -> None:
        scan = DetailScan(
            fields=(
                FieldProbe(
                    "产地类型",
                    "select",
                    value="国产",
                    selector_hint="detail-field:1",
                ),
            )
        )
        await select_origin_domestic(self._FrameMustNotBeUsed(), scan)

    async def test_existing_medical_classification_is_kept_without_clicking(
        self,
    ) -> None:
        scan = DetailScan(
            fields=(
                FieldProbe(
                    "医疗器械分类",
                    "select",
                    value="无",
                    selector_hint="detail-field:7",
                ),
            )
        )
        decision = await select_medical_device_classification(
            self._FrameMustNotBeUsed(), scan
        )
        self.assertIsNotNone(decision)
        self.assertEqual(decision.action, "keep_existing")
        self.assertEqual(decision.reason, "无")

    async def test_existing_medical_class_two_is_kept_without_clicking(self) -> None:
        scan = DetailScan(
            fields=(
                FieldProbe(
                    "医疗器械分类",
                    "select",
                    value="Ⅱ类",
                    selector_hint="detail-field:9",
                ),
            )
        )
        decision = await select_medical_device_classification(
            self._FrameMustNotBeUsed(), scan
        )
        self.assertIsNotNone(decision)
        self.assertEqual(decision.action, "keep_existing")
        self.assertEqual(decision.reason, "Ⅱ类")

    async def test_selects_packaging_note_for_empty_required_type(self) -> None:
        from meituan_lister.pages.edit_form import select_required_type_placeholder
        from meituan_lister.pages import selectors as S

        state = {"value": ""}

        class Option:
            @property
            def first(self):
                return self

            async def count(self):
                return 1

            async def click(self, **_kwargs):
                state["value"] = "详见包装"

        class Popup:
            @property
            def first(self):
                return self

            def get_by_text(self, text, exact=False):
                self.assertion = (text, exact)
                return Option()

        class Input:
            @property
            def first(self):
                return self

            async def count(self):
                return 1

            async def click(self, **_kwargs):
                return None

            async def input_value(self):
                return state["value"]

        class Group:
            def locator(self, selector):
                return Input()

        class Groups:
            def nth(self, _index):
                return Group()

        class Frame:
            def locator(self, selector):
                if selector == S.DETAIL_FIELD_GROUP:
                    return Groups()
                if selector == "div.roo-popup:visible":
                    popup = Popup()
                    self.popup = popup
                    return popup
                raise AssertionError(selector)

        scan = DetailScan(
            fields=(
                FieldProbe(
                    "类型",
                    "select",
                    required=True,
                    selector_hint="detail-field:2",
                ),
            )
        )
        frame = Frame()
        decision = await select_required_type_placeholder(frame, scan)

        self.assertEqual(frame.popup.assertion, ("详见包装", True))
        self.assertEqual(decision.action, "select")
        self.assertEqual(decision.reason, "详见包装")

    async def test_existing_non_domestic_origin_is_kept_without_clicking(self) -> None:
        scan = DetailScan(
            fields=(
                FieldProbe(
                    "产地类型",
                    "select",
                    value="进口",
                    selector_hint="detail-field:1",
                ),
            )
        )
        decision = await select_origin_domestic(self._FrameMustNotBeUsed(), scan)
        self.assertIsNotNone(decision)
        self.assertEqual(decision.action, "keep_existing")
        self.assertEqual(decision.reason, "进口")


class LiveLikeDetailScanTests(unittest.IsolatedAsyncioTestCase):
    async def test_width_zero_group_is_scanned_without_generic_wrapper_errors(
        self,
    ) -> None:
        """复刻真实 DOM：组宽 0、通用 wrapper、隐藏组和真实错误共存。"""
        from playwright.async_api import async_playwright

        inner = """
        <style>
          body { margin: 0; font: 14px sans-serif; }
          ._category-attr-list_x { width: 620px; }
          .form-group {
            display: flex;
            width: 0;
            height: 48px;
            margin: 0;
            overflow: visible;
          }
          .hidden-group { display: none; }
          .form-group-content { flex: 0 0 500px; width: 500px; height: 46px; }
          .control { width: 320px; height: 32px; box-sizing: border-box; }
          ._error-message_abc { color: #f00; height: 18px; }
          #row_id_category input { width: 300px; height: 30px; }
        </style>
        <div id="row_id_category">
          <input class="roo-input" value="医疗器械(药) &gt; 居家护理 &gt; 创口护理">
        </div>
        <div class="_category-attr-list_x">
          <div class="form-group hidden-group">
            <label class="control-label">隐藏字段</label>
            <div class="form-group-content">
              <input class="control" placeholder="请输入">
            </div>
          </div>
          <div class="form-group">
            <label class="control-label"><i class="required">*</i>产地类型</label>
            <div class="form-group-content">
              <div class="_error-message-wrapper_1x0sa_1">
                <input class="control" placeholder="请选择" value="国产" disabled>
              </div>
            </div>
          </div>
          <div class="form-group">
            <label class="control-label"><i class="required">*</i>产品名称</label>
            <div class="form-group-content">
              <div class="_error-message-wrapper_1x0sa_1">
                <input class="control" placeholder="请输入">
              </div>
            </div>
          </div>
          <div class="form-group">
            <label class="control-label">包装说明</label>
            <div class="form-group-content">
              <div class="_error-message-wrapper_1x0sa_1">
                <textarea class="control" placeholder="请输入"></textarea>
                <div class="_error-message_abc">请填写包装说明</div>
              </div>
            </div>
          </div>
        </div>
        """
        document = (
            '<!doctype html><html><body>'
            f'<iframe id="content" srcdoc="{html.escape(inner, quote=True)}"></iframe>'
            "</body></html>"
        )

        playwright = await async_playwright().start()
        browser = None
        try:
            expected = Path(playwright.chromium.executable_path)
            executable = expected if expected.is_file() else None
            if executable is None:
                cache = Path(
                    os.environ.get("LOCALAPPDATA", "")
                ) / "ms-playwright"
                candidates = sorted(
                    cache.glob("chromium-*/chrome-win64/chrome.exe"),
                    reverse=True,
                )
                executable = candidates[0] if candidates else None
            if executable is None:
                self.skipTest("本地 Chromium 不可用")
            try:
                browser = await playwright.chromium.launch(
                    headless=True,
                    executable_path=str(executable),
                )
            except Exception as exc:  # noqa: BLE001
                self.skipTest(f"本地 Chromium 不可用: {exc}")
            page = await browser.new_page()
            await page.set_content(document)
            frame = page.frame_locator("#content").first
            groups = frame.locator(
                "div[class*='_category-attr-list_'] div.form-group"
            )

            metrics = await groups.nth(1).evaluate(
                """(node) => {
                  const rect = node.getBoundingClientRect();
                  return { width: rect.width, height: rect.height };
                }"""
            )
            self.assertEqual(metrics["width"], 0)
            self.assertGreater(metrics["height"], 0)

            scan = await scan_detail_fields(frame, "spu-1", "测试商品")
        finally:
            if browser is not None:
                await browser.close()
            await playwright.stop()

        self.assertEqual(
            [field.label for field in scan.fields],
            ["产地类型", "产品名称", "包装说明"],
        )
        self.assertEqual(scan.fields[0].value, "国产")
        self.assertEqual(scan.fields[0].error_texts, ())
        self.assertEqual(scan.fields[1].selector_hint, "detail-field:2")
        self.assertTrue(scan.fields[1].required)
        self.assertTrue(scan.fields[2].is_red)
        self.assertEqual(scan.fields[2].error_texts, ("请填写包装说明",))
        self.assertEqual(
            scan.current_category,
            CategoryPath("医疗器械(药)", "居家护理", "创口护理"),
        )


if __name__ == "__main__":
    unittest.main()
