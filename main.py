"""CLI 入口：附着已登录 Chrome，遍历全部分页的已下架商品。"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Callable

import config
from meituan_lister.browser.cdp import attach_browser, find_merchant_page
from meituan_lister.domain.models import CategoryPath, RunStatus, RunSummary
from meituan_lister.domain.rules import SELECTABLE_CATEGORY_PATHS
from meituan_lister.flow.audit_rejected import run_audit_rejected
from meituan_lister.flow.pagination import run_all_pages
from meituan_lister.io.progress import handled_row_keys, log_line
from meituan_lister.llm.client import LLMClient
from meituan_lister.llm.config import load_llm_config
from meituan_lister.llm.rewriter import TitleRewriter
from meituan_lister.pages import product_list
from meituan_lister.pages import selectors as S


def _categories(value: str) -> frozenset[CategoryPath]:
    """解析逗号分隔的完整三级类目，并拒绝空值和未知路径。"""
    allowed = {path.display: path for path in SELECTABLE_CATEGORY_PATHS}
    values = [item.strip() for item in value.split(",") if item.strip()]
    if not values:
        raise argparse.ArgumentTypeError("至少选择一个完整三级类目")
    unknown = [item for item in values if item not in allowed]
    if unknown:
        raise argparse.ArgumentTypeError("未知类目路径: " + "，".join(unknown))
    return frozenset(allowed[item] for item in values)


def _positive_int(value: str) -> int:
    """解析安全处理上限，拒绝零、负数和非整数。"""
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("--max 必须是正整数") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("--max 必须是正整数")
    return parsed


def _build_rewriter(report: Callable[[str], object]) -> TitleRewriter | None:
    cfg = load_llm_config()
    if not cfg.configured:
        report("大模型未配置，堆砌/蹭词商品将转人工。")
        return None
    return TitleRewriter(LLMClient(cfg), max_chars=cfg.max_title_chars)


def _merge_summaries(first: RunSummary, second: RunSummary) -> RunSummary:
    """合并审核驳回与已下架两阶段汇总。"""
    first.processed += second.processed
    first.done += second.done
    first.skipped += second.skipped
    first.blocked += second.blocked
    first.failed += second.failed
    first.need_human += second.need_human
    first.audit_total += second.audit_total
    first.audit_done += second.audit_done
    first.audit_manual += second.audit_manual
    first.uplist_success += second.uplist_success
    first.uplist_failed += second.uplist_failed
    first.llm_rewritten += second.llm_rewritten
    first.llm_failed += second.llm_failed
    first.pages_completed += second.pages_completed
    first.actionable_total += second.actionable_total
    first.results.extend(second.results)
    if second.stop_reason:
        first.stop_reason = (
            f"{first.stop_reason}；{second.stop_reason}"
            if first.stop_reason
            else second.stop_reason
        )
    # 阶段结果不能被“看起来更完成”的后一阶段覆盖：
    # 审核阶段等待人工时，即使已下架阶段正常完成，整体仍应等待人工。
    priority = {
        RunStatus.LIST_READY: 0,
        RunStatus.SCANNING_PAGE: 1,
        RunStatus.PROCESSING_ITEM: 2,
        RunStatus.COMPLETED: 3,
        RunStatus.STOPPED: 4,
        RunStatus.STOP_REQUESTED: 4,
        RunStatus.WAITING_HUMAN: 5,
        RunStatus.SLIDER_WAITING: 5,
    }
    if priority.get(second.status, 0) > priority.get(first.status, 0):
        first.status = second.status
    return first


def _report_unfinished_audit(
    report: Callable[[str], object], summary: RunSummary
) -> None:
    """逐条记录审核阶段未完成商品，不能只给汇总数量。"""
    for result in summary.results:
        if str(result.extra.get("phase", "")) != "audit_rejected":
            continue
        if result.outcome.value in {"done", "submitted"}:
            continue
        row_key = str(result.extra.get("row_key", "")).strip() or "-"
        stage = str(result.extra.get("stage", "")).strip() or "-"
        report(
            f"审核未完成: SPUID={row_key} 标题={result.title} "
            f"结果={result.outcome.value} 阶段={stage} 原因={result.message}"
        )


def _report_summary(report: Callable[[str], object], summary: RunSummary) -> None:
    report(
        f"摘要: 已处理={summary.processed} 成功={summary.done} "
        f"跳过={summary.skipped} 阻断={summary.blocked} "
        f"失败={summary.failed} 扫描页数={summary.pages_completed} "
        f"累计候选={summary.actionable_total} "
        f"审核驳回成功={summary.audit_done} 审核人工={summary.audit_manual} "
        f"待人工={summary.need_human} "
        f"上架成功={summary.uplist_success} 上架失败={summary.uplist_failed} "
        f"LLM改写={summary.llm_rewritten} LLM失败={summary.llm_failed} "
        f"| {summary.stop_reason}"
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="美团商家后台：附着已登录 Chrome，遍历全部分页处理已下架商品"
    )
    p.add_argument(
        "--cdp",
        default=config.CDP_ENDPOINT,
        help=f"Chrome CDP 地址（默认 {config.CDP_ENDPOINT}）",
    )
    p.add_argument(
        "--tab-keyword",
        default=config.TAB_TITLE_KEYWORD,
        help=f"匹配后台标签标题关键字（默认 {config.TAB_TITLE_KEYWORD}）",
    )
    p.add_argument(
        "--categories",
        required=False,
        type=_categories,
        help="逗号分隔的完整三级类目路径；至少选择一项",
    )
    p.add_argument(
        "--phase",
        choices=("audit", "downlist", "all"),
        default="all",
        help=(
            "处理阶段：audit 仅审核驳回，downlist 仅已下架，"
            "all 为审核驳回后进入已下架"
        ),
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="只扫描打印全部分页商品，不执行点击",
    )
    p.add_argument(
        "--execute",
        action="store_true",
        help="确认执行真实点击；必须同时通过选择器和页面状态门禁",
    )
    p.add_argument(
        "--max",
        type=_positive_int,
        help="正式执行本次最多处理的商品数量；--execute 时必须显式提供",
    )
    p.add_argument(
        "--retry-handled",
        action="store_true",
        help="重新尝试 progress.json 中已有结论的已下架商品（默认跳过）",
    )
    return p


async def amain(
    argv: list[str] | None = None,
    *,
    stop_event: object | None = None,
    on_event: object | None = None,
    on_log: Callable[[str], object] | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    if args.dry_run and args.execute:
        raise RuntimeError("--dry-run 与 --execute 不能同时使用")
    if not args.dry_run and not args.execute:
        raise RuntimeError(
            "正式模式需要显式添加 --execute；首次运行请先使用 --dry-run。"
        )
    if args.execute and args.max is None:
        raise RuntimeError("正式模式必须显式提供安全上限 --max（正整数）。")
    if args.execute:
        S.validate_ready()

    def report(message: str) -> None:
        log_line(message)
        if on_log is not None:
            try:
                on_log(message)
            except Exception:  # noqa: BLE001
                pass

    report(f"连接 CDP: {args.cdp}")
    pw, browser = await attach_browser(args.cdp)
    try:
        page = await find_merchant_page(browser, keyword=args.tab_keyword)
        report(f"已附着标签: title={await page.title()!r} url={page.url}")
        # 先确认登录态；具体列表由审核驳回/已下架两个阶段分别确认。
        try:
            await product_list.assert_authenticated_ready(page)
        except product_list.ManualAccessRequiredError as exc:
            report(f"需要人工处理: {exc}")
            return 2
        effective_stop_event = stop_event if stop_event is not None else asyncio.Event()
        rewriter = _build_rewriter(report)
        max_items = args.max if args.execute else None

        audit_summary = RunSummary(status=RunStatus.COMPLETED)
        handled: set[str] = set()
        remaining = max_items
        if args.phase != "downlist":
            report("阶段 A：商品审核 → 审核驳回")
            audit_summary = await run_audit_rejected(
                page,
                rewriter=rewriter,
                max_items=max_items,
                stop_event=effective_stop_event,
                on_event=on_event,
                dry_run=args.dry_run,
            )
            report(
                f"审核驳回摘要: 扫描={audit_summary.audit_total} "
                f"成功={audit_summary.audit_done} 人工={audit_summary.audit_manual} "
                f"已处理={audit_summary.processed}"
            )
            if args.phase == "audit" or args.dry_run:
                _report_unfinished_audit(report, audit_summary)
                report("审核驳回阶段已完成，未进入已下架阶段。")
                _report_summary(report, audit_summary)
                return 0 if audit_summary.status == RunStatus.COMPLETED else 2

            _report_unfinished_audit(report, audit_summary)
            if audit_summary.audit_manual:
                report(
                    f"审核驳回阶段有 {audit_summary.audit_manual} 个商品转人工，"
                    "已保留原因和浏览器现场，继续进入已下架阶段。"
                )
            if audit_summary.status in (
                RunStatus.WAITING_HUMAN,
                RunStatus.SLIDER_WAITING,
            ):
                report("审核驳回阶段需要人工处理，未进入已下架阶段。")
                _report_summary(report, audit_summary)
                return 2

            if effective_stop_event.is_set():
                report("收到停止请求，未进入已下架阶段。")
                _report_summary(report, audit_summary)
                return 0

            if audit_summary.status == RunStatus.STOPPED:
                reached_limit = (
                    max_items is not None
                    and audit_summary.processed >= int(max_items)
                    and "达到处理上限" in audit_summary.stop_reason
                )
                if not reached_limit:
                    report(
                        "审核驳回阶段未正常完成，已停止，未进入已下架阶段："
                        + (audit_summary.stop_reason or "未知原因")
                    )
                    _report_summary(report, audit_summary)
                    return 2

            handled = {
                str(result.extra.get("row_key", "")).strip()
                for result in audit_summary.results
                if str(result.extra.get("row_key", "")).strip()
            }

            if max_items is not None:
                remaining = max(0, int(max_items) - audit_summary.processed)
                if remaining == 0:
                    report("审核驳回阶段已达到安全处理上限，未进入已下架阶段。")
                    _report_summary(report, audit_summary)
                    return 0
        else:
            report("阶段 A 已跳过（--phase downlist）。")
        if args.execute and not args.retry_handled:
            history = handled_row_keys("downlist")
            if history:
                report(
                    f"跳过历史已处理/待人工的已下架商品 {len(history)} 个；"
                    "如需重试请使用 --retry-handled。"
                )
            handled |= history
        report("阶段 B：商品列表 → 已下架（上架优先）")
        try:
            await product_list.ensure_down_list(page)
        except Exception as exc:  # noqa: BLE001
            report(f"进入已下架列表失败，将继续尝试扫描: {exc}")
        run_options = {
            "selected_categories": args.categories or frozenset(),
            "dry_run": args.dry_run,
            "stop_event": effective_stop_event,
            "rewriter": rewriter,
            "skip_row_keys": handled,
        }
        if remaining is not None:
            run_options["max_items"] = remaining
        if on_event is not None:
            run_options["on_event"] = on_event
        down_summary = await run_all_pages(page, **run_options)
        summary = _merge_summaries(audit_summary, down_summary)
        _report_summary(report, summary)
        if summary.status == RunStatus.WAITING_HUMAN or summary.need_human:
            return 2
        return 0
    finally:
        # 不关闭用户的 Chrome；驱动清理失败只记录，不覆盖业务结果或主异常。
        try:
            await pw.stop()
        except Exception as cleanup_exc:  # noqa: BLE001
            report(f"停止 Playwright 驱动失败: {cleanup_exc}")


def main() -> None:
    try:
        raise SystemExit(asyncio.run(amain()))
    except KeyboardInterrupt:
        print("\n用户中断")
        raise SystemExit(130)
    except RuntimeError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
