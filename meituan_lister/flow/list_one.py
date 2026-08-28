"""单品处理流程：按状态分流。"""

from __future__ import annotations

import asyncio
import random
from typing import Optional

from playwright.async_api import Page

import config
from meituan_lister.browser.frames import get_frame, reload_and_get_frame
from meituan_lister.domain.models import CategoryPath, ListRow, ProcessResult
from meituan_lister.domain.rules import (
    Outcome,
    ProductStatus,
    match_leaf,
    target_category_for_title,
)
from meituan_lister.pages import category as category_page
from meituan_lister.pages import edit_form
from meituan_lister.pages import product_list
from meituan_lister.pages import selectors as S
from meituan_lister.pages.edit_form import BlockedError, ManualRequiredError


async def _human_delay() -> None:
    lo, hi = config.ACTION_DELAY_RANGE
    await asyncio.sleep(random.uniform(lo, hi))


async def process_one(
    page: Page,
    row: ListRow,
    selected_categories: frozenset[CategoryPath] = frozenset(),
) -> ProcessResult:
    """处理当前页上的一个商品行。"""
    title = row.title
    try:
        # 清单候选只要求 DOWN + 稳定主键；原因、行级上架不再提前拦截。
        # 详情页类目、字段、登录和验证码等最终门禁仍由后续流程严格执行。
        if row.status != ProductStatus.DOWN or not (row.row_key or "").strip():
            return ProcessResult(
                title=title,
                outcome=Outcome.SKIP,
                message=(
                    f"不符合已下架稳定主键处理条件: {row.status.value}, "
                    f"key={row.row_key or '-'}"
                ),
            )

        return await _repair_and_uplist(page, row, selected_categories)
    except BlockedError as exc:
        return ProcessResult(title=title, outcome=Outcome.BLOCKED, message=str(exc))
    except ManualRequiredError as exc:
        return ProcessResult(title=title, outcome=Outcome.NEED_HUMAN, message=str(exc))
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        if any(k in msg for k in ("验证码", "登录", "扫码", "安全验证")):
            return ProcessResult(title=title, outcome=Outcome.NEED_HUMAN, message=msg)
        return ProcessResult(title=title, outcome=Outcome.FAIL, message=msg)


async def _uplist_only(page: Page, row: ListRow) -> ProcessResult:
    """审核中且已有行级上架：直接上架并验证。"""
    title = row.title
    await _human_delay()
    await product_list.click_row_uplist(page, title=title, row_key=row.row_key)
    await _human_delay()
    ok = await product_list.verify_absent(page, title=title, row_key=row.row_key)
    if ok:
        return ProcessResult(
            title=title, outcome=Outcome.DONE, message="行级上架后已消失"
        )
    return ProcessResult(
        title=title,
        outcome=Outcome.FAIL,
        message="已点上架但刷新后仍在列表",
    )


async def _repair_and_uplist(
    page: Page,
    row: ListRow,
    selected_categories: frozenset[CategoryPath],
) -> ProcessResult:
    """已下架：扫描 → 门禁 → 类目 → 标红字段 → 详情上架 → 保存。"""
    title = row.title
    target = target_category_for_title(title)
    leaf = target.level3
    await _human_delay()
    await product_list.click_row_edit(page, title=title, row_key=row.row_key)
    await _human_delay()

    frame = get_frame(page)
    # 等编辑页关键控件出现，并尽量等 loading 遮罩散去。
    await frame.locator(S.SAVE_BUTTON).first.wait_for(state="visible", timeout=25000)
    try:
        await frame.locator("div#row_id_category").first.wait_for(
            state="visible", timeout=15000
        )
    except Exception:  # noqa: BLE001
        pass
    await asyncio.sleep(1.0)
    initial_scan = await edit_form.scan_detail_fields(frame, row.row_key, title)
    current = await category_page.read_category_path(frame)
    base_extra = {
        "current_category": current.display if current else None,
        "target_category": target.display,
        "selected_category": target in selected_categories,
        "fields": [field.to_dict() for field in initial_scan.fields],
        "red_fields": [field.to_dict() for field in initial_scan.red_fields],
    }
    if current is None:
        return ProcessResult(
            title=title,
            outcome=Outcome.SKIP,
            leaf=leaf,
            message="当前完整三级类目无法读取，未执行修改",
            extra={**base_extra, "decision": "category_unreadable"},
        )
    if target not in selected_categories:
        return ProcessResult(
            title=title,
            outcome=Outcome.SKIP,
            leaf=leaf,
            message=f"目标类目未勾选: {target.display}",
            extra={**base_extra, "decision": "skip_category_not_selected"},
        )

    await category_page.select_category(page, target)
    await _human_delay()

    await edit_form.trigger_validation(frame)
    await _human_delay()
    validation_scan = await edit_form.scan_detail_fields(frame, row.row_key, title)
    decisions = await edit_form.fill_required(frame, validation_scan)
    await _human_delay()
    # 保留 v1.0.11 的真实产地下拉操作，且失败时转人工，不带错保存。
    await edit_form.select_origin_domestic(frame, validation_scan)
    await _human_delay()
    await edit_form.select_sell_status_up(frame)
    await _human_delay()
    await edit_form.save_and_wait_list(page, frame)
    result_extra = {
        **base_extra,
        "fields": [field.to_dict() for field in validation_scan.fields],
        "red_fields": [field.to_dict() for field in validation_scan.red_fields],
        "actions": [
            {"field": item.field, "action": item.action, "reason": item.reason}
            for item in decisions
        ],
        "decision": "processed",
    }

    # 保存后仅按稳定 row_key 轮询目标行，不重扫当前页所有商品。
    current = await product_list.confirm_row_after_save(page, row.row_key)
    if current is None:
        return ProcessResult(
            title=title,
            outcome=Outcome.DONE,
            leaf=leaf,
            message="详情页选择上架并保存后，已从已下架列表消失",
            extra=result_extra,
        )
    if current.status == ProductStatus.DOWN and current.has_row_uplist:
        await _human_delay()
        await product_list.click_row_uplist(page, title=title, row_key=row.row_key)
        await _human_delay()
        ok = await product_list.verify_absent(page, title=title, row_key=row.row_key)
        if ok:
            return ProcessResult(
                title=title,
                outcome=Outcome.DONE,
                leaf=leaf,
                message="详情页上架保存后，行级上架兜底成功",
                extra=result_extra,
            )
    return ProcessResult(
        title=title,
        outcome=Outcome.FAIL,
        leaf=leaf,
        message="详情页保存后商品仍在已下架列表，且无法完成行级上架兜底",
        extra={**result_extra, "decision": "row_fallback_failed"},
    )


async def _handle_rejected(page: Page, row: ListRow) -> ProcessResult:
    """审核驳回：可编辑则修复；锁定则同意不改图并重提审。"""
    title = row.title
    leaf = match_leaf(title)
    await _human_delay()
    await product_list.click_row_edit(page, title=title, row_key=row.row_key)
    await _human_delay()
    frame = get_frame(page)

    if await edit_form.is_category_editable(frame):
        await category_page.select_category(page, leaf)
        await edit_form.trigger_validation(frame)
        await edit_form.fill_required(frame)
        await edit_form.save_and_wait_list(page, frame)
    else:
        await edit_form.locked_reject_resubmit(frame)

    await reload_and_get_frame(page)
    try:
        await product_list.ensure_down_list(page)
    except Exception:  # noqa: BLE001
        pass
    # 驳回默认目标是离开「审核驳回」；若出现行级上架再尝试上架
    rows = await product_list.scan_visible_rows(page)
    current: Optional[ListRow] = None
    if row.row_key:
        current = next((r for r in rows if r.row_key == row.row_key), None)
    if current is None:
        current = next((r for r in rows if r.title == title), None)
    if current is None:
        # 可能翻页或筛选变化；保守记 submitted
        return ProcessResult(
            title=title,
            outcome=Outcome.SUBMITTED,
            leaf=leaf,
            message="刷新后当前页未见该行（可能已变状态）",
        )
    if current.status == ProductStatus.REJECTED:
        return ProcessResult(
            title=title,
            outcome=Outcome.FAIL,
            leaf=leaf,
            message="重提后仍为审核驳回",
        )
    if current.has_row_uplist:
        await product_list.click_row_uplist(
            page, title=title, row_key=current.row_key or row.row_key
        )
        ok = await product_list.verify_absent(
            page, title=title, row_key=current.row_key or row.row_key
        )
        if ok:
            return ProcessResult(
                title=title,
                outcome=Outcome.DONE,
                leaf=leaf,
                message="驳回修复后上架成功",
            )
    return ProcessResult(
        title=title,
        outcome=Outcome.SUBMITTED,
        leaf=leaf,
        message=f"已处理，当前状态={current.status.value}",
    )
