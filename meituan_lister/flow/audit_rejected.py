"""审核驳回独立列表：先扫描目标驳回原因，再逐项改写标题并保存。"""

from __future__ import annotations

from typing import Any, Callable
from urllib.parse import urlencode, urlsplit

from meituan_lister.domain.models import (
    ListRow,
    ProcessResult,
    RunEvent,
    RunStatus,
    RunSummary,
)
from meituan_lister.domain.rules import Outcome, ProductStatus
from meituan_lister.flow.repair import repair_audit_in_edit
from meituan_lister.io.progress import append_result
from meituan_lister.llm.rewriter import TitleRewriter
from meituan_lister.pages import audit as audit_page
from meituan_lister.pages import product_list


EventCallback = Callable[[RunEvent], Any]


async def _goto_audit_page(page, page_num: int) -> None:
    """返回审核驳回列表并恢复 100 条/页，再定位到指定页。"""
    await product_list.ensure_audit_rejected(page)
    await product_list.ensure_audit_page_size(page, 100)
    await product_list.ensure_audit_rejected(page)
    try:
        await product_list.goto_table_page_num(page, page_num)
    except Exception:
        # 保存后的全量回读可能留下旧列表 hash；恢复审核路由而非已下架路由。
        parsed = urlsplit(page.url)
        query = urlencode({
            "tabName": "rejected",
            "pageNum": str(page_num),
            "pageSize": "100",
        })
        target = (
            f"{parsed.scheme or 'https'}://{parsed.netloc or 'yiyao.meituan.com'}"
            f"{parsed.path or '/main/frame'}#/page/product/list/audit?{query}"
        )
        await page.goto(target, wait_until="domcontentloaded")
        await product_list.ensure_audit_rejected(page)
    await product_list.ensure_list_fully_rendered(page)


def _emit(on_event: EventCallback | None, event: RunEvent) -> None:
    if on_event is None:
        return
    try:
        on_event(event)
    except Exception:  # noqa: BLE001
        pass


def _stop(stop_event: Any) -> bool:
    return bool(stop_event is not None and getattr(stop_event, "is_set", lambda: False)())


def _is_target_stacking_rejection(text: str) -> bool:
    """仅匹配本次要处理的堆砌/蹭词驳回结论，兼容全角标点。"""
    return "商品信息存在堆砌或蹭词" in audit_page.normalize_text(text)


def _stacking_candidates(rows: list[ListRow], handled: set[str]) -> list[ListRow]:
    """只领取列表审核结果明确包含本次目标驳回结论的商品。"""
    return [
        row
        for row in rows
        if row.status == ProductStatus.REJECTED
        and row.row_key
        and row.row_key not in handled
        and _is_target_stacking_rejection(row.audit_text)
    ]


def _finish(
    summary: RunSummary,
    on_event: EventCallback | None,
) -> RunSummary:
    _emit(
        on_event,
        RunEvent(
            "audit_completed",
            summary.status,
            message=(
                f"审核驳回完成：目标 {summary.audit_total}，成功 {summary.audit_done}，"
                f"人工 {summary.audit_manual}，{summary.stop_reason}"
            ),
            summary=summary,
        ),
    )
    return summary


async def _inventory_stacking_candidates(
    page,
    *,
    stop_event: Any,
    on_event: EventCallback | None,
    summary: RunSummary,
) -> list[tuple[ListRow, int]] | None:
    """先完成全分页只读扫描，目标数量确定前不打开编辑页。"""
    plan: list[tuple[ListRow, int]] = []
    handled: set[str] = set()
    page_num = 1
    empty_retries = 0
    while True:
        if _stop(stop_event):
            summary.status = RunStatus.STOPPED
            summary.stop_reason = "收到停止请求"
            return None
        try:
            await product_list.ensure_list_fully_rendered(page)
            rows = await product_list.scan_audit_rows(page)
            if not rows and page_num == 1 and empty_retries < 2:
                # 切换每页条数后旧 iframe 可能尚未重绘；不能立即把空表当成 0 个目标。
                empty_retries += 1
                _emit(
                    on_event,
                    RunEvent(
                        "audit_scan_retry",
                        RunStatus.SCANNING_PAGE,
                        page=page_num,
                        stage="empty_first_read",
                        message="审核驳回列表首次读取为空，等待重绘后重试",
                    ),
                )
                await _goto_audit_page(page, page_num)
                continue
            candidates = _stacking_candidates(rows, handled)
            info = await product_list.read_page_info(page, include_row_keys=False)
        except Exception as exc:  # noqa: BLE001
            summary.status = RunStatus.STOPPED
            summary.stop_reason = f"审核驳回第 {page_num} 页扫描失败: {exc}"
            return None

        for row in candidates:
            handled.add(row.row_key)
            plan.append((row, page_num))
            _emit(
                on_event,
                RunEvent(
                    "audit_issue_found",
                    RunStatus.SCANNING_PAGE,
                    page=page_num,
                    row_key=row.row_key,
                    title=row.title,
                    stage="inventory",
                    message=row.audit_text,
                ),
            )
        summary.audit_total = len(plan)
        _emit(
            on_event,
            RunEvent(
                "audit_page_scan",
                RunStatus.SCANNING_PAGE,
                page=page_num,
                total_pages=info.total,
                message=(
                    f"审核驳回第 {page_num} 页：可见 {len(rows)} 行，"
                    f"本页新增堆砌/蹭词 {len(candidates)} 行，累计目标 {len(plan)} 行"
                ),
                summary=summary,
            ),
        )
        if not info.has_next:
            return plan
        page_num = (info.current or page_num) + 1
        try:
            await _goto_audit_page(page, page_num)
        except Exception as exc:  # noqa: BLE001
            summary.status = RunStatus.STOPPED
            summary.stop_reason = f"审核驳回翻页失败: {exc}"
            return None


async def run_audit_rejected(
    page,
    *,
    rewriter: TitleRewriter | None = None,
    max_items: int | None = None,
    stop_event: Any = None,
    on_event: EventCallback | None = None,
    dry_run: bool = False,
) -> RunSummary:
    """先扫描堆砌/蹭词驳回数量，再逐项 LLM 改写标题、上架保存并验证。"""
    summary = RunSummary(status=RunStatus.LIST_READY)
    try:
        await product_list.ensure_audit_rejected(page)
        await product_list.ensure_audit_page_size(page, 100)
        # 切换每页条数会让审核页回落到「全部商品」，必须重新确认「审核驳回」Tab。
        await product_list.ensure_audit_rejected(page)
    except Exception as exc:  # noqa: BLE001
        summary.stop_reason = f"进入审核驳回列表失败: {exc}"
        summary.status = RunStatus.STOPPED
        _emit(on_event, RunEvent("audit_nav_failed", RunStatus.STOPPED, message=str(exc)))
        return summary

    _emit(on_event, RunEvent("audit_scan_start", RunStatus.SCANNING_PAGE))
    try:
        # 审核 Tab 没有稳定 URL 页码；从上一轮停留的末页启动必须显式回首页。
        await product_list.goto_table_page_num(page, 1)
    except Exception as exc:  # noqa: BLE001
        summary.status = RunStatus.STOPPED
        summary.stop_reason = f"审核驳回扫描回到第 1 页失败: {exc}"
        return _finish(summary, on_event)
    plan = await _inventory_stacking_candidates(
        page,
        stop_event=stop_event,
        on_event=on_event,
        summary=summary,
    )
    if plan is None:
        return _finish(summary, on_event)

    _emit(
        on_event,
        RunEvent(
            "audit_scan_complete",
            RunStatus.LIST_READY,
            message=f"全部分页扫描完成：目标驳回 {len(plan)} 个",
            summary=summary,
        ),
    )
    if dry_run:
        summary.status = RunStatus.COMPLETED
        summary.stop_reason = f"只读扫描完成，确认堆砌/蹭词驳回 {len(plan)} 个，未打开编辑页"
        return _finish(summary, on_event)

    for index, (row, page_num) in enumerate(plan, start=1):
        if _stop(stop_event):
            summary.status = RunStatus.STOPPED
            summary.stop_reason = "收到停止请求"
            break
        if max_items is not None and summary.processed >= max_items:
            summary.status = RunStatus.STOPPED
            summary.stop_reason = f"达到处理上限 {max_items}"
            break
        if index == 1 or summary.processed > 0:
            try:
                await _goto_audit_page(page, page_num)
            except Exception as exc:  # noqa: BLE001
                summary.status = RunStatus.STOPPED
                summary.stop_reason = f"返回审核驳回第 {page_num} 页失败: {exc}"
                break
        _emit(
            on_event,
            RunEvent(
                "audit_item_start",
                RunStatus.PROCESSING_ITEM,
                page=page_num,
                row_key=row.row_key,
                title=row.title,
                stage="process_one",
                message=f"处理目标驳回 {index}/{len(plan)}：进入立即修改",
            ),
        )
        try:
            await product_list.dismiss_blocking_modals(page)
            await product_list.click_row_audit_edit(
                page, title=row.title, row_key=row.row_key
            )
            result = await repair_audit_in_edit(page, row, rewriter=rewriter)
        except Exception as exc:  # noqa: BLE001
            result = ProcessResult(
                title=row.title,
                outcome=Outcome.FAIL,
                message=f"审核驳回处理异常: {exc}",
                extra={"row_key": row.row_key, "phase": "audit_rejected"},
            )

        if isinstance(result.extra.get("llm"), dict):
            summary.llm_rewritten += 1
        if result.extra.get("stage") == "llm_failed":
            summary.llm_failed += 1
        summary.add(result)
        try:
            append_result(result)
        except OSError as exc:
            _emit(
                on_event,
                RunEvent(
                    "progress_write_failed",
                    RunStatus.PROCESSING_ITEM,
                    page=page_num,
                    row_key=row.row_key,
                    title=row.title,
                    stage="progress_write",
                    error_type="ProgressWriteError",
                    message=str(exc),
                    summary=summary,
                ),
            )
        if result.outcome in (Outcome.DONE, Outcome.SUBMITTED):
            summary.audit_done += 1
        elif result.outcome in (Outcome.NEED_HUMAN, Outcome.BLOCKED, Outcome.SKIP):
            summary.audit_manual += 1
        _emit(
            on_event,
            RunEvent(
                "audit_item_done",
                RunStatus.PROCESSING_ITEM,
                page=page_num,
                row_key=row.row_key,
                title=row.title,
                stage=result.outcome.value,
                message=result.message,
                summary=summary,
            ),
        )
        await product_list.dismiss_blocking_modals(page)
    else:
        summary.status = RunStatus.COMPLETED
        summary.stop_reason = "目标驳回商品处理完成"

    return _finish(summary, on_event)


__all__ = ["run_audit_rejected"]
