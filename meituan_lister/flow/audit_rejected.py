"""审核驳回独立列表的修复流程。"""

from __future__ import annotations

from typing import Any, Callable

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
    await product_list.goto_table_page_num(page, page_num)


def _emit(on_event: EventCallback | None, event: RunEvent) -> None:
    if on_event is None:
        return
    try:
        on_event(event)
    except Exception:  # noqa: BLE001
        pass


def _stop(stop_event: Any) -> bool:
    return bool(stop_event is not None and getattr(stop_event, "is_set", lambda: False)())


async def run_audit_rejected(
    page,
    *,
    rewriter: TitleRewriter | None = None,
    max_items: int | None = None,
    stop_event: Any = None,
    on_event: EventCallback | None = None,
    dry_run: bool = False,
) -> RunSummary:
    """扫描“商品审核 → 审核驳回”，修复堆砌/蹭词并保存。"""
    summary = RunSummary(status=RunStatus.LIST_READY)
    handled: set[str] = set()
    processed = 0
    page_num = 1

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

    while True:
        if _stop(stop_event):
            summary.status = RunStatus.STOPPED
            summary.stop_reason = "收到停止请求"
            break

        await product_list.ensure_list_fully_rendered(page)
        rows = await product_list.scan_audit_rows(page)
        candidates = [
            row
            for row in rows
            if row.status == ProductStatus.REJECTED
            and row.row_key
            and row.row_key not in handled
        ]
        _emit(
            on_event,
            RunEvent(
                "audit_page_scan",
                RunStatus.SCANNING_PAGE,
                page=page_num,
                message=f"审核驳回第 {page_num} 页：可见 {len(rows)} 行，待处理 {len(candidates)} 行",
            ),
        )
        summary.audit_total += len(candidates)

        for row in candidates:
            if _stop(stop_event):
                summary.status = RunStatus.STOPPED
                summary.stop_reason = "收到停止请求"
                break
            if max_items is not None and processed >= max_items:
                summary.status = RunStatus.STOPPED
                summary.stop_reason = f"达到处理上限 {max_items}"
                break

            handled.add(row.row_key)
            processed += 1
            issues = audit_page.parse_audit_text(row.audit_text, source="list_row")
            if dry_run:
                scan_result = None
                try:
                    await product_list.click_row_audit_edit(
                        page, title=row.title, row_key=row.row_key
                    )
                    scan_result = await repair_audit_in_edit(
                        page,
                        row,
                        rewriter=None,
                    )
                    page_issues = scan_result.extra.get("issues") or []
                    message = (
                        "只读扫描："
                        + "；".join(
                            str(item.get("raw_text", ""))
                            for item in page_issues
                            if isinstance(item, dict) and item.get("raw_text")
                        )
                        if page_issues
                        else "只读扫描：列表与编辑页均未读到报错"
                    )
                except Exception as exc:  # noqa: BLE001
                    message = f"只读扫描失败: {exc}"
                summary.processed += 1
                summary.skipped += 1
                _emit(
                    on_event,
                    RunEvent(
                        "audit_item_done",
                        RunStatus.PROCESSING_ITEM,
                        page=page_num,
                        row_key=row.row_key,
                        title=row.title,
                        stage="dry_run",
                        message=message,
                        summary=summary,
                    ),
                )
                try:
                    # 从编辑页返回时 URL 仍是 audit，但 Tab 可能已重置为「全部商品」。
                    await _goto_audit_page(page, page_num)
                except Exception:  # noqa: BLE001
                    pass
                continue
            _emit(
                on_event,
                RunEvent(
                    "audit_item_start",
                    RunStatus.PROCESSING_ITEM,
                    page=page_num,
                    row_key=row.row_key,
                    title=row.title,
                    stage="process_one",
                    message="进入编辑页扫描全部审核报错"
                    + (
                        f"（列表提示：{audit_page.issues_summary(issues)}）"
                        if issues
                        else "（列表未读到报错，继续检查编辑页）"
                    ),
                ),
            )
            try:
                await product_list.dismiss_blocking_modals(page)
                await product_list.click_row_audit_edit(
                    page, title=row.title, row_key=row.row_key
                )
                result = await repair_audit_in_edit(
                    page,
                    row,
                    rewriter=rewriter,
                )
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

            # 回到审核驳回列表的同一页
            try:
                # 从编辑页返回时 URL 仍是 audit，但 Tab 可能已重置为「全部商品」。
                await _goto_audit_page(page, page_num)
            except Exception:  # noqa: BLE001
                pass

        if summary.status == RunStatus.STOPPED:
            break

        info = await product_list.read_page_info(page, include_row_keys=False)
        if not info.has_next:
            summary.status = RunStatus.COMPLETED
            summary.stop_reason = "审核驳回列表处理完成"
            break
        page_num = (info.current or page_num) + 1
        try:
            await _goto_audit_page(page, page_num)
        except Exception as exc:  # noqa: BLE001
            summary.status = RunStatus.STOPPED
            summary.stop_reason = f"审核驳回翻页失败: {exc}"
            break

    _emit(
        on_event,
        RunEvent(
            "audit_completed",
            summary.status,
            message=(
                f"审核驳回完成：扫描 {summary.audit_total}，成功 {summary.audit_done}，"
                f"人工 {summary.audit_manual}，{summary.stop_reason}"
            ),
            summary=summary,
        ),
    )
    return summary


__all__ = ["run_audit_rejected"]
