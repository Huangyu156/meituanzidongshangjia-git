"""新流程：审核报错、上架弹窗、标题校验与大模型客户端。"""

import asyncio
import json
import unittest
from unittest.mock import ANY, AsyncMock, patch

from _playwright_stub import install_playwright_stub

install_playwright_stub()

from meituan_lister.domain.models import (
    AuditIssueCode,
    AuditIssue,
    DetailScan,
    FieldProbe,
    ListRow,
    ProcessResult,
    ProcessingDecision,
    RunStatus,
    RunSummary,
    SpecType,
    TitleRewriteResult,
    UplistOutcome,
    UplistResult,
)
from meituan_lister.domain.rules import (
    Outcome,
    ProductStatus,
    SPEC_MULTI_CATEGORY,
    SPEC_SINGLE_CATEGORY,
)
from meituan_lister.llm.client import LLMClient, LLMError, LLMResponse
from meituan_lister.llm.config import LLMConfig
from meituan_lister.llm.rewriter import TitleRewriteError, TitleRewriter, validate_title_rewrite

from meituan_lister.flow import repair as repair_flow
from meituan_lister.flow import uplist_first
from meituan_lister.pages.audit import (
    dedupe_issues,
    has_stacking_issue,
    parse_audit_text,
)
from meituan_lister.pages import edit_form, product_list
from meituan_lister.pages.edit_form import ManualRequiredError
from meituan_lister.pages.product_list import (
    _extract_audit_row_fields,
    _strip_title_status_prefix,
    detect_spec_type,
    parse_uplist_modal_text,
)


class UplistPopupTests(unittest.TestCase):
    def test_failure_popup_parses_reason_and_product(self) -> None:
        text = (
            "提示\n"
            "共需上架1个,上架成功0个,上架失败1个:\n"
            "「商品由于维护频次过低被下架，请点击编辑检查一遍商品信息后进行上架」"
            "1个，涉及商品：示例商品 20g\n"
            "确定"
        )
        result = parse_uplist_modal_text(text)

        self.assertEqual(result.outcome, UplistOutcome.FAILED)
        self.assertEqual((result.total, result.success, result.fail), (1, 0, 1))
        self.assertIn("维护频次过低", result.reason)
        self.assertEqual(result.affected_count, 1)
        self.assertIn("示例商品", result.product_titles[0])
        self.assertNotIn("确定", result.product_titles[0])

    def test_success_popup(self) -> None:
        result = parse_uplist_modal_text("共需上架1个,上架成功1个,上架失败0个")
        self.assertEqual(result.outcome, UplistOutcome.SUCCESS)

    def test_toast_success_without_counts_is_success(self) -> None:
        result = parse_uplist_modal_text("商品上架成功～")
        self.assertEqual(result.outcome, UplistOutcome.SUCCESS)
        self.assertEqual((result.total, result.success, result.fail), (1, 1, 0))

    def test_unknown_popup_does_not_guess(self) -> None:
        result = parse_uplist_modal_text("上架处理中")
        self.assertEqual(result.outcome, UplistOutcome.UNKNOWN)

    def test_multi_item_popup_is_not_treated_as_single_item_result(self) -> None:
        result = parse_uplist_modal_text(
            "共需上架2个,上架成功1个,上架失败1个"
        )
        self.assertEqual(result.outcome, UplistOutcome.UNKNOWN)


class AuditParserTests(unittest.TestCase):
    def test_splits_all_numbered_errors_and_finds_stacking(self) -> None:
        text = (
            "审核驳回 立即下架\n"
            "1. 触发{商品信息存在堆砌或蹭词的问题}问题，请您检查并在后续的商品管理中注意规避\n"
            "2. 商品类目与属性不匹配，请修改\n"
            "3. 商品图片不合规\n"
            "SPUID: 123456"
        )
        issues = parse_audit_text(text, source="list_row")

        self.assertEqual(len(issues), 3)
        self.assertTrue(has_stacking_issue(issues))
        self.assertEqual(issues[0].code, AuditIssueCode.STACKING_KEYWORD)

    def test_dedupes_same_issue_from_two_sources(self) -> None:
        text = "1. 触发{商品信息存在堆砌或蹭词的问题}问题"
        a = parse_audit_text(text, source="list_row")
        b = parse_audit_text(text, source="edit_banner")
        merged = dedupe_issues((*a, *b))
        self.assertEqual(len(merged), 1)


class TitleRewriteValidationTests(unittest.TestCase):
    ORIGINAL = (
        "【甲品牌】医用固定带甲品牌石墨烯护肘户外运动护肘网球肘"
        "透气运动护具关节防寒护臂护肘套"
    )

    def test_example_rewrite_is_valid(self) -> None:
        rewritten = "【甲品牌】石墨烯医用固定带 护肘护臂套 透气防寒"
        self.assertEqual(validate_title_rewrite(self.ORIGINAL, rewritten), [])

    def test_too_long_rewrite_is_rejected(self) -> None:
        errors = validate_title_rewrite(self.ORIGINAL, "超" * 46)
        self.assertTrue(any("45" in error for error in errors))

    def test_marketing_bracket_is_not_treated_as_a_product_brand(self) -> None:
        errors = validate_title_rewrite(
            "【医院同款】医用颈托颈椎固定支具成人儿童",
            "医用颈托颈椎固定支具成人儿童",
        )
        self.assertEqual(errors, [])

    def test_missing_brand_is_rejected(self) -> None:
        errors = validate_title_rewrite(self.ORIGINAL, "石墨烯医用固定带 护肘护臂套")
        self.assertTrue(any("品牌" in error for error in errors))


class _FakeLLMClient:
    def __init__(self, content: str) -> None:
        self.content = content

    async def chat_json(self, messages, **_kwargs):
        return LLMResponse(
            content=self.content,
            request_id="req-1",
            model="fake-model",
            latency_ms=12,
        )


class TitleRewriterTests(unittest.IsolatedAsyncioTestCase):
    async def test_rewriter_parses_json_and_returns_result(self) -> None:
        original = "【甲品牌】医用固定带甲品牌石墨烯护肘户外运动护肘网球肘透气运动护具"
        client = _FakeLLMClient(
            json.dumps(
                {
                    "rewritten_title": "【甲品牌】石墨烯医用固定带 护肘护臂套 透气防寒",
                    "removed_terms": ["重复品牌"],
                    "reason": "去重",
                    "confidence": 0.9,
                },
                ensure_ascii=False,
            )
        )
        result = await TitleRewriter(client).rewrite(original)
        self.assertEqual(result.rewritten_title, "【甲品牌】石墨烯医用固定带 护肘护臂套 透气防寒")
        self.assertEqual(result.request_id, "req-1")

    async def test_rewriter_rejects_invalid_model_output(self) -> None:
        client = _FakeLLMClient(
            json.dumps({"rewritten_title": "丢失品牌的标题"}, ensure_ascii=False)
        )
        with self.assertRaises(TitleRewriteError):
            await TitleRewriter(client).rewrite("【甲品牌】医用固定带 20g")


class LLMClientContractTests(unittest.TestCase):
    def test_request_uses_bearer_and_parses_choices(self) -> None:
        captured = {}

        def fake_post(url, headers, payload, timeout):
            captured.update(
                url=url,
                headers=headers,
                payload=payload,
                timeout=timeout,
            )
            return (
                {
                    "id": "req-9",
                    "model": "fake-model",
                    "choices": [{"message": {"content": '{"ok":true}'}}],
                },
                {"x-request-id": "req-9"},
            )

        config = LLMConfig(
            enabled=True,
            base_url="https://api.example.com/v1",
            model="fake-model",
            api_key="secret",
        )
        client = LLMClient(config, post_json=fake_post)
        response = asyncio.run(
            client.chat_json([{"role": "user", "content": "hi"}])
        )

        self.assertEqual(captured["url"], "https://api.example.com/v1/chat/completions")
        self.assertEqual(captured["headers"]["Authorization"], "Bearer secret")
        self.assertEqual(captured["payload"]["model"], "fake-model")
        self.assertEqual(response.request_id, "req-9")
        self.assertEqual(response.content, '{"ok":true}')

    def test_reasoning_effort_is_sent_when_configured(self) -> None:
        captured = {}

        def fake_post(_url, _headers, payload, _timeout):
            captured.update(payload)
            return (
                {"choices": [{"message": {"content": '{"ok":true}'}}]},
                {},
            )

        config = LLMConfig(
            enabled=True,
            base_url="https://api.example.com/v1",
            model="fake-model",
            reasoning_effort="none",
            api_key="secret",
        )
        client = LLMClient(config, post_json=fake_post)
        asyncio.run(client.chat_json([{"role": "user", "content": "hi"}]))

        self.assertEqual(captured["reasoning_effort"], "none")

    def test_dead_env_proxy_falls_back_to_direct_and_caches(self) -> None:
        from meituan_lister.llm import client as client_module

        calls = []

        def fake_post_once(_request, _timeout, *, opener):
            calls.append(opener)
            if len(calls) == 1:
                raise client_module.urllib.error.URLError("proxy refused")
            return ({"choices": [{"message": {"content": "OK"}}]}, {})

        old_direct = client_module._DIRECT_MODE
        client_module._DIRECT_MODE = False
        try:
            with (
                patch.object(
                    client_module, "_env_proxy_configured", return_value=True
                ),
                patch.object(
                    LLMClient, "_post_once", side_effect=fake_post_once
                ),
            ):
                body, _headers = LLMClient._default_post_json(
                    "https://api.example.com/v1/chat/completions",
                    {"Content-Type": "application/json"},
                    {"model": "fake-model"},
                    5,
                )
            self.assertEqual(body["choices"][0]["message"]["content"], "OK")
            self.assertEqual(len(calls), 2)
            self.assertIsNone(calls[0])
            self.assertIsNotNone(calls[1])
            self.assertTrue(client_module._DIRECT_MODE)
        finally:
            client_module._DIRECT_MODE = old_direct


class _FakeRowLocator:
    def __init__(self, count: int) -> None:
        self._count = count
        self.first = self

    async def count(self):
        return self._count

    async def is_visible(self):
        return True

    def nth(self, _index):
        return self


class _FakeFrame:
    def __init__(self, row_count: int) -> None:
        self.row_count = row_count

    def locator(self, _selector):
        return _FakeRowLocator(self.row_count)


class SpecTypeTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_sku_row_is_single(self) -> None:
        spec_type, rows = await detect_spec_type(_FakeFrame(1))
        self.assertEqual(spec_type, SpecType.SINGLE)
        self.assertEqual(rows, 1)

    async def test_three_sku_rows_is_multi(self) -> None:
        spec_type, rows = await detect_spec_type(_FakeFrame(3))
        self.assertEqual(spec_type, SpecType.MULTI)
        self.assertEqual(rows, 3)

    async def test_zero_rows_is_unknown(self) -> None:
        spec_type, rows = await detect_spec_type(_FakeFrame(0))
        self.assertEqual(spec_type, SpecType.UNKNOWN)
        self.assertEqual(rows, 0)


class AuditTextSafetyTests(unittest.TestCase):
    def test_row_metadata_is_not_parsed_as_audit_issue(self) -> None:
        issues = parse_audit_text(
            "审核驳回\n立即修改\nSPUID: 123456\n这是一条很长的商品标题",
            source="list_row",
        )
        self.assertEqual(issues, ())

    def test_numbered_items_on_one_line_are_split(self) -> None:
        issues = parse_audit_text(
            "1. 触发{商品信息存在堆砌或蹭词的问题}问题 2. 商品图片不合规",
            source="list_row",
        )
        self.assertEqual(len(issues), 2)
        self.assertEqual(issues[0].code, AuditIssueCode.STACKING_KEYWORD)

    def test_real_audit_result_cell_from_product_page(self) -> None:
        issues = parse_audit_text(
            "审核驳回 立即下架 1. 触发{商品信息存在堆砌或蹭词的问题}问题，"
            "请您检查并在后续的商品管理中注意规避",
            source="list_row",
        )
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0].code, AuditIssueCode.STACKING_KEYWORD)
        self.assertIn("堆砌", issues[0].raw_text)

    def test_real_spec_mismatch_is_not_misclassified_as_stacking(self) -> None:
        issues = parse_audit_text(
            "1. 触发{商品规格信息存在不一致的地方}问题，"
            "请您检查并在后续的商品管理中注意规避",
            source="edit_banner",
        )
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0].code, AuditIssueCode.UNKNOWN)
        self.assertFalse(has_stacking_issue(issues))

    def test_title_status_prefix_is_removed(self) -> None:
        self.assertEqual(
            _strip_title_status_prefix("修正后可售 弘生医用防水敷贴"),
            "弘生医用防水敷贴",
        )

    def test_repeated_status_prefixes_are_removed(self) -> None:
        self.assertEqual(
            _strip_title_status_prefix("审核驳回 立即下架 弘生医用防水敷贴"),
            "弘生医用防水敷贴",
        )


class _TextCellList:
    def __init__(self, values) -> None:
        self.values = list(values)

    async def count(self):
        return len(self.values)

    def nth(self, index):
        return self.values[index]


class _TextCell:
    def __init__(self, text: str) -> None:
        self.text = text

    async def inner_text(self):
        return self.text


class _AuditRow:
    def __init__(self, cells) -> None:
        self.cells = cells

    def locator(self, _selector):
        return _TextCellList(_TextCell(text) for text in self.cells)


class AuditRowExtractionTests(unittest.IsolatedAsyncioTestCase):
    async def test_combined_product_and_audit_cell_extracts_title(self) -> None:
        row = _AuditRow(
            [
                (
                    "审核驳回 立即下架 弘生医用防水敷贴 "
                    "1. 触发{商品信息存在堆砌或蹭词的问题}问题"
                ),
                "2026-11-26 12:30",
                "立即修改",
            ]
        )
        title, audit_text = await _extract_audit_row_fields(row)
        self.assertEqual(title, "弘生医用防水敷贴")
        self.assertIn("堆砌", audit_text)

    async def test_date_cell_is_not_selected_as_title(self) -> None:
        row = _AuditRow(
            [
                "审核驳回",
                "1. 触发{商品信息存在堆砌或蹭词的问题}问题",
                "2026-11-26 12:30",
                "弘生医用防水敷贴",
                "立即修改",
            ]
        )
        title, _audit_text = await _extract_audit_row_fields(row)
        self.assertEqual(title, "弘生医用防水敷贴")


class RepairBlockingFilterTests(unittest.TestCase):
    def test_stale_stacking_banner_is_ignored_after_rewrite(self) -> None:
        issue = AuditIssue(
            AuditIssueCode.STACKING_KEYWORD,
            "触发{商品信息存在堆砌或蹭词的问题}问题",
            source="list_row",
        )
        blocked = repair_flow._blocking_after_edits((issue,), DetailScan())
        self.assertEqual(blocked, ())

    def test_filled_required_field_is_not_blocking(self) -> None:
        issue = AuditIssue(
            AuditIssueCode.MISSING_REQUIRED_ATTR,
            "包装说明 未填写或校验未通过",
            field_label="包装说明",
            source="field_error",
        )
        scan = DetailScan(
            fields=(
                type(
                    "Field",
                    (),
                    {"label": "包装说明", "value": "详见包装"},
                )(),
            )
        )
        blocked = repair_flow._blocking_after_edits((issue,), scan)
        self.assertEqual(blocked, ())

    def test_empty_required_select_is_blocking(self) -> None:
        scan = DetailScan(
            fields=(
                FieldProbe(
                    label="品牌",
                    control_type="select",
                    value="",
                    required=True,
                ),
            )
        )
        blocked = repair_flow._required_empty_issues(scan)
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0].field_label, "品牌")

    def test_upload_field_is_not_treated_as_empty_text(self) -> None:
        scan = DetailScan(
            fields=(
                FieldProbe(
                    label="商品主图",
                    control_type="upload",
                    value="",
                    required=True,
                ),
            )
        )
        self.assertEqual(repair_flow._required_empty_issues(scan), ())

    def test_generic_down_reasons_are_not_unconfigured_audit_errors(self) -> None:
        issues = (
            AuditIssue(
                AuditIssueCode.REVIEW_REJECTED,
                "该商品审核不通过已被强制下架，通过审核后方可售",
                source="list_row",
            ),
            AuditIssue(
                AuditIssueCode.CATEGORY_SCOPE,
                "超出类目经营范围，禁止售卖",
                source="list_row",
            ),
            AuditIssue(
                AuditIssueCode.STACKING_KEYWORD,
                "触发{商品信息存在堆砌或蹭词的问题}问题",
                source="edit_banner",
            ),
            AuditIssue(
                AuditIssueCode.UNKNOWN,
                "商品图片不合规",
                source="edit_banner",
            ),
        )

        unresolved = repair_flow._unresolved_audit_issues(issues)

        self.assertEqual(
            [issue.raw_text for issue in unresolved],
            ["商品图片不合规"],
        )


def _fake_edit_context():
    class FakeLocator:
        @property
        def first(self):
            return self

        async def wait_for(self, **_kwargs):
            return None

        async def input_value(self):
            return "已加载标题"

    class FakeFrame:
        def locator(self, _selector):
            return FakeLocator()

    return FakeFrame()


class AuditRejectedFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_waits_for_real_edit_form_before_rewriting(self) -> None:
        row = ListRow(
            "示例商品",
            ProductStatus.REJECTED,
            False,
            row_key="spu-not-ready",
            audit_text="触发{商品信息存在堆砌或蹭词的问题}问题",
        )
        frame = _fake_edit_context()
        original_locator = frame.locator

        def locator(selector):
            if selector == product_list.TITLE_INPUT:
                class MissingTitle:
                    @property
                    def first(self):
                        return self

                    async def wait_for(self, **_kwargs):
                        raise TimeoutError("edit title not mounted")

                return MissingTitle()
            return original_locator(selector)

        frame.locator = locator
        rewriter = AsyncMock()
        with (
            patch.object(repair_flow.product_list, "get_frame", return_value=frame),
            patch.object(repair_flow.edit_form, "scan_detail_fields", new=AsyncMock(return_value=DetailScan())),
            patch.object(repair_flow.edit_form, "save_and_wait_list", new=AsyncMock()) as save,
        ):
            result = await repair_flow.repair_audit_in_edit(
                AsyncMock(), row, rewriter=rewriter
            )

        self.assertEqual(result.outcome, Outcome.NEED_HUMAN)
        self.assertEqual(result.extra["stage"], "edit_not_ready")
        rewriter.rewrite.assert_not_awaited()
        save.assert_not_awaited()

    async def test_empty_title_value_does_not_start_rewrite(self) -> None:
        row = ListRow(
            "示例商品",
            ProductStatus.REJECTED,
            False,
            row_key="spu-empty-title",
            audit_text="触发{商品信息存在堆砌或蹭词的问题}问题",
        )
        frame = _fake_edit_context()
        original_locator = frame.locator

        class VisibleEmptyTitle:
            @property
            def first(self):
                return self

            async def wait_for(self, **_kwargs):
                return None

            async def input_value(self):
                return ""

        frame.locator = lambda selector: (
            VisibleEmptyTitle() if selector == product_list.TITLE_INPUT else original_locator(selector)
        )
        rewriter = AsyncMock()
        with (
            patch.object(repair_flow, "_open_edit_context", new=AsyncMock(return_value=frame)),
            patch.object(repair_flow, "_EDIT_FORM_READY_TIMEOUT_SECONDS", 0.01),
            patch.object(repair_flow.asyncio, "sleep", new=AsyncMock()),
            patch.object(repair_flow.edit_form, "save_and_wait_list", new=AsyncMock()) as save,
        ):
            result = await repair_flow.repair_audit_in_edit(
                AsyncMock(), row, rewriter=rewriter
            )

        self.assertEqual(result.outcome, Outcome.NEED_HUMAN)
        self.assertEqual(result.extra["stage"], "edit_not_ready")
        rewriter.rewrite.assert_not_awaited()
        save.assert_not_awaited()

    async def test_edit_rewrites_title_then_selects_uplist_saves_and_verifies(self) -> None:
        original = "【甲品牌】医用固定带甲品牌石墨烯护肘户外运动护肘透气护具"
        rewritten = "【甲品牌】石墨烯医用固定带 护肘护具 透气"
        row = ListRow(
            original,
            ProductStatus.REJECTED,
            False,
            row_key="spu-edit",
            audit_text="1. 触发{商品信息存在堆砌或蹭词的问题}问题，请您检查",
        )
        frame = _fake_edit_context()
        actions: list[str] = []
        sell_status = AsyncMock(side_effect=lambda _frame: actions.append("select_uplist"))
        save = AsyncMock(side_effect=lambda _page, _frame: actions.append("confirm_save"))

        async def fill_title(_frame, title):
            actions.append(f"fill_title:{title}")

        rewriter = AsyncMock()
        rewriter.rewrite.return_value = TitleRewriteResult(
            original_title=original,
            rewritten_title=rewritten,
            confidence=0.9,
        )
        with (
            patch.object(repair_flow, "_open_edit_context", new=AsyncMock(return_value=frame)),
            patch.object(repair_flow.edit_form, "scan_detail_fields", new=AsyncMock(return_value=DetailScan())),
            patch.object(
                repair_flow.audit_page,
                "scan_edit_audit_issues",
                new=AsyncMock(return_value=(
                    AuditIssue(
                        AuditIssueCode.STACKING_KEYWORD,
                        row.audit_text,
                        source="list_row",
                    ),
                )),
            ),
            patch.object(
                repair_flow,
                "_apply_safe_required_defaults",
                new=AsyncMock(return_value=None),
            ),
            patch.object(repair_flow.product_list, "read_title_input", new=AsyncMock(return_value=original)),
            patch.object(repair_flow.product_list, "fill_title_input", new=fill_title),
            patch.object(repair_flow.edit_form, "select_sell_status_up", new=sell_status),
            patch.object(repair_flow.edit_form, "save_and_wait_list", new=save),
            patch.object(
                repair_flow.product_list,
                "confirm_row_after_audit_save",
                new=AsyncMock(return_value=None),
            ) as verify,
        ):
            result = await repair_flow.repair_audit_in_edit(
                AsyncMock(), row, rewriter=rewriter
            )

        self.assertEqual(result.outcome, Outcome.DONE)
        self.assertEqual(actions, [
            f"fill_title:{rewritten}", "select_uplist", "confirm_save"
        ])
        verify.assert_awaited_once_with(ANY, "spu-edit")

    async def test_audit_unresolved_brand_skips_without_save(self) -> None:
        original = "【甲品牌】医用固定带甲品牌石墨烯护肘户外运动护肘透气护具"
        row = ListRow(
            original,
            ProductStatus.REJECTED,
            False,
            row_key="spu-brand",
            audit_text="触发{商品信息存在堆砌或蹭词的问题}问题",
        )
        frame = _fake_edit_context()
        rewriter = AsyncMock()
        rewriter.rewrite.return_value = TitleRewriteResult(
            original_title=original,
            rewritten_title="【甲品牌】石墨烯医用固定带 护肘护具 透气",
            confidence=0.9,
        )
        save = AsyncMock()
        with (
            patch.object(repair_flow, "_open_edit_context", new=AsyncMock(return_value=frame)),
            patch.object(
                repair_flow.edit_form,
                "scan_detail_fields",
                new=AsyncMock(return_value=DetailScan()),
            ),
            patch.object(
                repair_flow.audit_page,
                "scan_edit_audit_issues",
                new=AsyncMock(return_value=(
                    AuditIssue(
                        AuditIssueCode.STACKING_KEYWORD,
                        row.audit_text,
                        source="list_row",
                    ),
                )),
            ),
            patch.object(
                repair_flow.product_list,
                "read_title_input",
                new=AsyncMock(return_value=original),
            ),
            patch.object(
                repair_flow.product_list, "fill_title_input", new=AsyncMock()
            ),
            patch.object(
                repair_flow,
                "_apply_safe_required_defaults",
                new=AsyncMock(return_value="品牌为空且未搜索到可匹配品牌，跳过该商品"),
            ),
            patch.object(
                repair_flow.edit_form, "select_sell_status_up", new=AsyncMock()
            ),
            patch.object(repair_flow.edit_form, "save_and_wait_list", new=save),
        ):
            result = await repair_flow.repair_audit_in_edit(
                AsyncMock(), row, rewriter=rewriter
            )

        self.assertEqual(result.outcome, Outcome.SKIP)
        self.assertEqual(result.extra["stage"], "brand_unresolved")
        save.assert_not_awaited()

    async def test_llm_transport_failure_is_not_misreported_as_title_fill(self) -> None:
        row = ListRow(
            "超时商品",
            ProductStatus.REJECTED,
            False,
            row_key="spu-timeout",
            audit_text="触发{商品信息存在堆砌或蹭词的问题}问题",
        )
        rewriter = AsyncMock()
        rewriter.rewrite.side_effect = LLMError("大模型请求失败：TimeoutError")
        with (
            patch.object(repair_flow, "_open_edit_context", new=AsyncMock(return_value=_fake_edit_context())),
            patch.object(repair_flow.edit_form, "scan_detail_fields", new=AsyncMock(return_value=DetailScan())),
            patch.object(
                repair_flow.audit_page,
                "scan_edit_audit_issues",
                new=AsyncMock(return_value=(
                    AuditIssue(AuditIssueCode.STACKING_KEYWORD, row.audit_text),
                )),
            ),
            patch.object(repair_flow.product_list, "read_title_input", new=AsyncMock(return_value="原标题")),
            patch.object(repair_flow.product_list, "fill_title_input", new=AsyncMock()) as fill,
            patch.object(repair_flow.edit_form, "save_and_wait_list", new=AsyncMock()) as save,
        ):
            result = await repair_flow.repair_audit_in_edit(
                AsyncMock(), row, rewriter=rewriter
            )

        self.assertEqual(result.outcome, Outcome.NEED_HUMAN)
        self.assertEqual(result.extra["stage"], "llm_failed")
        self.assertIn("大模型标题改写失败", result.message)
        fill.assert_not_awaited()
        save.assert_not_awaited()

    async def test_scans_all_pages_and_counts_only_stacking_candidates_before_edit(self) -> None:
        from meituan_lister.flow import audit_rejected

        target_a = ListRow(
            "目标商品 A",
            ProductStatus.REJECTED,
            False,
            row_key="spu-a",
            audit_text="1. 触发{商品信息存在堆砌或蹭词的问题}问题，请您检查并在后续的商品管理中注意规避",
        )
        other = ListRow(
            "其他驳回商品",
            ProductStatus.REJECTED,
            False,
            row_key="spu-other",
            audit_text="1. 触发{商品规格信息存在不一致的地方}问题，请您检查",
        )
        non_target_variant = ListRow(
            "非目标堆砌变体商品",
            ProductStatus.REJECTED,
            False,
            row_key="spu-variant",
            audit_text="堆砌关键词、蹭词，请修改",
        )
        target_b = ListRow(
            "目标商品 B",
            ProductStatus.REJECTED,
            False,
            row_key="spu-b",
            audit_text="审核驳回\n2. 触发｛商品信息存在堆砌或蹭词的问题｝问题，请您检查",
        )
        pages = [
            type("PageInfo", (), {"has_next": True, "current": 1, "total": 2})(),
            type("PageInfo", (), {"has_next": False, "current": 2, "total": 2})(),
        ]
        calls: list[str] = []

        async def scan_rows(_page):
            rows = (target_a, other, non_target_variant) if len(calls) == 0 else (target_b,)
            calls.append("scan")
            return rows

        async def repair_item(_page, row, **_kwargs):
            calls.append(f"edit:{row.row_key}")
            return ProcessResult(row.title, Outcome.DONE, extra={"row_key": row.row_key})

        with (
            patch.object(audit_rejected.product_list, "ensure_audit_rejected", new=AsyncMock()),
            patch.object(audit_rejected.product_list, "ensure_audit_page_size", new=AsyncMock(return_value=100)),
            patch.object(audit_rejected.product_list, "ensure_list_fully_rendered", new=AsyncMock()),
            patch.object(audit_rejected.product_list, "scan_audit_rows", new=scan_rows),
            patch.object(audit_rejected.product_list, "read_page_info", new=AsyncMock(side_effect=pages)),
            patch.object(audit_rejected.product_list, "goto_table_page_num", new=AsyncMock()) as goto_first,
            patch.object(audit_rejected.product_list, "click_row_audit_edit", new=AsyncMock()),
            patch.object(audit_rejected.product_list, "dismiss_blocking_modals", new=AsyncMock()),
            patch.object(audit_rejected, "_goto_audit_page", new=AsyncMock()),
            patch.object(audit_rejected, "repair_audit_in_edit", new=repair_item),
            patch.object(audit_rejected, "append_result", new=lambda _result: None),
        ):
            summary = await audit_rejected.run_audit_rejected(AsyncMock())

        self.assertEqual(summary.audit_total, 2)
        self.assertEqual(calls, ["scan", "scan", "edit:spu-a", "edit:spu-b"])
        self.assertEqual(goto_first.await_args_list[0].args[1], 1)

    async def test_goto_audit_page_recovers_stale_url_and_waits_for_rows(self) -> None:
        from meituan_lister.flow import audit_rejected

        page = AsyncMock()
        page.url = (
            "https://yiyao.meituan.com/main/frame#/page/product/list/single"
            "?status=2&pageNum=2&pageSize=100"
        )

        async def restore_url(url, **_kwargs):
            page.url = url
            page.url += "?pageNum=1&pageSize=100"

        page.goto.side_effect = restore_url
        with (
            patch.object(audit_rejected.product_list, "ensure_audit_rejected", new=AsyncMock()),
            patch.object(audit_rejected.product_list, "ensure_audit_page_size", new=AsyncMock()),
            patch.object(
                audit_rejected.product_list,
                "goto_table_page_num",
                new=AsyncMock(side_effect=RuntimeError("页码与表格不同步")),
            ),
            patch.object(
                audit_rejected.product_list,
                "ensure_list_fully_rendered",
                new=AsyncMock(),
            ) as wait_rendered,
        ):
            await audit_rejected._goto_audit_page(page, 1)

        page.goto.assert_awaited_once()
        self.assertIn("/page/product/list/audit", page.url)
        self.assertIn("pageNum=1", page.url)
        wait_rendered.assert_awaited_once_with(page)

    async def test_empty_first_audit_read_is_retried_before_reporting_zero(self) -> None:
        from meituan_lister.flow import audit_rejected

        target = ListRow(
            "目标商品",
            ProductStatus.REJECTED,
            False,
            row_key="spu-retry",
            audit_text="触发{商品信息存在堆砌或蹭词的问题}问题",
        )
        single_page = type("PageInfo", (), {"has_next": False, "current": 1, "total": 1})()
        with (
            patch.object(audit_rejected.product_list, "ensure_audit_rejected", new=AsyncMock()),
            patch.object(audit_rejected.product_list, "ensure_audit_page_size", new=AsyncMock(return_value=100)),
            patch.object(audit_rejected.product_list, "ensure_list_fully_rendered", new=AsyncMock()),
            patch.object(
                audit_rejected.product_list,
                "scan_audit_rows",
                new=AsyncMock(side_effect=[[], [target]]),
            ) as scan,
            patch.object(audit_rejected.product_list, "read_page_info", new=AsyncMock(return_value=single_page)),
            patch.object(audit_rejected.product_list, "goto_table_page_num", new=AsyncMock()),
            patch.object(audit_rejected, "_goto_audit_page", new=AsyncMock()) as goto_audit,
        ):
            summary = await audit_rejected.run_audit_rejected(AsyncMock(), dry_run=True)

        self.assertEqual(summary.audit_total, 1)
        self.assertEqual(scan.await_count, 2)
        goto_audit.assert_awaited_once()

    async def test_dry_run_scans_all_pages_without_opening_edit_or_calling_repair(self) -> None:
        from meituan_lister.flow import audit_rejected

        target = ListRow(
            "目标商品",
            ProductStatus.REJECTED,
            False,
            row_key="spu-dry",
            audit_text="触发{商品信息存在堆砌或蹭词的问题}问题",
        )
        other = ListRow(
            "其他驳回商品",
            ProductStatus.REJECTED,
            False,
            row_key="spu-other",
            audit_text="",
        )
        pages = [
            type("PageInfo", (), {"has_next": True, "current": 1, "total": 2})(),
            type("PageInfo", (), {"has_next": False, "current": 2, "total": 2})(),
        ]
        events = []
        with (
            patch.object(audit_rejected.product_list, "ensure_audit_rejected", new=AsyncMock()),
            patch.object(audit_rejected.product_list, "ensure_audit_page_size", new=AsyncMock(return_value=100)),
            patch.object(audit_rejected.product_list, "ensure_list_fully_rendered", new=AsyncMock()),
            patch.object(audit_rejected.product_list, "scan_audit_rows", new=AsyncMock(side_effect=[[target, other], [target]])),
            patch.object(audit_rejected.product_list, "read_page_info", new=AsyncMock(side_effect=pages)),
            patch.object(audit_rejected.product_list, "click_row_audit_edit", new=AsyncMock()) as click_edit,
            patch.object(audit_rejected, "_goto_audit_page", new=AsyncMock()),
            patch.object(audit_rejected, "repair_audit_in_edit", new=AsyncMock()) as repair,
        ):
            summary = await audit_rejected.run_audit_rejected(
                AsyncMock(), dry_run=True, on_event=events.append
            )

        click_edit.assert_not_awaited()
        repair.assert_not_awaited()
        self.assertEqual(summary.audit_total, 1)
        self.assertEqual(summary.processed, 0)
        self.assertEqual(summary.status, RunStatus.COMPLETED)
        self.assertTrue(any(
            event.kind == "audit_scan_complete" and "目标驳回 1" in event.message
            for event in events
        ))

    async def test_audit_edit_waits_for_row_after_list_rerender(self) -> None:
        """从编辑页返回后列表短暂重绘，点击行前应等待目标行出现。"""
        from meituan_lister.pages import product_list as page_module

        class FakeLocator:
            def __init__(self) -> None:
                self.first = self
                self.clicked = 0

            async def count(self) -> int:
                return 1

            async def click(self) -> None:
                self.clicked += 1

        class FakeRow:
            def __init__(self) -> None:
                self.locator_node = FakeLocator()

            def locator(self, _selector: str) -> FakeLocator:
                return self.locator_node

        page = AsyncMock()
        row = FakeRow()
        with (
            patch.object(page_module, "get_frame", return_value=object()),
            patch.object(
                page_module,
                "_row_by_identity",
                side_effect=[RuntimeError("列表尚未重绘"), row],
            ),
        ):
            await page_module.click_row_audit_edit(page, row_key="spu-wait")

        self.assertEqual(page.wait_for_timeout.await_count, 1)
        self.assertEqual(row.locator_node.clicked, 1)

    async def test_audit_scan_waits_for_tab_total_rows(self) -> None:
        """审核表先渲染 20 条再补齐，扫描必须等行数达到 Tab 计数。"""
        from meituan_lister.pages import product_list as page_module

        class FakeRows:
            def __init__(self) -> None:
                self.counts = [20, 20, 80]
                self.index = 0

            async def count(self) -> int:
                value = self.counts[min(self.index, len(self.counts) - 1)]
                self.index += 1
                return value

        page = AsyncMock()
        rows = FakeRows()
        result = await page_module._wait_for_audit_rows(rows, page, expected=80)

        self.assertEqual(result, 80)
        self.assertEqual(page.wait_for_timeout.await_count, 2)


class DownlistUplistFirstTests(unittest.IsolatedAsyncioTestCase):
    async def test_success_popup_does_not_open_edit(self) -> None:
        row = ListRow(
            "行级上架成功商品",
            ProductStatus.DOWN,
            True,
            row_key="spu-success",
        )
        with (
            patch.object(
                uplist_first.product_list,
                "click_row_uplist_and_read",
                new=AsyncMock(
                    return_value=UplistResult(
                        UplistOutcome.SUCCESS, total=1, success=1, fail=0
                    )
                ),
            ),
            patch.object(
                uplist_first,
                "_verify_uplist",
                new=AsyncMock(
                    return_value=ProcessResult(row.title, Outcome.DONE)
                ),
            ),
            patch.object(
                uplist_first.product_list,
                "click_row_edit",
                new=AsyncMock(),
            ) as click_edit,
        ):
            result = await uplist_first.process_downlist_row(AsyncMock(), row)

        self.assertEqual(result.outcome, Outcome.DONE)
        click_edit.assert_not_awaited()

    async def test_qualification_failure_skips_edit(self) -> None:
        row = ListRow(
            "缺少资质商品",
            ProductStatus.DOWN,
            True,
            row_key="spu-license",
        )
        with (
            patch.object(
                uplist_first.product_list,
                "click_row_uplist_and_read",
                new=AsyncMock(
                    return_value=UplistResult(
                        UplistOutcome.FAILED,
                        total=1,
                        success=0,
                        fail=1,
                        reason="售卖当前商品需要以下任意资质: 许可证/食品经营许可证",
                    )
                ),
            ),
            patch.object(
                uplist_first.product_list,
                "click_row_edit",
                new=AsyncMock(),
            ) as click_edit,
            patch.object(
                uplist_first.product_list,
                "close_uplist_modal",
                new=AsyncMock(),
            ),
        ):
            result = await uplist_first.process_downlist_row(AsyncMock(), row)

        self.assertEqual(result.outcome, Outcome.NEED_HUMAN)
        self.assertEqual(result.extra["stage"], "uplist_qualification_blocked")
        self.assertIn("资质", result.message)
        click_edit.assert_not_awaited()

    async def test_failed_popup_opens_edit_and_runs_repair(self) -> None:
        row = ListRow(
            "行级上架失败商品",
            ProductStatus.DOWN,
            True,
            row_key="spu-failed",
        )
        repair = AsyncMock(
            return_value=ProcessResult(row.title, Outcome.DONE, message="修复成功")
        )
        with (
            patch.object(
                uplist_first.product_list,
                "click_row_uplist_and_read",
                new=AsyncMock(
                    return_value=UplistResult(
                        UplistOutcome.FAILED,
                        total=1,
                        success=0,
                        fail=1,
                        reason="商品由于维护频次过低被下架",
                    )
                ),
            ),
            patch.object(
                uplist_first.product_list,
                "click_row_edit",
                new=AsyncMock(),
            ) as click_edit,
            patch.object(
                uplist_first.product_list,
                "close_uplist_modal",
                new=AsyncMock(),
            ),
            patch.object(
                uplist_first,
                "repair_in_edit",
                new=repair,
            ),
        ):
            result = await uplist_first.process_downlist_row(AsyncMock(), row)

        click_edit.assert_awaited_once()
        repair.assert_awaited_once()
        self.assertEqual(result.outcome, Outcome.DONE)
        self.assertEqual(result.extra["uplist"]["fail"], 1)


class _SaveButtonLocator:
    async def wait_for(self, **_kwargs):
        return None

    async def click(self, **_kwargs):
        return None


class _SaveButtonList:
    def __init__(self) -> None:
        self.first = _SaveButtonLocator()


class _SaveFrame:
    def locator(self, _selector):
        return _SaveButtonList()


class SaveValidationTests(unittest.IsolatedAsyncioTestCase):
    async def test_page_hard_error_is_reported_without_waiting_timeout(self) -> None:
        page = AsyncMock()
        page.url = (
            "https://yiyao.meituan.com/main/frame#/page/product/detail/"
            "product/123/edit?spuId=123"
        )
        with (
            patch.object(
                edit_form,
                "collect_save_validation_errors",
                new=AsyncMock(
                    return_value=("请上传包含UPC条形码的外包装图片，如有特殊情况请提报标品",)
                ),
            ),
            patch.object(
                edit_form,
                "scan_detail_fields",
                new=AsyncMock(return_value=DetailScan()),
            ),
        ):
            with self.assertRaisesRegex(ManualRequiredError, "UPC"):
                await edit_form.save_and_wait_list(page, _SaveFrame())

    async def test_list_route_after_save_is_success(self) -> None:
        page = AsyncMock()
        page.url = (
            "https://yiyao.meituan.com/main/frame#/page/product/list/"
            "single?status=2"
        )
        with patch.object(
            edit_form,
            "collect_save_validation_errors",
            new=AsyncMock(return_value=()),
        ):
            await edit_form.save_and_wait_list(page, _SaveFrame())


class RepairEditFlowTests(unittest.IsolatedAsyncioTestCase):
    async def _run_repair(
        self,
        *,
        spec_type: SpecType,
        sku_rows: int,
        issues=(),
        after_issues=(),
        rewriter=None,
        fill_decisions=(),
        category_select=None,
        category_locked=False,
        detail_scan=None,
        brand_select=None,
    ):
        row = ListRow("测试商品", ProductStatus.DOWN, True, row_key="spu-1")
        frame = _fake_edit_context()
        category_select = category_select or AsyncMock(return_value="类目已选")
        fill_title = AsyncMock()
        save = AsyncMock()
        scan = detail_scan or DetailScan()
        with (
            patch.object(
                repair_flow, "_open_edit_context", new=AsyncMock(return_value=frame)
            ),
            patch.object(
                repair_flow.edit_form,
                "scan_detail_fields",
                new=AsyncMock(return_value=scan),
            ),
            patch.object(
                repair_flow.edit_form,
                "select_brand_from_title",
                new=brand_select or AsyncMock(return_value=None),
            ),
            patch.object(
                repair_flow.audit_page,
                "scan_edit_audit_issues",
                new=AsyncMock(side_effect=[tuple(issues), tuple(after_issues)]),
            ),
            patch.object(
                repair_flow.product_list,
                "detect_spec_type",
                new=AsyncMock(return_value=(spec_type, sku_rows)),
            ),
            patch.object(
                repair_flow.product_list,
                "get_frame",
                new=lambda _page: frame,
            ),
            patch.object(
                repair_flow.category_page,
                "select_category",
                new=category_select,
            ),
            patch.object(
                repair_flow.category_page,
                "category_is_locked",
                new=AsyncMock(return_value=category_locked),
            ),
            patch.object(
                repair_flow.edit_form,
                "fill_required_attributes",
                new=AsyncMock(return_value=tuple(fill_decisions)),
            ),
            patch.object(
                repair_flow.edit_form,
                "select_medical_device_classification",
                new=AsyncMock(return_value=None),
            ),
            patch.object(
                repair_flow.edit_form,
                "select_sell_status_up",
                new=AsyncMock(),
            ),
            patch.object(
                repair_flow.edit_form, "save_and_wait_list", new=save
            ),
            patch.object(
                repair_flow.product_list,
                "confirm_row_after_save",
                new=AsyncMock(return_value=None),
            ),
            patch.object(
                repair_flow.product_list,
                "fill_title_input",
                new=fill_title,
            ),
            patch.object(
                repair_flow.product_list,
                "read_title_input",
                new=AsyncMock(return_value="原商品标题"),
            ),
            patch.object(repair_flow, "_rescan", new=AsyncMock(
                return_value=(tuple(after_issues), DetailScan())
            )),
            patch.object(repair_flow.asyncio, "sleep", new=AsyncMock()),
        ):
            result = await repair_flow.repair_in_edit(
                AsyncMock(),
                row,
                phase="downlist",
                rewriter=rewriter,
            )
        return result, category_select, fill_title, save

    async def test_single_spec_uses_pressure_belt_category(self) -> None:
        result, category_select, _fill_title, _save = await self._run_repair(
            spec_type=SpecType.SINGLE, sku_rows=1
        )
        self.assertEqual(result.outcome, Outcome.DONE)
        category_select.assert_awaited_once_with(
            ANY, SPEC_SINGLE_CATEGORY
        )

    async def test_multi_spec_uses_daily_goods_category(self) -> None:
        result, category_select, _fill_title, _save = await self._run_repair(
            spec_type=SpecType.MULTI, sku_rows=3
        )
        self.assertEqual(result.outcome, Outcome.DONE)
        category_select.assert_awaited_once_with(
            ANY, SPEC_MULTI_CATEGORY
        )

    async def test_category_change_retries_once_after_partial_selection(
        self,
    ) -> None:
        category_select = AsyncMock(
            side_effect=[
                RuntimeError("类目未选到完整三级路径，当前值: 日用百货(药)"),
                "日用百货(药) > 日用品 > 生活日用",
            ]
        )
        result, _category_select, _fill_title, save = await self._run_repair(
            spec_type=SpecType.MULTI,
            sku_rows=3,
            category_select=category_select,
        )

        self.assertEqual(result.outcome, Outcome.DONE)
        self.assertEqual(category_select.await_count, 2)
        self.assertIn("日用百货", result.extra["category"]["to"])
        self.assertTrue(result.extra["category_retry"])
        save.assert_awaited_once()

    async def test_category_change_stops_after_retry_failure(self) -> None:
        category_select = AsyncMock(
            side_effect=[
                RuntimeError("第一次只选到一级"),
                RuntimeError("第二次仍只选到一级"),
            ]
        )
        result, _category_select, _fill_title, save = await self._run_repair(
            spec_type=SpecType.MULTI,
            sku_rows=3,
            category_select=category_select,
        )

        self.assertEqual(result.outcome, Outcome.FAIL)
        self.assertEqual(result.extra["stage"], "category_change_failed")
        self.assertIn("已重试 1 次", result.message)
        self.assertEqual(category_select.await_count, 2)
        save.assert_not_awaited()

    async def test_locked_category_goes_to_human_without_select_or_save(self) -> None:
        result, category_select, _fill_title, save = await self._run_repair(
            spec_type=SpecType.SINGLE,
            sku_rows=1,
            category_locked=True,
        )

        self.assertEqual(result.outcome, Outcome.NEED_HUMAN)
        self.assertEqual(result.extra["stage"], "category_locked")
        self.assertIn("平台", result.message)
        category_select.assert_not_awaited()
        save.assert_not_awaited()

    async def test_empty_brand_without_match_skips_product(self) -> None:
        scan = DetailScan(fields=(FieldProbe("品牌", "text", ""),))
        result, category_select, _fill_title, save = await self._run_repair(
            spec_type=SpecType.SINGLE,
            sku_rows=1,
            detail_scan=scan,
            brand_select=AsyncMock(return_value=None),
        )

        self.assertEqual(result.outcome, Outcome.SKIP)
        self.assertEqual(result.extra["stage"], "brand_unresolved")
        self.assertIn("品牌", result.message)
        save.assert_not_awaited()
        category_select.assert_awaited_once()

    async def test_empty_brand_filled_from_llm_candidate_still_saves(self) -> None:
        scan = DetailScan(fields=(FieldProbe("品牌", "text", ""),))
        brand_select = AsyncMock(
            return_value=ProcessingDecision("品牌", "select", "甲品牌")
        )
        result, _category_select, _fill_title, save = await self._run_repair(
            spec_type=SpecType.SINGLE,
            sku_rows=1,
            detail_scan=scan,
            brand_select=brand_select,
        )

        self.assertEqual(result.outcome, Outcome.DONE)
        self.assertEqual(result.extra["stage"], "verified_absent")
        save.assert_awaited_once()

    async def test_unknown_spec_does_not_save(self) -> None:
        result, category_select, _fill_title, save = await self._run_repair(
            spec_type=SpecType.UNKNOWN, sku_rows=0
        )
        self.assertEqual(result.outcome, Outcome.NEED_HUMAN)
        self.assertEqual(result.extra["stage"], "spec_unknown")
        save.assert_not_awaited()
        category_select.assert_not_awaited()

    async def test_stacking_without_rewriter_does_not_fill_title(self) -> None:
        issue = AuditIssue(
            AuditIssueCode.STACKING_KEYWORD,
            "触发{商品信息存在堆砌或蹭词的问题}问题",
            source="list_row",
        )
        result, category_select, fill_title, save = await self._run_repair(
            spec_type=SpecType.SINGLE,
            sku_rows=1,
            issues=(issue,),
            rewriter=None,
        )
        self.assertEqual(result.outcome, Outcome.NEED_HUMAN)
        self.assertEqual(result.extra["stage"], "llm_unconfigured")
        fill_title.assert_not_awaited()
        category_select.assert_not_awaited()
        save.assert_not_awaited()

    async def test_pre_save_blocking_issue_does_not_save(self) -> None:
        issue = AuditIssue(
            AuditIssueCode.UNKNOWN,
            "商品图片不合规",
            source="field_error",
        )
        result, _category_select, _fill_title, save = await self._run_repair(
            spec_type=SpecType.SINGLE,
            sku_rows=1,
            issues=(),
            after_issues=(issue,),
        )
        self.assertEqual(result.outcome, Outcome.NEED_HUMAN)
        self.assertEqual(result.extra["stage"], "pre_save_blocking")
        save.assert_not_awaited()

    async def test_required_field_fill_failure_does_not_save(self) -> None:
        result, _category_select, _fill_title, save = await self._run_repair(
            spec_type=SpecType.SINGLE,
            sku_rows=1,
            fill_decisions=(
                ProcessingDecision("包装说明", "fill_failed", "控件不可写"),
            ),
        )
        self.assertEqual(result.outcome, Outcome.NEED_HUMAN)
        self.assertEqual(result.extra["stage"], "required_attr_failed")
        save.assert_not_awaited()


class SummaryMergeTests(unittest.TestCase):
    def test_waiting_human_from_audit_stage_is_not_overwritten(self) -> None:
        from main import _merge_summaries

        first = RunSummary(status=RunStatus.WAITING_HUMAN)
        second = RunSummary(status=RunStatus.COMPLETED)
        merged = _merge_summaries(first, second)
        self.assertEqual(merged.status, RunStatus.WAITING_HUMAN)

    def test_stopped_stage_overrides_completed(self) -> None:
        from main import _merge_summaries

        first = RunSummary(status=RunStatus.COMPLETED)
        second = RunSummary(status=RunStatus.STOPPED)
        merged = _merge_summaries(first, second)
        self.assertEqual(merged.status, RunStatus.STOPPED)


class MainPhaseGateTests(unittest.IsolatedAsyncioTestCase):
    async def _run_main(self, audit_summary: RunSummary):
        import main

        playwright = AsyncMock()
        page = AsyncMock()
        page.title.return_value = "商家后台"
        page.url = "https://merchant.example/list"
        with (
            patch.object(main.S, "validate_ready"),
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
                new=AsyncMock(return_value=audit_summary),
            ),
            patch(
                "main.run_all_pages",
                new=AsyncMock(return_value=RunSummary()),
            ) as run_all_pages,
        ):
            code = await main.amain(
                ["--dry-run"] if audit_summary.stop_reason.startswith("只读扫描")
                else ["--execute", "--max", "1"]
            )
        return code, run_all_pages

    async def test_dry_run_stops_before_downlist_without_processing(self) -> None:
        code, run_all_pages = await self._run_main(
            RunSummary(
                processed=0,
                audit_total=3,
                status=RunStatus.COMPLETED,
                stop_reason="只读扫描完成，确认堆砌/蹭词驳回 3 个，未打开编辑页",
            )
        )

        self.assertEqual(code, 0)
        run_all_pages.assert_not_awaited()

    async def test_audit_limit_stops_before_downlist(self) -> None:
        code, run_all_pages = await self._run_main(
            RunSummary(
                processed=1,
                audit_total=1,
                status=RunStatus.STOPPED,
                stop_reason="达到处理上限 1",
            )
        )
        self.assertEqual(code, 0)
        run_all_pages.assert_not_awaited()

    async def test_audit_navigation_failure_stops_before_downlist(self) -> None:
        code, run_all_pages = await self._run_main(
            RunSummary(
                status=RunStatus.STOPPED,
                stop_reason="进入审核驳回列表失败: 未找到入口",
            )
        )
        self.assertEqual(code, 2)
        run_all_pages.assert_not_awaited()


class SchedulingRemovalTests(unittest.TestCase):
    def test_schedule_module_is_gone(self) -> None:
        import importlib.util

        self.assertIsNone(importlib.util.find_spec("meituan_lister.schedule"))

    def test_app_no_longer_exposes_schedule_methods(self) -> None:
        import app

        for name in (
            "_build_schedule_strip",
            "_schedule_builtin_start",
            "_schedule_thread_worker",
            "_next_daily_timestamp",
        ):
            self.assertFalse(hasattr(app, name), name)
            self.assertFalse(hasattr(app.AutoListerApp, name), name)


if __name__ == "__main__":
    unittest.main()
