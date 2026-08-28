"""兼容单页处理助手：由全页分页调度器复用，不代表产品范围仅当前页。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List

from playwright.async_api import Page

from meituan_lister.domain.models import CategoryPath, ProcessResult
from meituan_lister.domain.rules import Outcome
from meituan_lister.flow.list_one import process_one
from meituan_lister.io.progress import append_result, log_line
from meituan_lister.pages import product_list


@dataclass
class LoopSummary:
    """一次运行摘要。"""

    scanned_initial: int = 0
    processed: int = 0
    results: List[ProcessResult] = field(default_factory=list)
    stop_reason: str = ""


def claim_next_actionable(rows, attempted: set[str]):
    """领取当前已扫描分页中首个尚未尝试的安全候选。"""
    return next(
        (
            row
            for row in product_list.pick_actionable(rows)
            if row.row_key not in attempted
        ),
        None,
    )


async def run_current_page_loop(
    page: Page,
    dry_run: bool = False,
    selected_categories: frozenset[CategoryPath] = frozenset(),
) -> LoopSummary:
    """兼容单页处理循环；全页产品流程由分页调度器负责推进。"""
    summary = LoopSummary()
    # 本轮已尝试过的行主键，避免同名商品互相吞掉、也避免同一失败行死循环
    attempted: set[str] = set()

    initial_rows = await product_list.scan_visible_rows(page)
    summary.scanned_initial = len(initial_rows)
    actionable = product_list.pick_actionable(initial_rows)
    log_line(
        f"兼容单页助手扫描 {len(initial_rows)} 行，可操作 {len(actionable)} 行"
        + ("（dry-run）" if dry_run else "")
    )

    if dry_run:
        for r in initial_rows:
            log_line(
                f"[扫描] {r.status.value} | uplist={r.has_row_uplist} "
                f"| key={r.row_key or '-'} | reasons={'；'.join(r.down_reasons) or '-'} "
                f"| {r.title}"
            )
        summary.stop_reason = "dry_run"
        return summary

    while True:
        rows = await product_list.scan_visible_rows(page)
        target = claim_next_actionable(rows, attempted)

        if target is None:
            # 若还有已下架但没上架按钮的，记一下
            down_no_btn = [
                r
                for r in rows
                if r.status.value == "已下架" and not r.has_row_uplist
            ]
            if down_no_btn:
                summary.stop_reason = (
                    f"单页助手无可操作行（另有 {len(down_no_btn)} 个已下架无行级上架）"
                )
            else:
                summary.stop_reason = "当前页无可操作商品"
            break

        attempted.add(target.row_key)
        log_line(
            f"开始处理: [{target.status.value}] key={target.row_key} | {target.title}"
        )

        if selected_categories:
            result = await process_one(page, target, selected_categories)
        else:
            # 兼容旧调用者；CLI/GUI 均强制提供非空集合。
            result = await process_one(page, target)

        summary.results.append(result)
        summary.processed += 1
        append_result(result)
        log_line(f"结果: {result.outcome.value} | {result.message} | {result.title}")
        if result.extra:
            log_line(
                "结构化摘要: "
                f"当前类目={result.extra.get('current_category')} | "
                f"目标类目={result.extra.get('target_category')} | "
                f"已勾选={result.extra.get('selected_category')} | "
                f"字段数={len(result.extra.get('fields', []))} | "
                f"标红={[(f.get('label'), f.get('control_type')) for f in result.extra.get('red_fields', [])]} | "
                f"决策={result.extra.get('decision')}"
            )

        # 阻断/失败后常停在编辑页，必须回到已下架列表再扫下一行。
        try:
            await product_list.ensure_down_list(page)
        except Exception as exc:  # noqa: BLE001
            summary.stop_reason = f"无法回到已下架列表: {exc}"
            break

        if result.outcome == Outcome.NEED_HUMAN:
            summary.stop_reason = f"需要人工介入: {result.message}"
            break

    log_line(f"结束: {summary.stop_reason}")
    return summary
