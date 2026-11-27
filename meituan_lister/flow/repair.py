"""编辑页修复：审核驳回标题改写、已下架规格/类目/属性处理。"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from meituan_lister.domain.models import (
    AuditIssue,
    AuditIssueCode,
    DetailScan,
    ListRow,
    ProcessResult,
    SpecType,
)
from meituan_lister.domain.rules import (
    Outcome,
    ProductStatus,
    SPEC_CATEGORY_BY_TYPE,
)
from meituan_lister.llm.client import LLMError
from meituan_lister.llm.rewriter import TitleRewriteError, TitleRewriter
from meituan_lister.pages import audit as audit_page
from meituan_lister.pages import category as category_page
from meituan_lister.pages import edit_form
from meituan_lister.pages import product_list
from meituan_lister.pages.edit_form import ManualRequiredError


# 列表行/顶部审核意见属于服务端旧结论，改写标题后可能不会立即刷新。
# 这类“堆砌/蹭词”只作为线索，不作为保存前的硬阻断；字段级报错仍然阻断。
_STALE_BANNER_SOURCES = {"list_row", "edit_banner", "edit_page"}
_EDIT_FORM_READY_TIMEOUT_SECONDS = 20.0
_REQUIRED_GATE_CONTROL_TYPES = {"text", "textarea", "select", "cascader", "unknown"}
_REQUIRED_GATE_IGNORED_TOKENS = ("条码", "条形码", "upc", "69码")
_EXPECTED_DOWN_REASON_CODES = {
    AuditIssueCode.REVIEW_REJECTED,
    AuditIssueCode.CATEGORY_SCOPE,
}


def _issue_dicts(issues: tuple[AuditIssue, ...]) -> list[dict]:
    return [issue.to_dict() for issue in issues]


def _field_values(scan: DetailScan) -> dict[str, str]:
    return {field.label: field.value.strip() for field in scan.fields if field.label}


def _blocking_after_edits(
    issues: tuple[AuditIssue, ...],
    scan: DetailScan | None = None,
    *,
    ignore_stale_stacking: bool = True,
) -> tuple[AuditIssue, ...]:
    """过滤已处理的必填项和可能尚未刷新的顶部堆砌提示。"""
    values = _field_values(scan) if scan is not None else {}
    blocked: list[AuditIssue] = []
    for issue in issues:
        if not issue.blocking:
            continue
        if (
            ignore_stale_stacking
            and issue.code == AuditIssueCode.STACKING_KEYWORD
            and issue.source in _STALE_BANNER_SOURCES
        ):
            continue
        if issue.code == AuditIssueCode.MISSING_REQUIRED_ATTR:
            label = (issue.field_label or "").strip()
            if label and values.get(label, ""):
                continue
            if label and any(
                value and (label in key or key in label)
                for key, value in values.items()
            ):
                continue
        blocked.append(issue)
    return tuple(blocked)


def _required_empty_issues(scan: DetailScan | None) -> tuple[AuditIssue, ...]:
    """把仍为空的可校验必填项转成保存前阻断。"""
    if scan is None:
        return ()
    issues: list[AuditIssue] = []
    for field in scan.fields:
        if not field.required or field.value.strip():
            continue
        if field.control_type not in _REQUIRED_GATE_CONTROL_TYPES:
            continue
        label_blob = field.label.lower()
        if any(token in label_blob for token in _REQUIRED_GATE_IGNORED_TOKENS):
            continue
        issues.append(
            AuditIssue(
                code=AuditIssueCode.MISSING_REQUIRED_ATTR,
                raw_text=f"{field.label or '未命名字段'} 仍为空，未自动猜测填写",
                normalized_text=field.label,
                field_label=field.label,
                source="field_error",
            )
        )
    return tuple(issues)


def _unresolved_audit_issues(issues: tuple[AuditIssue, ...]) -> list[AuditIssue]:
    """过滤已由规格/类目/标题规则覆盖的报错，保留真正未配置的阻断。"""
    return [
        issue
        for issue in issues
        if issue.blocking
        and issue.code.value not in {"stacking_keyword", "missing_required_attr"}
        and not (
            issue.source == "list_row"
            and issue.code in _EXPECTED_DOWN_REASON_CODES
        )
    ]


async def _open_edit_context(page, row: ListRow):
    frame = product_list.get_frame(page)
    try:
        await frame.locator("div#row_id_category").first.wait_for(
            state="visible", timeout=20000
        )
    except Exception:  # noqa: BLE001
        pass
    await asyncio.sleep(0.4)
    await edit_form.dismiss_field_update_modal(frame)
    return frame


async def _wait_for_audit_edit_form(frame) -> None:
    """等待审核编辑页完成数据填充，避免在旧列表或空壳表单上操作。"""
    title = frame.locator(product_list.S.TITLE_INPUT).first
    await title.wait_for(state="visible", timeout=20000)
    deadline = time.monotonic() + _EDIT_FORM_READY_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if (await title.input_value()).strip():
            return
        await asyncio.sleep(0.2)
    raise TimeoutError("编辑页标题值在超时前仍未加载")


async def _rescan(
    page, frame, *, row_text: str = ""
) -> tuple[tuple[AuditIssue, ...], DetailScan]:
    scan = await edit_form.scan_detail_fields(frame)
    issues = await audit_page.scan_edit_audit_issues(
        page, frame, row_text=row_text, field_scan=scan
    )
    return issues, scan


async def _apply_safe_required_defaults(
    frame,
    scan: DetailScan,
    extra: dict[str, Any],
    title: str = "",
    rewriter: TitleRewriter | None = None,
) -> str | None:
    """填写可安全推断的必填属性；品牌无法补全时返回跳过原因。"""
    decisions = await edit_form.fill_required_attributes(frame, scan)
    extra["actions"].extend(
        {"field": d.field, "action": d.action, "reason": d.reason}
        for d in decisions
    )
    fill_failed = [d for d in decisions if d.action == "fill_failed"]
    if fill_failed:
        raise ManualRequiredError(
            "必填文本填写失败："
            + "；".join(f"{d.field}: {d.reason}" for d in fill_failed[:8])
        )
    if any("产地类型" in field.label for field in scan.fields):
        await edit_form.dismiss_field_update_modal(frame)
        origin = await edit_form.select_origin_domestic(frame, scan)
        if origin is not None:
            extra["actions"].append(
                {"field": origin.field, "action": origin.action, "value": origin.reason}
            )
    medical = await edit_form.select_medical_device_classification(frame, scan)
    if medical is not None:
        extra["actions"].append(
            {"field": medical.field, "action": medical.action, "reason": medical.reason}
        )
    type_placeholder = await edit_form.select_required_type_placeholder(frame, scan)
    if type_placeholder is not None:
        extra["actions"].append(
            {
                "field": type_placeholder.field,
                "action": type_placeholder.action,
                "value": type_placeholder.reason,
            }
        )
    brand = await edit_form.select_brand_from_title(
        frame, scan, title, rewriter=rewriter
    )
    if brand is not None:
        extra["actions"].append(
            {"field": brand.field, "action": brand.action, "value": brand.reason}
        )
    elif edit_form.brand_field_is_empty(scan):
        return "品牌为空：未能在品牌下拉中找到可匹配品牌，跳过该商品"
    return None


async def repair_audit_in_edit(
    page,
    row: ListRow,
    *,
    rewriter: TitleRewriter | None = None,
) -> ProcessResult:
    """审核驳回：扫描全部报错，仅对堆砌/蹭词改写标题并重新提交。"""
    title = row.title
    extra: dict[str, Any] = {
        "row_key": row.row_key,
        "phase": "audit_rejected",
        "issues": [],
        "actions": [],
    }
    frame = await _open_edit_context(page, row)
    try:
        # iframe 路由切换时旧列表仍在 DOM；必须等真实标题值填充再扫描。
        await _wait_for_audit_edit_form(frame)
    except Exception as exc:  # noqa: BLE001
        return ProcessResult(
            title=title,
            outcome=Outcome.NEED_HUMAN,
            message=f"编辑页表单未就绪，未改写或保存: {exc}",
            extra={**extra, "stage": "edit_not_ready"},
        )

    try:
        initial_scan = await edit_form.scan_detail_fields(frame, row.row_key, title)
        issues = await audit_page.scan_edit_audit_issues(
            page, frame, row_text=row.audit_text, field_scan=initial_scan
        )
    except Exception as exc:  # noqa: BLE001
        return ProcessResult(
            title=title,
            outcome=Outcome.FAIL,
            message=f"编辑页报错扫描失败: {exc}",
            extra={**extra, "stage": "scan_edit"},
        )
    extra["issues"] = _issue_dicts(issues)

    if not audit_page.has_stacking_issue(issues):
        detail = audit_page.issues_summary(issues) or "列表与编辑页均未读到堆砌/蹭词报错"
        return ProcessResult(
            title=title,
            outcome=Outcome.NEED_HUMAN,
            message=f"未命中堆砌/蹭词，转人工：{detail}",
            extra={**extra, "stage": "audit_no_stacking"},
        )

    if rewriter is None:
        return ProcessResult(
            title=title,
            outcome=Outcome.NEED_HUMAN,
            message="命中堆砌/蹭词，但未配置大模型改写接口。",
            extra={**extra, "stage": "llm_unconfigured"},
        )

    try:
        original = await product_list.read_title_input(frame) or title
        current_category = (
            initial_scan.current_category.display
            if initial_scan.current_category
            else ""
        )
        rewrite = await rewriter.rewrite(original, category=current_category)
        if rewrite.needs_manual_review:
            return ProcessResult(
                title=title,
                outcome=Outcome.NEED_HUMAN,
                message="大模型建议人工复核标题，未回填。",
                extra={**extra, "stage": "llm_manual", "llm": rewrite.to_dict()},
            )
        await product_list.fill_title_input(frame, rewrite.rewritten_title)
        extra["llm"] = rewrite.to_dict()
        extra["actions"].append(
            {"field": "标题", "action": "llm_rewrite", "value": rewrite.rewritten_title}
        )
    except LLMError as exc:
        return ProcessResult(
            title=title,
            outcome=Outcome.NEED_HUMAN,
            message=f"大模型标题改写失败: {exc}",
            extra={**extra, "stage": "llm_failed"},
        )
    except Exception as exc:  # noqa: BLE001
        return ProcessResult(
            title=title,
            outcome=Outcome.NEED_HUMAN,
            message=f"标题回填失败: {exc}",
            extra={**extra, "stage": "title_fill_failed"},
        )

    try:
        fill_scan = await edit_form.scan_detail_fields(frame, row.row_key, title)
        brand_skip = await _apply_safe_required_defaults(
            frame, fill_scan, extra, title, rewriter
        )
        if brand_skip:
            return ProcessResult(
                title=title,
                outcome=Outcome.SKIP,
                message=brand_skip,
                extra={**extra, "stage": "brand_unresolved"},
            )
    except ManualRequiredError as exc:
        return ProcessResult(
            title=title,
            outcome=Outcome.NEED_HUMAN,
            message=str(exc),
            extra={**extra, "stage": "required_attr_failed"},
        )
    except Exception as exc:  # noqa: BLE001
        return ProcessResult(
            title=title,
            outcome=Outcome.FAIL,
            message=f"必填属性处理失败: {exc}",
            extra={**extra, "stage": "required_attr_error"},
        )

    try:
        after_issues, after_scan = await _rescan(page, frame)
    except Exception as exc:  # noqa: BLE001
        return ProcessResult(
            title=title,
            outcome=Outcome.FAIL,
            message=f"标题改写后复扫失败: {exc}",
            extra={**extra, "stage": "rescan_failed"},
        )
    extra["issues_after_rewrite"] = _issue_dicts(after_issues)
    blocking = _blocking_after_edits(after_issues, after_scan)
    required_empty = _required_empty_issues(after_scan)
    if blocking or required_empty:
        details = audit_page.issues_summary((*blocking, *required_empty))
        return ProcessResult(
            title=title,
            outcome=Outcome.NEED_HUMAN,
            message="标题已改写，但仍有阻断报错: " + details,
            extra={**extra, "stage": "audit_blocking_after_rewrite"},
        )

    try:
        await edit_form.select_sell_status_up(frame)
        await edit_form.save_and_wait_list(page, frame)
    except ManualRequiredError as exc:
        return ProcessResult(
            title=title,
            outcome=Outcome.NEED_HUMAN,
            message=str(exc),
            extra={**extra, "stage": "save_blocked"},
        )
    except Exception as exc:  # noqa: BLE001
        return ProcessResult(
            title=title,
            outcome=Outcome.FAIL,
            message=f"保存失败: {exc}",
            extra={**extra, "stage": "save_failed"},
        )

    try:
        current = await product_list.confirm_row_after_audit_save(page, row.row_key)
    except Exception as exc:  # noqa: BLE001
        return ProcessResult(
            title=title,
            outcome=Outcome.FAIL,
            message=f"保存后审核列表校验失败: {exc}",
            extra={**extra, "stage": "verify_failed"},
        )
    if current is None:
        return ProcessResult(
            title=title,
            outcome=Outcome.DONE,
            message="标题改写并保存后，商品已离开审核驳回列表",
            extra={**extra, "stage": "verified_absent"},
        )
    if current.status in (
        ProductStatus.IN_REVIEW,
        ProductStatus.SELLING,
        ProductStatus.APPROVED,
        ProductStatus.SOLD_OUT,
    ):
        return ProcessResult(
            title=title,
            outcome=Outcome.SUBMITTED,
            message=f"标题改写并保存后状态={current.status.value}",
            extra={**extra, "stage": "verified_submitted"},
        )
    return ProcessResult(
        title=title,
        outcome=Outcome.FAIL,
        message=f"保存后仍在审核驳回列表，状态={current.status.value}",
        extra={**extra, "stage": "still_rejected"},
    )


async def repair_in_edit(
    page,
    row: ListRow,
    *,
    phase: str,
    rewriter: TitleRewriter | None = None,
) -> ProcessResult:
    """已下架进入编辑页后的修复：规格判断、类目、必填属性与保存。"""
    title = row.title
    extra: dict[str, Any] = {
        "row_key": row.row_key,
        "phase": phase,
        "issues": [],
        "actions": [],
    }
    frame = await _open_edit_context(page, row)

    try:
        initial_scan = await edit_form.scan_detail_fields(frame, row.row_key, title)
        issues = await audit_page.scan_edit_audit_issues(
            page, frame, row_text=row.audit_text, field_scan=initial_scan
        )
    except Exception as exc:  # noqa: BLE001
        return ProcessResult(
            title=title,
            outcome=Outcome.FAIL,
            message=f"编辑页字段扫描失败: {exc}",
            extra={**extra, "stage": "scan_detail"},
        )
    extra["issues"] = _issue_dicts(issues)

    if audit_page.has_stacking_issue(issues):
        if rewriter is None:
            return ProcessResult(
                title=title,
                outcome=Outcome.NEED_HUMAN,
                message="命中堆砌/蹭词，但未配置大模型改写接口。",
                extra={**extra, "stage": "llm_unconfigured"},
            )
        try:
            original = await product_list.read_title_input(frame) or title
            current_category = (
                initial_scan.current_category.display
                if initial_scan.current_category
                else ""
            )
            rewrite = await rewriter.rewrite(original, category=current_category)
            if rewrite.needs_manual_review:
                return ProcessResult(
                    title=title,
                    outcome=Outcome.NEED_HUMAN,
                    message="大模型建议人工复核标题，未回填。",
                    extra={**extra, "stage": "llm_manual", "llm": rewrite.to_dict()},
                )
            await product_list.fill_title_input(frame, rewrite.rewritten_title)
            extra["llm"] = rewrite.to_dict()
            extra["actions"].append(
                {"field": "标题", "action": "llm_rewrite", "value": rewrite.rewritten_title}
            )
        except TitleRewriteError as exc:
            return ProcessResult(
                title=title,
                outcome=Outcome.NEED_HUMAN,
                message=f"大模型标题改写失败: {exc}",
                extra={**extra, "stage": "llm_failed"},
            )
        except Exception as exc:  # noqa: BLE001
            return ProcessResult(
                title=title,
                outcome=Outcome.NEED_HUMAN,
                message=f"标题回填失败: {exc}",
                extra={**extra, "stage": "title_fill_failed"},
            )

    # 其他阻断报错不自动猜测；可安全填写的必填项不在此处阻断。
    unresolved = _unresolved_audit_issues(issues)
    if unresolved:
        return ProcessResult(
            title=title,
            outcome=Outcome.NEED_HUMAN,
            message="存在未配置规则的审核报错: " + audit_page.issues_summary(unresolved),
            extra={**extra, "stage": "unresolved_audit_issues"},
        )

    if await category_page.category_is_locked(frame):
        return ProcessResult(
            title=title,
            outcome=Outcome.NEED_HUMAN,
            message=(
                "商品类目被平台锁定（该商品已关联平台商品库，只能编辑标题补充语、"
                "图片等部分字段），无法修改类目，转人工处理"
            ),
            extra={**extra, "stage": "category_locked"},
        )

    spec_type, sku_rows = await product_list.detect_spec_type(frame)
    extra["spec_type"] = spec_type.value
    extra["sku_rows"] = sku_rows
    if spec_type == SpecType.UNKNOWN:
        return ProcessResult(
            title=title,
            outcome=Outcome.NEED_HUMAN,
            message=f"无法判断单/多规格（售卖规格行数={sku_rows}）。",
            extra={**extra, "stage": "spec_unknown"},
        )

    target_category = SPEC_CATEGORY_BY_TYPE[spec_type]
    try:
        current_value = await category_page.select_category(page, target_category)
    except Exception as first_error:  # noqa: BLE001
        # 级联下拉偶发只落到一级；清空后重试一次，仍不完整才失败。
        await asyncio.sleep(0.8)
        try:
            current_value = await category_page.select_category(page, target_category)
        except Exception as retry_error:  # noqa: BLE001
            return ProcessResult(
                title=title,
                outcome=Outcome.FAIL,
                message=f"类目改写失败（已重试 1 次）: {retry_error}",
                extra={
                    **extra,
                    "stage": "category_change_failed",
                    "category_first_error": str(first_error),
                },
            )
        extra["category_retry"] = str(first_error)
    extra["category"] = {
        "from": initial_scan.current_category.display
        if initial_scan.current_category
        else "",
        "to": current_value,
    }
    extra["actions"].append(
        {"field": "类目", "action": "select", "value": current_value}
    )

    await asyncio.sleep(0.8)
    try:
        await product_list.dismiss_blocking_modals(page)
    except Exception:  # noqa: BLE001
        pass
    frame = product_list.get_frame(page)
    try:
        scan = await edit_form.scan_detail_fields(frame, row.row_key, title)
        brand_skip = await _apply_safe_required_defaults(
            frame, scan, extra, title, rewriter
        )
        if brand_skip:
            return ProcessResult(
                title=title,
                outcome=Outcome.SKIP,
                message=brand_skip,
                extra={**extra, "stage": "brand_unresolved"},
            )
    except ManualRequiredError as exc:
        return ProcessResult(
            title=title,
            outcome=Outcome.NEED_HUMAN,
            message=str(exc),
            extra={**extra, "stage": "required_attr_failed"},
        )
    except Exception as exc:  # noqa: BLE001
        return ProcessResult(
            title=title,
            outcome=Outcome.FAIL,
            message=f"必填属性处理失败: {exc}",
            extra={**extra, "stage": "required_attr_error"},
        )

    # 保存前最后一次复扫，只阻断改完仍存在的业务错误。
    try:
        issues_after, scan_after = await _rescan(page, frame)
    except Exception as exc:  # noqa: BLE001
        return ProcessResult(
            title=title,
            outcome=Outcome.FAIL,
            message=f"保存前复扫失败: {exc}",
            extra={**extra, "stage": "pre_save_rescan_failed"},
        )
    extra["issues_after_fix"] = _issue_dicts(issues_after)
    blocking = _blocking_after_edits(issues_after, scan_after)
    required_empty = _required_empty_issues(scan_after)
    extra["required_empty"] = [issue.to_dict() for issue in required_empty]
    if blocking or required_empty:
        details = audit_page.issues_summary((*blocking, *required_empty))
        return ProcessResult(
            title=title,
            outcome=Outcome.NEED_HUMAN,
            message="保存前仍有阻断报错: " + details,
            extra={**extra, "stage": "pre_save_blocking"},
        )

    try:
        await edit_form.select_sell_status_up(frame)
        await edit_form.save_and_wait_list(page, frame)
    except ManualRequiredError as exc:
        return ProcessResult(
            title=title,
            outcome=Outcome.NEED_HUMAN,
            message=str(exc),
            extra={**extra, "stage": "save_blocked"},
        )
    except Exception as exc:  # noqa: BLE001
        return ProcessResult(
            title=title,
            outcome=Outcome.FAIL,
            message=f"保存失败: {exc}",
            extra={**extra, "stage": "save_failed"},
        )

    try:
        if phase == "audit_rejected":
            current = await product_list.confirm_row_after_audit_save(page, row.row_key)
        else:
            current = await product_list.confirm_row_after_save(page, row.row_key)
    except Exception as exc:  # noqa: BLE001
        return ProcessResult(
            title=title,
            outcome=Outcome.FAIL,
            message=f"保存后列表校验失败: {exc}",
            extra={**extra, "stage": "verify_failed"},
        )
    if current is None:
        return ProcessResult(
            title=title,
            outcome=Outcome.DONE,
            message="保存后已离开当前列表",
            extra={**extra, "stage": "verified_absent"},
        )
    if current.status in (
        ProductStatus.IN_REVIEW,
        ProductStatus.SELLING,
        ProductStatus.APPROVED,
        ProductStatus.SOLD_OUT,
    ):
        return ProcessResult(
            title=title,
            outcome=Outcome.SUBMITTED,
            message=f"保存后状态={current.status.value}",
            extra={**extra, "stage": "verified_submitted"},
        )
    return ProcessResult(
        title=title,
        outcome=Outcome.FAIL,
        message=f"保存后仍在列表，状态={current.status.value}",
        extra={**extra, "stage": "still_present"},
    )


__all__ = ["repair_audit_in_edit", "repair_in_edit"]
