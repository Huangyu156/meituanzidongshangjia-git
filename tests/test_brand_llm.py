"""品牌为空时的大模型识别与本地安全校验测试。"""

import json
import unittest

from _playwright_stub import install_playwright_stub

install_playwright_stub()

from meituan_lister.domain.models import DetailScan, FieldProbe
from meituan_lister.llm.client import LLMResponse
from meituan_lister.llm.rewriter import TitleRewriteError, TitleRewriter
from meituan_lister.pages.edit_form import (
    brand_field_is_empty,
    brand_search_candidates,
)


class _FakeClient:
    configured = True

    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.calls: list[list[dict[str, str]]] = []

    async def chat_json(self, messages, **_kwargs) -> LLMResponse:
        self.calls.append(messages)
        return LLMResponse(
            content=json.dumps(self.payload, ensure_ascii=False),
            model="fake-model",
            request_id="req-1",
            latency_ms=12,
        )


class BrandSuggestionTests(unittest.IsolatedAsyncioTestCase):
    async def test_suggests_brand_that_appears_in_title(self) -> None:
        client = _FakeClient(
            {"brand": "甲品牌", "reason": "标题前缀即品牌", "confidence": 0.9}
        )
        rewriter = TitleRewriter(client)

        suggestion = await rewriter.suggest_brand("甲品牌红糖姜枣茶200g单罐装")

        self.assertEqual(suggestion.brand, "甲品牌")
        self.assertEqual(suggestion.model, "fake-model")
        self.assertFalse(suggestion.needs_manual_review)
        prompt = json.dumps(client.calls[0], ensure_ascii=False)
        self.assertIn("甲品牌红糖姜枣茶200g单罐装", prompt)

    async def test_bracket_brand_is_returned_without_brackets(self) -> None:
        client = _FakeClient({"brand": "乙品牌", "reason": "括号内品牌", "confidence": 0.88})
        rewriter = TitleRewriter(client)

        suggestion = await rewriter.suggest_brand("[乙品牌]医用皮肤护理敷料30g/瓶/盒")

        self.assertEqual(suggestion.brand, "乙品牌")

    async def test_returns_empty_brand_when_title_has_none(self) -> None:
        client = _FakeClient({"brand": "", "reason": "无可识别品牌", "confidence": 0.2})
        rewriter = TitleRewriter(client)

        suggestion = await rewriter.suggest_brand("医用皮肤护理敷料30g/瓶/盒")

        self.assertEqual(suggestion.brand, "")
        self.assertTrue(suggestion.needs_manual_review)

    async def test_rejects_brand_not_present_in_title(self) -> None:
        client = _FakeClient({"brand": "丙品牌", "reason": "猜测", "confidence": 0.9})
        rewriter = TitleRewriter(client)

        with self.assertRaisesRegex(TitleRewriteError, "未在标题中出现"):
            await rewriter.suggest_brand("甲品牌红糖姜枣茶200g单罐装")


class BrandSearchCandidateTests(unittest.TestCase):
    def test_llm_brand_is_searched_first_and_deduplicated(self) -> None:
        self.assertEqual(
            brand_search_candidates("甲品牌红糖姜枣茶200g单罐装", "甲品牌"),
            ("甲品牌",),
        )
        self.assertEqual(
            brand_search_candidates("[甲品牌]晚安胶囊", "甲品牌"),
            ("甲品牌",),
        )

    def test_llm_brand_leads_then_local_fallbacks(self) -> None:
        self.assertEqual(
            brand_search_candidates("[甲品牌]晚安胶囊", "晚安"),
            ("晚安", "甲品牌"),
        )

    def test_without_llm_brand_local_candidates_are_kept(self) -> None:
        self.assertEqual(
            brand_search_candidates("[甲品牌]晚安胶囊", ""),
            ("甲品牌",),
        )


class BrandFieldEmptyTests(unittest.TestCase):
    def test_empty_brand_field_is_detected(self) -> None:
        scan = DetailScan(
            fields=(FieldProbe("品牌", "text", ""),)
        )
        self.assertTrue(brand_field_is_empty(scan))

    def test_filled_brand_field_is_not_empty(self) -> None:
        scan = DetailScan(
            fields=(FieldProbe("品牌", "text", "甲品牌"),)
        )
        self.assertFalse(brand_field_is_empty(scan))

    def test_missing_brand_field_is_not_treated_as_empty(self) -> None:
        self.assertFalse(brand_field_is_empty(DetailScan()))


if __name__ == "__main__":
    unittest.main()
