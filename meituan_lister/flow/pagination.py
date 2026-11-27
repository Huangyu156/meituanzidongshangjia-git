# -*- coding: utf-8 -*-
"""跨分页调度：先全量扫描建清单，再回第一页按清单处理，避免每件商品后重扫。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from playwright.async_api import Page

import config
from meituan_lister.domain.models import (
    CategoryPath,
    ListRow,
    PageScanStats,
    PageInfo,
    ProcessResult,
    RunEvent,
    RunStatus,
    RunSummary,
)
from meituan_lister.domain.rules import (
    CATEGORY_SCOPE_REASON,
    REVIEW_REJECTED_REASON,
    Outcome,
    ProductStatus,
)
from meituan_lister.flow.uplist_first import process_downlist_row
from meituan_lister.io.progress import append_result
from meituan_lister.pages import product_list

EventCallback = Callable[[RunEvent], Any]


async def process_one(page, row, selected_categories=None, *, rewriter=None):
    """兼容旧测试/调用方的单品入口；实际走新上架优先流程。"""
    return await process_downlist_row(page, row, rewriter=rewriter)


def _error_details(
    *,
    row_key: str = "",
    page: int = 0,
    stage: str,
    error: Exception | None = None,
    error_type: str = "",
    message: str = "",
) -> dict[str, object]:
    """生成可持久化、可展示的精确错误信息。"""
    return {
        "row_key": row_key,
        "page": page,
        "stage": stage,
        "error_type": error_type
        or (type(error).__name__ if error else "ProcessFailure"),
        "message": message or (str(error) if error else ""),
    }


def _enrich_item_result(
    result: ProcessResult,
    row_key: str,
    page_info: PageInfo,
) -> ProcessResult:
    """为失败结果创建带上下文的副本，不修改单品流程返回值。"""
    if result.outcome != Outcome.FAIL:
        return result
    extra = dict(result.extra)
    existing = extra.get("error")
    if isinstance(existing, dict):
        details = dict(existing)
        details.setdefault("row_key", row_key)
        details.setdefault("page", page_info.current)
        details.setdefault("stage", "process_one")
        details.setdefault("error_type", "ProcessFailure")
        details.setdefault("message", result.message)
    else:
        details = _error_details(
            row_key=row_key,
            page=page_info.current,
            stage="process_one",
            message=result.message,
        )
    extra["error"] = details
    return replace(result, extra=extra)


def _stop_requested(stop_event: Any) -> bool:
    return stop_event is not None and bool(stop_event.is_set())


async def _ensure_list_page_size(
    page: Page,
    on_event: EventCallback | None = None,
    page_info: PageInfo | None = None,
) -> None:
    """把已下架列表切换到配置的每页条数，失败时抛出让恢复循环处理。"""
    target = int(getattr(config, "LIST_PAGE_SIZE", 100))
    before = None
    try:
        before = await product_list.read_page_size(page)
    except Exception:  # noqa: BLE001
        before = None
    if before == target:
        return
    await product_list.ensure_page_size(page, target)
    _emit(
        on_event,
        _event(
            "page_size_ready",
            RunStatus.LIST_READY,
            page_info,
            stage="page_size",
            message=f"每页条数已切换为 {target}（原={before}）",
        ),
    )


def _emit(on_event: EventCallback | None, event: RunEvent) -> None:
    """通知观察者；回调失败不能影响浏览器调度。"""
    if on_event is None:
        return
    try:
        on_event(event)
    except Exception:  # noqa: BLE001
        pass


def _event(
    kind: str,
    status: RunStatus,
    page_info: PageInfo | None = None,
    **fields: Any,
) -> RunEvent:
    return RunEvent(
        kind=kind,
        status=status,
        page=page_info.current if page_info else 0,
        total_pages=page_info.total if page_info else None,
        **fields,
    )


def _page_identity(page_info: PageInfo) -> tuple[int, str, tuple[str, ...]]:
    """生成稳定页身份，页码相同时仍依靠可见行主键区分页面。"""
    return (
        page_info.current,
        page_info.first_row_key,
        page_info.row_keys,
    )


def _page_scan_stats(
    rows: list[ListRow],
    actionable: list[ListRow],
    seen_keys: set[str],
) -> PageScanStats:
    """统计扫描事实；原因仅用于观测，绝不作为候选早期门禁。"""
    down_rows = [row for row in rows if row.status == ProductStatus.DOWN]
    normalized_reasons = [
        tuple(" ".join(reason.split()) for reason in row.down_reasons if reason.strip())
        for row in rows
    ]
    # 与实际入清单顺序一致：既排除历史页重复，也排除当前页重复主键。
    # 否则 added/duplicates 会和随后 plan 的实际变化不一致。
    candidate_keys_seen = set(seen_keys)
    duplicates = 0
    for row in actionable:
        key = (row.row_key or "").strip()
        if key in candidate_keys_seen:
            duplicates += 1
            continue
        candidate_keys_seen.add(key)
    added = len(actionable) - duplicates
    return PageScanStats(
        visible_rows=len(rows),
        down_rows=len(down_rows),
        down_missing_row_key=sum(
            1 for row in down_rows if not (row.row_key or "").strip()
        ),
        with_row_uplist=sum(1 for row in down_rows if row.has_row_uplist),
        without_row_uplist=sum(1 for row in down_rows if not row.has_row_uplist),
        reasons_readable=sum(1 for reasons in normalized_reasons if reasons),
        reasons_missing=sum(1 for reasons in normalized_reasons if not reasons),
        category_scope_reasons=sum(
            1 for reasons in normalized_reasons if CATEGORY_SCOPE_REASON in reasons
        ),
        review_reasons=sum(
            1 for reasons in normalized_reasons if REVIEW_REJECTED_REASON in reasons
        ),
        candidates_before_dedup=len(actionable),
        added=added,
        duplicates=duplicates,
        hard_excluded=sum(1 for row in down_rows if not (row.row_key or "").strip()),
    )


def _mark_page_completed(
    summary: RunSummary,
    completed_pages: set[tuple[int, str, tuple[str, ...]]],
    page_info: PageInfo,
) -> None:
    identity = _page_identity(page_info)
    if identity not in completed_pages:
        completed_pages.add(identity)
        summary.pages_completed += 1


def _finish_stopped(
    summary: RunSummary,
    on_event: EventCallback | None,
    page_info: PageInfo | None,
) -> RunSummary:
    summary.status = RunStatus.STOP_REQUESTED
    _emit(on_event, _event("stop_requested", RunStatus.STOP_REQUESTED, page_info))
    summary.status = RunStatus.STOPPED
    summary.stop_reason = "收到停止请求"
    _emit(
        on_event,
        _event(
            "stopped",
            RunStatus.STOPPED,
            page_info,
            message=summary.stop_reason,
            summary=summary,
        ),
    )
    return summary


def _finish_completed(
    summary: RunSummary,
    on_event: EventCallback | None,
    page_info: PageInfo | None,
    reason: str,
) -> RunSummary:
    summary.status = RunStatus.COMPLETED
    summary.stop_reason = reason
    _emit(
        on_event,
        _event(
            "completed",
            RunStatus.COMPLETED,
            page_info,
            message=summary.stop_reason,
            summary=summary,
        ),
    )
    return summary


async def _recover_page(
    page: Page,
    summary: RunSummary,
    stop_event: Any,
    on_event: EventCallback | None,
    page_info: PageInfo | None,
    error: Exception,
) -> PageInfo | None:
    """故障后持续恢复列表；只有外部停止才退出等待。"""
    summary.status = RunStatus.RECOVERING_PAGE
    _emit(
        on_event,
        _event(
            "page_recovery",
            RunStatus.RECOVERING_PAGE,
            page_info,
            stage="recovering_page",
            error_type=type(error).__name__,
            message=str(error),
        ),
    )
    interval = max(0.0, float(config.PAGE_RECOVERY_INTERVAL_SECONDS))
    while not _stop_requested(stop_event):
        try:
            await product_list.ensure_down_list(page)
            await _ensure_list_page_size(page, on_event, page_info)
            recovered = await product_list.read_page_info(page)
            summary.status = RunStatus.LIST_READY
            _emit(on_event, _event("list_ready", RunStatus.LIST_READY, recovered))
            return recovered
        except Exception as exc:  # noqa: BLE001
            _emit(
                on_event,
                _event(
                    "page_recovery_retry",
                    RunStatus.RECOVERING_PAGE,
                    page_info,
                    stage="recovering_page",
                    error_type=type(exc).__name__,
                    message=str(exc),
                ),
            )
            if interval > 0:
                await asyncio.sleep(interval)
    return None


async def _confirm_last_page(page: Page, first_read: PageInfo) -> PageInfo:
    """末页二次确认，避免 has_next 抖动导致提前结束。"""
    await page.wait_for_timeout(200)
    confirmed = await product_list.read_page_info(page)
    if confirmed.has_next:
        return confirmed
    if confirmed.current != first_read.current:
        raise product_list.PaginationStalledError(
            "确认末页时页码发生变化，分页状态不稳定"
        )
    if confirmed.total is not None and confirmed.current < confirmed.total:
        raise product_list.PaginationStalledError(
            f"分页状态矛盾：当前第 {confirmed.current} 页，共 {confirmed.total} 页，"
            "但下一页显示不可用"
        )
    return confirmed


async def _inventory_all_pages(
    page: Page,
    *,
    dry_run: bool,
    stop_event: Any,
    on_event: EventCallback | None,
    summary: RunSummary,
    completed_pages: set[tuple[int, str, tuple[str, ...]]],
    dry_seen: set[tuple[str, str]] | None = None,
) -> tuple[list[tuple[ListRow, int]], PageInfo | None]:
    """阶段一：从当前/第 1 页起逐页扫描一次，建立可操作清单（不处理商品）。"""
    plan: list[tuple[ListRow, int]] = []
    seen_keys: set[str] = set()
    if dry_seen is None:
        dry_seen = set()

    # 清单扫描统一从第 1 页开始，避免从中间页开始漏扫
    page_info = await product_list.read_page_info(page)
    arrived_via_next = False
    visited_page_nums: set[int] = set()
    if page_info.current != 1:
        _emit(
            on_event,
            _event(
                "goto_first_for_inventory",
                RunStatus.SCANNING_PAGE,
                page_info,
                stage="inventory",
                message=f"清单扫描前回到第 1 页（当前第 {page_info.current} 页）",
            ),
        )
    try:
        page_info = await product_list.goto_list_page_num(page, 1)
    except Exception:  # noqa: BLE001
        if page_info.current != 1:
            raise

    while True:
        if _stop_requested(stop_event):
            return plan, page_info

        summary.status = RunStatus.SCANNING_PAGE
        _emit(
            on_event,
            _event(
                "page_scan",
                RunStatus.SCANNING_PAGE,
                page_info,
                stage="inventory",
                message=(
                    f"清单扫描第 {page_info.current} 页"
                    + (
                        f"／共 {page_info.total} 页"
                        if page_info.total is not None
                        else ""
                    )
                ),
            ),
        )
        await product_list.ensure_list_fully_rendered(page)
        rows = await product_list.scan_visible_rows(page)
        # 轻量回读分页（不扫 100 行主键）；行主键直接复用本页扫描结果
        light = await product_list.read_page_info(page, include_row_keys=False)
        scanned_keys = tuple(
            (r.row_key or "").strip() for r in rows if (r.row_key or "").strip()
        )
        page_info = PageInfo(
            current=light.current,
            total=light.total,
            has_next=light.has_next,
            first_row_key=scanned_keys[0] if scanned_keys else "",
            row_keys=scanned_keys,
        )
        # 仅在首屏/未成功翻页前纠正 has_next 误判；已翻页后信任 DOM，防止死循环
        if (
            not page_info.has_next
            and not arrived_via_next
            and page_info.total is not None
            and page_info.current < page_info.total
        ):
            page_info = PageInfo(
                current=page_info.current,
                total=page_info.total,
                has_next=True,
                first_row_key=page_info.first_row_key,
                row_keys=page_info.row_keys,
            )

        actionable = product_list.pick_uplist_candidates(rows)
        scan_stats = _page_scan_stats(rows, actionable, seen_keys)
        added = 0
        for row in actionable:
            key = (row.row_key or "").strip()
            if not key or key in seen_keys:
                continue
            seen_keys.add(key)
            plan.append((row, page_info.current))
            added += 1
        summary.actionable_total = len(plan)

        if dry_run:
            for row in rows:
                identity = (
                    ("row_key", row.row_key) if row.row_key else ("title", row.title)
                )
                if identity in dry_seen:
                    continue
                dry_seen.add(identity)
                _emit(
                    on_event,
                    _event(
                        "item_scanned",
                        RunStatus.SCANNING_PAGE,
                        page_info,
                        row_key=row.row_key,
                        title=row.title,
                        stage="dry_run",
                        message=row.raw_status_text or row.status.value,
                    ),
                )

        _emit(
            on_event,
            _event(
                "page_scanned",
                RunStatus.SCANNING_PAGE,
                page_info,
                stage="inventory",
                message=(
                    f"第 {page_info.current} 页扫描完成：可见 {scan_stats.visible_rows} 行，"
                    f"DOWN {scan_stats.down_rows}，有/无行级上架 "
                    f"{scan_stats.with_row_uplist}/{scan_stats.without_row_uplist}，"
                    f"原因可读/缺失 {scan_stats.reasons_readable}/{scan_stats.reasons_missing}，"
                    f"经营范围/审核类 {scan_stats.category_scope_reasons}/{scan_stats.review_reasons}，"
                    f"候选前去重 {scan_stats.candidates_before_dedup}，新增 {added}，"
                    f"重复 {scan_stats.duplicates}，硬排除 {scan_stats.hard_excluded}，"
                    f"累计候选 {summary.actionable_total}（has_next={page_info.has_next}）"
                ),
                page_scan_stats=scan_stats,
                summary=summary,
            ),
        )

        if not page_info.has_next:
            _mark_page_completed(summary, completed_pages, page_info)
            break

        target_page = int(page_info.current or 1) + 1
        if page_info.total is not None and target_page > int(page_info.total):
            _mark_page_completed(summary, completed_pages, page_info)
            break
        if target_page in visited_page_nums:
            # 已访问过该页码却仍要求继续翻：停止，避免死循环
            _mark_page_completed(summary, completed_pages, page_info)
            break

        _emit(
            on_event,
            _event(
                "page_turning",
                RunStatus.SCANNING_PAGE,
                page_info,
                stage="inventory",
                message=f"正在翻到第 {target_page} 页…",
            ),
        )
        prev_first_key = (page_info.first_row_key or "").strip()
        prev_keys = tuple(page_info.row_keys or ())

        def _content_same(info: PageInfo) -> bool:
            """URL/页码可能已变，但表格仍是旧页内容。"""
            first = (info.first_row_key or "").strip()
            if prev_first_key and first and first == prev_first_key:
                return True
            if prev_keys and info.row_keys and tuple(info.row_keys) == prev_keys:
                return True
            return False

        # 清单翻页：优先 URL 跳页，但必须看到列表内容变化；否则点下一页。
        next_page_info: PageInfo | None = None
        turn_error: Exception | None = None
        try:
            next_page_info = await product_list.goto_list_page_num(page, target_page)
            if (
                next_page_info.current != target_page
                or _content_same(next_page_info)
            ):
                _emit(
                    on_event,
                    _event(
                        "page_turn_retry_click",
                        RunStatus.SCANNING_PAGE,
                        page_info,
                        stage="inventory",
                        message=(
                            f"URL 跳到第 {target_page} 页后列表内容未变"
                            f"（首行={next_page_info.first_row_key or '-'}），改点下一页"
                        ),
                    ),
                )
                next_page_info = await product_list.click_next_page(page, page_info)
        except Exception as exc:  # noqa: BLE001
            turn_error = exc
            try:
                next_page_info = await product_list.click_next_page(page, page_info)
            except Exception as click_exc:  # noqa: BLE001
                turn_error = click_exc
                next_page_info = None

        if next_page_info is None:
            # 两种翻页都失败：抛出让外层恢复循环处理（与历史行为一致）
            if turn_error is not None:
                raise turn_error
            raise product_list.PaginationStalledError(
                f"翻到第 {target_page} 页失败：URL 跳页与点击下一页均未成功"
            )

        # 仍是同一批商品：结束清单，避免把旧页误记为新页重复候选
        if _content_same(next_page_info) and next_page_info.current == page_info.current:
            _emit(
                on_event,
                _event(
                    "page_turn_stalled",
                    RunStatus.SCANNING_PAGE,
                    page_info,
                    stage="inventory",
                    message=f"翻到第 {target_page} 页未检测到列表变化，结束清单扫描",
                ),
            )
            _mark_page_completed(summary, completed_pages, page_info)
            break

        if _content_same(next_page_info) and next_page_info.current != page_info.current:
            # 页码变了但首行没变：极危险的假翻页，停止并告警，不把旧页当新页扫
            _emit(
                on_event,
                _event(
                    "page_turn_stalled",
                    RunStatus.SCANNING_PAGE,
                    next_page_info,
                    stage="inventory",
                    message=(
                        f"页码已到第 {next_page_info.current} 页，但首行主键仍为"
                        f" {prev_first_key!r}，判定表格未刷新，结束清单扫描"
                    ),
                ),
            )
            _mark_page_completed(summary, completed_pages, page_info)
            break

        if _page_identity(next_page_info) != _page_identity(page_info):
            _mark_page_completed(summary, completed_pages, page_info)
        visited_page_nums.add(int(page_info.current or 1))
        page_info = next_page_info
        arrived_via_next = True
        visited_page_nums.add(int(page_info.current or target_page))

    _emit(
        on_event,
        _event(
            "inventory_done",
            RunStatus.LIST_READY,
            page_info,
            stage="inventory",
            message=(
                f"全部分页扫描完成：扫描页数 {summary.pages_completed}，"
                f"累计候选 {summary.actionable_total} 个"
            ),
            summary=summary,
        ),
    )
    return plan, page_info


async def _process_plan(
    page: Page,
    plan: list[tuple[ListRow, int]],
    selected_categories: frozenset[CategoryPath],
    *,
    stop_event: Any,
    on_event: EventCallback | None,
    summary: RunSummary,
    page_info: PageInfo | None,
    attempted: set[str],
    max_items: int | None = None,
    rewriter: Any = None,
    skip_row_keys: set[str] | None = None,
) -> RunSummary:
    """阶段二：回到第 1 页，按清单逐个处理；处理间隙不整页重扫。"""
    if not plan:
        return _finish_completed(summary, on_event, page_info, "无可操作商品")

    remaining = [
        (row, inv_page)
        for row, inv_page in plan
        if (row.row_key or "").strip() not in attempted
        and not (
            skip_row_keys
            and (row.row_key or "").strip() in skip_row_keys
        )
    ]
    if not remaining:
        return _finish_completed(summary, on_event, page_info, "清单内商品全部处理完成")

    _emit(
        on_event,
        _event(
            "process_phase_start",
            RunStatus.LIST_READY,
            page_info,
            stage="process_plan",
            message=(
                f"回到第 1 页，开始按清单处理 {len(remaining)} 个商品"
                f"（总清单 {len(plan)}，历史跳过 {len(plan) - len(remaining)}）"
            ),
        ),
    )
    try:
        page_info = await product_list.goto_list_page_num(page, 1)
    except Exception:  # noqa: BLE001
        try:
            await product_list.ensure_down_list(page)
        except Exception:  # noqa: BLE001
            pass
        try:
            page_info = await product_list.read_page_info(page)
        except Exception:  # noqa: BLE001
            page_info = page_info or PageInfo(1, None, False)

    total = len(remaining)
    for index, (target, inv_page) in enumerate(remaining, start=1):
        key = (target.row_key or "").strip()
        if not key or key in attempted:
            continue
        if max_items is not None and summary.processed >= max_items:
            return _finish_completed(
                summary, on_event, page_info, f"达到安全处理上限 {max_items} 个"
            )
        if _stop_requested(stop_event):
            return _finish_stopped(summary, on_event, page_info)

        attempted.add(key)
        summary.status = RunStatus.PROCESSING_ITEM
        # 错误上下文优先使用清单扫描时的页码，便于对照后台。
        context_page = PageInfo(
            current=int(inv_page or 1),
            total=page_info.total if page_info else None,
            has_next=False,
            first_row_key=key,
            row_keys=(key,),
        )

        # 主键定位（非整页 scan）；失败仍尝试 process_one，由行定位兜底。
        try:
            await product_list.dismiss_blocking_modals(page)
            await product_list.ensure_down_list(page)
            await product_list.ensure_row_visible(
                page, row_key=target.row_key, title=target.title
            )
        except Exception as locate_exc:  # noqa: BLE001
            _emit(
                on_event,
                _event(
                    "item_locate_warning",
                    RunStatus.PROCESSING_ITEM,
                    context_page,
                    row_key=target.row_key,
                    title=target.title,
                    stage="locate",
                    message=f"定位警告（将继续尝试处理）: {locate_exc}",
                ),
            )

        _emit(
            on_event,
            _event(
                "item_started",
                RunStatus.PROCESSING_ITEM,
                context_page,
                row_key=target.row_key,
                title=target.title,
                stage="process_one",
                message=f"处理进度 {index}/{total}: {target.title}",
            ),
        )
        if rewriter is None:
            result = await process_one(page, target, selected_categories)
        else:
            result = await process_one(
                page, target, selected_categories, rewriter=rewriter
            )
        enriched_result = _enrich_item_result(result, target.row_key, context_page)
        uplist = enriched_result.extra.get("uplist")
        if isinstance(uplist, dict):
            if uplist.get("outcome") == "success":
                summary.uplist_success += 1
            elif uplist.get("outcome") == "failed":
                summary.uplist_failed += 1
        if isinstance(enriched_result.extra.get("llm"), dict):
            summary.llm_rewritten += 1
        if enriched_result.extra.get("stage") == "llm_failed":
            summary.llm_failed += 1
        summary.add(enriched_result)
        try:
            append_result(enriched_result)
        except OSError as exc:
            _emit(
                on_event,
                _event(
                    "progress_write_failed",
                    RunStatus.PROCESSING_ITEM,
                    context_page,
                    row_key=target.row_key,
                    title=target.title,
                    stage="progress_write",
                    error_type="ProgressWriteError",
                    message=str(exc),
                    summary=summary,
                ),
            )
        _emit(
            on_event,
            _event(
                "item_finished",
                RunStatus.PROCESSING_ITEM,
                context_page,
                row_key=target.row_key,
                title=target.title,
                stage=enriched_result.outcome.value,
                message=enriched_result.message,
                summary=summary,
            ),
        )
        await product_list.dismiss_blocking_modals(page)
        if enriched_result.outcome == Outcome.NEED_HUMAN and any(
            token in enriched_result.message
            for token in ("登录", "验证码", "滑块", "安全验证")
        ):
            summary.status = RunStatus.WAITING_HUMAN
            summary.stop_reason = f"需要人工介入: {enriched_result.message}"
            _emit(
                on_event,
                _event(
                    "waiting_human",
                    RunStatus.WAITING_HUMAN,
                    context_page,
                    row_key=target.row_key,
                    title=target.title,
                    message=enriched_result.message,
                    summary=summary,
                ),
            )
            return summary
        # 关键：不在此处 scan_visible_rows / ensure_page_size。

    return _finish_completed(summary, on_event, page_info, "清单内商品全部处理完成")


async def run_all_pages(
    page: Page,
    selected_categories: frozenset[CategoryPath],
    dry_run: bool = False,
    stop_event: Any = None,
    on_event: EventCallback | None = None,
    max_items: int | None = None,
    rewriter: Any = None,
    skip_row_keys: set[str] | None = None,
) -> RunSummary:
    """先全页扫描建清单，再回第一页按清单处理（避免每件后重扫）。"""
    summary = RunSummary(status=RunStatus.LIST_READY)
    completed_pages: set[tuple[int, str, tuple[str, ...]]] = set()
    page_info: PageInfo | None = None
    plan: list[tuple[ListRow, int]] = []
    attempted: set[str] = set()
    dry_seen: set[tuple[str, str]] = set()
    inventory_done = False
    _emit(on_event, _event("list_ready", RunStatus.LIST_READY))
    while True:
        if _stop_requested(stop_event):
            return _finish_stopped(summary, on_event, page_info)

        try:
            await _ensure_list_page_size(page, on_event, page_info)

            if not inventory_done:
                plan, page_info = await _inventory_all_pages(
                    page,
                    dry_run=dry_run,
                    stop_event=stop_event,
                    on_event=on_event,
                    summary=summary,
                    completed_pages=completed_pages,
                    dry_seen=dry_seen,
                )
                if _stop_requested(stop_event):
                    return _finish_stopped(summary, on_event, page_info)
                inventory_done = True
                if dry_run:
                    return _finish_completed(
                        summary,
                        on_event,
                        page_info,
                        f"只读扫描完成（清单可操作 {len(plan)} 个）",
                    )

            return await _process_plan(
                page,
                plan,
                selected_categories,
                stop_event=stop_event,
                on_event=on_event,
                summary=summary,
                page_info=page_info,
                attempted=attempted,
                max_items=max_items,
                rewriter=rewriter,
                skip_row_keys=skip_row_keys,
            )
        except Exception as exc:  # noqa: BLE001
            failed_page_info = page_info
            recovered_page_info = await _recover_page(
                page, summary, stop_event, on_event, failed_page_info, exc
            )
            if recovered_page_info is None:
                return _finish_stopped(summary, on_event, recovered_page_info)
            page_info = recovered_page_info
            if not inventory_done:
                plan = []
                completed_pages.clear()
                summary.pages_completed = 0
            # 处理阶段异常：保留 plan/attempted，恢复后继续未处理项。
