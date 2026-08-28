"""CLI 入口：附着已登录 Chrome，遍历全部分页的已下架商品。"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Callable

import config
from meituan_lister.browser.cdp import attach_browser, find_merchant_page
from meituan_lister.domain.models import CategoryPath, RunStatus
from meituan_lister.domain.rules import SELECTABLE_CATEGORY_PATHS
from meituan_lister.flow.pagination import run_all_pages
from meituan_lister.io.progress import log_line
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
    if args.categories is None:
        raise RuntimeError("必须通过 --categories 至少选择一个完整三级类目")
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
        # 扫描和正式点击前均须确认登录态、安全验证与「已下架」列表上下文。
        try:
            await product_list.assert_authenticated_down_list_ready(page)
        except product_list.ManualAccessRequiredError as exc:
            report(f"需要人工处理: {exc}")
            return 2
        effective_stop_event = stop_event if stop_event is not None else asyncio.Event()
        run_options = {
            "selected_categories": args.categories,
            "dry_run": args.dry_run,
            "stop_event": effective_stop_event,
        }
        if not args.dry_run:
            run_options["max_items"] = args.max
        if on_event is not None:
            run_options["on_event"] = on_event
        summary = await run_all_pages(page, **run_options)
        report(
            f"摘要: 已处理={summary.processed} 成功={summary.done} "
            f"跳过={summary.skipped} 阻断={summary.blocked} "
            f"失败={summary.failed} 扫描页数={summary.pages_completed} "
            f"累计候选={summary.actionable_total} | {summary.stop_reason}"
        )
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
