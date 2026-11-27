"""列表页：扫描当前可见行、点编辑/行级上架。"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from dataclasses import dataclass
from typing import List
from urllib.parse import parse_qs, urlparse

from playwright.async_api import FrameLocator, Page

from meituan_lister.browser.frames import get_frame, reload_and_get_frame
from meituan_lister.domain.models import (
    ListRow,
    PageInfo,
    SpecType,
    UplistOutcome,
    UplistResult,
)
from meituan_lister.domain.rules import ProductStatus
from meituan_lister.pages import selectors as S


AUDIT_LIST_URL = (
    "https://yiyao.meituan.com/main/frame#/page/product/list/audit"
)


class PaginationStalledError(RuntimeError):
    """分页点击后列表状态未发生变化。"""


class ManualAccessRequiredError(RuntimeError):
    """登录态失效或出现安全验证，必须由用户在浏览器中处理。"""


class SliderRequiredError(RuntimeError):
    """滑块验证码无法自动通过，需要人工滑动或等待。"""


@dataclass(frozen=True)
class RowConfirmation:
    """保存后按稳定主键读取到的最小行状态。"""

    row_key: str
    status: ProductStatus
    has_row_uplist: bool


async def _read_row_keys(frame: FrameLocator) -> tuple[str, ...]:
    """按当前可见顺序读取列表行主键。"""
    rows = frame.locator(S.LIST_ROW)
    keys: list[str] = []
    for index in range(await rows.count()):
        key = await _read_row_key(rows.nth(index))
        if key:
            keys.append(key)
    return tuple(keys)


def _page_number_from_url(url: str) -> int | None:
    """从 SPA hash 查询参数读取页码。"""
    fragment = urlparse(url or "").fragment
    query = fragment.split("?", 1)[1] if "?" in fragment else ""
    value = parse_qs(query).get("pageNum", [""])[0]
    try:
        page_number = int(value)
    except (TypeError, ValueError):
        return None
    return page_number if page_number > 0 else None


async def _pagination_roots(page: Page):
    """Pagination is usually inside the product iframe; fall back to the main page."""
    roots = [get_frame(page)]
    if hasattr(page, "locator"):
        roots.append(page)
    return roots


async def _first_locator_count(root, selector: str) -> int:
    try:
        return int(await root.locator(selector).count())
    except Exception:  # noqa: BLE001
        return 0


async def _read_total_pages(root, page_size: int | None = None) -> int | None:
    """读取总页数。支持「共 N 页」与「共 N 条」+ 每页条数换算。"""
    texts: list[str] = []
    for selector in (
        getattr(S, "PAGINATION_WRAPPER", ""),
        S.PAGINATION_CONTAINER,
        "div.pagination-wrapper",
        "span.page-total",
    ):
        if not selector:
            continue
        try:
            loc = root.locator(selector).first
            texts.append(await loc.inner_text(timeout=2000))
        except Exception:  # noqa: BLE001
            continue
    blob = "\n".join(t for t in texts if t)
    if not blob:
        return None
    match = re.search(r"共\s*(\d+)\s*页", blob)
    if match:
        return int(match.group(1))
    items_match = re.search(r"共\s*(\d+)\s*条", blob)
    if items_match and page_size and page_size > 0:
        total_items = int(items_match.group(1))
        return max(1, (total_items + page_size - 1) // page_size)
    return None


async def _read_current_page_from_dom(root) -> int | None:
    try:
        locator = root.locator(S.PAGINATION_CURRENT_PAGE).first
        if await locator.count() == 0:
            return None
        text = (await locator.inner_text(timeout=2000)).strip()
        if not text:
            return None
        return int(text)
    except Exception:  # noqa: BLE001
        return None


async def _list_context_stable(frame: FrameLocator, row_keys: tuple[str, ...]) -> bool:
    """True when the list has rows or a visible list container."""
    if row_keys:
        return True
    if not S.LIST_CONTAINER:
        return False
    try:
        box = frame.locator(S.LIST_CONTAINER).first
        if await box.count() == 0:
            return False
        if hasattr(box, "is_visible"):
            try:
                return bool(await box.is_visible())
            except Exception:  # noqa: BLE001
                return True
        return True
    except Exception:  # noqa: BLE001
        return False


def _infer_no_next_page(
    *,
    current: int,
    total: int | None,
    row_keys: tuple[str, ...],
    list_stable: bool,
    pagination_present: bool,
) -> bool:
    """Decide whether a missing next control still means last page."""
    if total is not None and current >= total:
        return True
    if total == 1:
        return True
    if not list_stable:
        return False
    if not pagination_present:
        # Meituan often hides the whole pager on a single page.
        return True
    if current <= 1 and (total is None or total <= 1):
        # List stable, pager chrome may only expose page-size without next.
        return True
    return False


async def read_page_info(page: Page, *, include_row_keys: bool = True) -> PageInfo:
    """Read pagination state. Prefer URL hash page number over DOM.

    Poll briefly when the next control is missing so late renders settle.
    If the list is stable and clearly single/last page, return has_next=False
    instead of looping forever in page recovery.

    include_row_keys=False 时跳过整表主键扫描，供翻页等待等热路径加速。
    """
    frame = get_frame(page)
    if include_row_keys:
        row_keys = await _read_row_keys(frame)
    else:
        row_keys = ()
    current = _page_number_from_url(getattr(page, "url", "") or "")
    roots = await _pagination_roots(page)
    page_size = _page_size_from_url(getattr(page, "url", "") or "")
    if page_size is None:
        try:
            page_size = await read_page_size(page)
        except Exception:  # noqa: BLE001
            page_size = None

    total: int | None = None
    for root in roots:
        total = await _read_total_pages(root, page_size=page_size)
        if total is not None:
            break

    # 分页器激活页才是表格当前数据页。URL hash 可能先于表格切换，
    # 甚至因 hash 未变化而与内容脱节；此时若盲信 URL，会把整页误判为
    # 行数不足并触发无限恢复。
    for root in roots:
        dom_current = await _read_current_page_from_dom(root)
        if dom_current is not None:
            current = dom_current
            break
    if current is None:
        current = 1

    # Poll by iteration count so mocked wait_for_timeout cannot busy-spin on wall clock.
    # Keep this short: missing next control should fail/infer quickly after page-size switch.
    max_polls = 8
    last_error: Exception | None = None
    for poll in range(max_polls + 1):
        next_button = None
        for root in roots:
            candidate = root.locator(S.PAGINATION_NEXT_BUTTON).first
            try:
                if await candidate.count() > 0:
                    next_button = candidate
                    break
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                continue

        pagination_present = False
        for root in roots:
            if await _first_locator_count(root, S.PAGINATION_CONTAINER) > 0:
                pagination_present = True
                break
            if await _first_locator_count(root, S.PAGINATION_CURRENT_PAGE) > 0:
                pagination_present = True
                break
            if (
                await _first_locator_count(
                    root, getattr(S, "PAGINATION_WRAPPER", "div.pagination-wrapper")
                )
                > 0
            ):
                pagination_present = True
                break

        if next_button is not None:
            try:
                is_visible = await next_button.is_visible()
                is_enabled = await next_button.is_enabled()
                class_names = ((await next_button.get_attribute("class")) or "").split()
                aria_disabled = await next_button.get_attribute("aria-disabled")
                disabled = await next_button.get_attribute("disabled")
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if poll >= max_polls:
                    raise PaginationStalledError(
                        f"分页状态不明确：无法确认下一页状态: {exc}"
                    ) from exc
                await page.wait_for_timeout(100)
                continue

            if not is_visible:
                if poll >= max_polls:
                    list_stable = await _list_context_stable(frame, row_keys)
                    if _infer_no_next_page(
                        current=current,
                        total=total,
                        row_keys=row_keys,
                        list_stable=list_stable,
                        pagination_present=pagination_present,
                    ):
                        return PageInfo(
                            current=current,
                            total=total
                            if total is not None
                            else (1 if list_stable else None),
                            has_next=False,
                            first_row_key=row_keys[0] if row_keys else "",
                            row_keys=row_keys,
                        )
                    raise PaginationStalledError("分页状态不明确：下一页控件不可见")
                await page.wait_for_timeout(100)
                continue

            has_next = (
                is_enabled
                and "roo-pagination-disabled" not in class_names
                and "disabled" not in class_names
                and aria_disabled != "true"
                and disabled is None
            )
            return PageInfo(
                current=current,
                total=total,
                has_next=has_next,
                first_row_key=row_keys[0] if row_keys else "",
                row_keys=row_keys,
            )

        if poll < max_polls:
            await page.wait_for_timeout(120)
            # 不要每轮重扫全部行主键；仅在接近结束时再读一次用于末页推断。
            if poll >= max_polls - 1 or not row_keys:
                row_keys = await _read_row_keys(frame)
            for root in roots:
                maybe_total = await _read_total_pages(root, page_size=page_size)
                if maybe_total is not None:
                    total = maybe_total
                    break
            continue

        list_stable = await _list_context_stable(frame, row_keys)
        if _infer_no_next_page(
            current=current,
            total=total,
            row_keys=row_keys,
            list_stable=list_stable,
            pagination_present=pagination_present,
        ):
            return PageInfo(
                current=current,
                total=total if total is not None else (1 if list_stable else None),
                has_next=False,
                first_row_key=row_keys[0] if row_keys else "",
                row_keys=row_keys,
            )

        detail = f"：{last_error}" if last_error else ""
        raise PaginationStalledError(f"分页状态不明确：未找到下一页控件{detail}")


async def wait_for_page_change(
    page: Page,
    before: PageInfo,
    timeout_ms: int = 12000,
) -> PageInfo:
    """等待页码或首页商品主键变化。

    热路径：优先看 URL pageNum / 首行 data-row-key，避免每次全表扫 100 行。
    """
    deadline = time.monotonic() + timeout_ms / 1000
    before_first = (before.first_row_key or "").strip()
    while True:
        url = getattr(page, "url", "") or ""
        if not isinstance(url, str):
            url = ""
        current = _page_number_from_url(url)
        first_key = ""
        try:
            frame = get_frame(page)
            first_row = frame.locator(S.LIST_ROW).first
            if await first_row.count() > 0:
                first_key = await _read_row_key(first_row)
        except Exception:  # noqa: BLE001
            first_key = ""

        url_changed = current is not None and current != before.current
        key_changed = (
            bool(first_key) and bool(before_first) and first_key != before_first
        )
        if url_changed or key_changed:
            # 变化确认后再做一次完整读（含 has_next/total）
            return await read_page_info(page, include_row_keys=True)

        if time.monotonic() >= deadline:
            # 超时前回读一次完整状态，便于上层决策
            after = await read_page_info(page, include_row_keys=True)
            if (
                after.current != before.current
                or after.first_row_key != before.first_row_key
                or after.row_keys != before.row_keys
            ):
                return after
            raise PaginationStalledError("翻页后页码和商品主键均未变化")
        await page.wait_for_timeout(120)


async def click_next_page(
    page: Page,
    before: PageInfo,
    *,
    allow_url_fallback: bool = True,
) -> PageInfo:
    """安全点击分页容器内可用的下一页，并确认列表确实变化。

    当箭头不可用/点击无效，但分页信息表明还有后续页时，回退 URL pageNum+1。
    """
    frame = get_frame(page)
    next_button = frame.locator(S.PAGINATION_NEXT_BUTTON).first
    unavailable = True
    try:
        class_names = ((await next_button.get_attribute("class")) or "").split()
        unavailable = (
            await next_button.count() == 0
            or not await next_button.is_visible()
            or not await next_button.is_enabled()
            or "roo-pagination-disabled" in class_names
            or "disabled" in class_names
            or (await next_button.get_attribute("aria-disabled")) == "true"
            or (await next_button.get_attribute("disabled")) is not None
        )
    except Exception:  # noqa: BLE001
        unavailable = True

    more_pages_expected = bool(before.has_next) or (
        before.total is not None and int(before.current or 1) < int(before.total)
    )

    if not unavailable:
        try:
            inner = next_button.locator("a[aria-label='Next'], a").first
            if await inner.count() > 0:
                await inner.click(timeout=5000)
            else:
                await next_button.click(timeout=5000)
            try:
                return await wait_for_page_change(page, before, timeout_ms=10000)
            except PaginationStalledError:
                if more_pages_expected and allow_url_fallback:
                    return await goto_list_page_num(
                        page, max(1, int(before.current or 1) + 1)
                    )
                raise
        except PaginationStalledError:
            raise
        except Exception:
            if more_pages_expected and allow_url_fallback:
                return await goto_list_page_num(
                    page, max(1, int(before.current or 1) + 1)
                )
            raise RuntimeError("下一页不可用") from None

    if more_pages_expected and allow_url_fallback:
        return await goto_list_page_num(page, max(1, int(before.current or 1) + 1))
    raise RuntimeError("下一页不可用")


async def _read_first_row_key(page: Page) -> str:
    """只读首行稳定主键，用于翻页内容变化探测。"""
    try:
        frame = get_frame(page)
        first_row = frame.locator(S.LIST_ROW).first
        if await first_row.count() > 0:
            return await _read_row_key(first_row)
    except Exception:  # noqa: BLE001
        return ""
    return ""


async def _wait_list_page_content(
    page: Page,
    *,
    target_page: int,
    before_page: int | None,
    before_first_key: str,
    timeout_ms: int = 12000,
) -> PageInfo:
    """等待 URL 页码与列表内容至少有一项相对跳转前发生变化。

    美团 SPA 常先改 hash pageNum，表格数据晚几百毫秒才替换。若只认 URL，
    会把旧页商品当成新页扫描，跨页去重会把整页误判为重复。

    轮询按次数封顶，避免测试里 mock 的 wait_for_timeout 导致空转吃满墙钟。
    """
    before_key = (before_first_key or "").strip()
    # 约 100ms/次；12s ≈ 120 次。mock 场景下次数仍有限。
    max_polls = max(8, min(150, int(timeout_ms / 100) + 1))
    last_info = PageInfo(current=before_page or 0, total=None, has_next=False)
    first_key = before_key

    for poll in range(max_polls + 1):
        url = getattr(page, "url", "") or ""
        if not isinstance(url, str):
            url = ""
        url_page = _page_number_from_url(url)
        first_key = await _read_first_row_key(page)
        url_ok = url_page == target_page
        content_changed = bool(first_key) and bool(before_key) and first_key != before_key
        content_cleared = bool(before_key) and not first_key
        content_appeared = not before_key and bool(first_key)
        content_ok = content_changed or content_cleared or content_appeared

        if url_ok and content_ok:
            info = await read_page_info(page, include_row_keys=False)
            return PageInfo(
                current=info.current,
                total=info.total,
                has_next=info.has_next,
                first_row_key=first_key,
                row_keys=(first_key,) if first_key else (),
            )
        if before_page == target_page and content_ok:
            info = await read_page_info(page, include_row_keys=False)
            return PageInfo(
                current=info.current,
                total=info.total,
                has_next=info.has_next,
                first_row_key=first_key,
                row_keys=(first_key,) if first_key else (),
            )

        if poll >= max_polls:
            break
        await page.wait_for_timeout(120)

    info = await read_page_info(page, include_row_keys=False)
    first_key = first_key or await _read_first_row_key(page)
    last_info = PageInfo(
        current=info.current,
        total=info.total,
        has_next=info.has_next,
        first_row_key=first_key,
        row_keys=(first_key,) if first_key else (),
    )
    if last_info.current == target_page and before_key and first_key == before_key:
        raise PaginationStalledError(
            f"URL 已到第 {target_page} 页，但列表首行主键仍为 {before_key!r}，"
            "表格内容未刷新"
        )
    if last_info.current != target_page:
        raise PaginationStalledError(
            f"跳转到第 {target_page} 页超时，当前页码={last_info.current}"
        )
    return last_info


async def goto_list_page_num(page: Page, page_num: int) -> PageInfo:
    """跳转到已下架列表指定页码（优先改 hash pageNum），并返回最新分页信息。

    必须等待列表内容相对跳转前发生变化；禁止在跳页失败时调用
    ensure_down_list（会点「已下架」Tab 把页码重置回第 1 页）。
    """
    if page_num <= 0:
        raise ValueError(f"无效页码: {page_num}")
    raw_url = getattr(page, "url", "") or ""
    if not isinstance(raw_url, str):
        raw_url = ""
    current = _page_number_from_url(raw_url)
    before_first_key = await _read_first_row_key(page)
    try:
        before = await read_page_info(page, include_row_keys=False)
    except Exception:  # noqa: BLE001
        before = PageInfo(current=current or 0, total=None, has_next=False)
    if before.current == page_num:
        # 已在目标页：仍读一次完整分页；不强制 ensure_down_list 以免重置。
        try:
            await assert_down_list_ready(page)
        except Exception:  # noqa: BLE001
            pass
        info = await read_page_info(page, include_row_keys=False)
        first_key = before_first_key or await _read_first_row_key(page)
        return PageInfo(
            current=info.current,
            total=info.total,
            has_next=info.has_next,
            first_row_key=first_key,
            row_keys=(first_key,) if first_key else (),
        )

    if current == page_num:
        # URL 已指向目标页但表格仍停在另一页：hash 改写不会产生变化，
        # 继续等待只会超时并落入恢复循环。直接点分页数字切回真实内容。
        try:
            via_ui = await goto_table_page_num(page, page_num)
        except Exception:  # noqa: BLE001
            via_ui = None
        if via_ui is not None and via_ui.current == page_num:
            # 分页器激活页可能先于表格数据切换；等首行主键变化后再返回，
            # 避免把上一页的首行误当成目标页内容。
            first_key = await _read_first_row_key(page)
            for _ in range(20):
                if (
                    first_key
                    and before_first_key
                    and first_key != before_first_key
                ):
                    break
                await page.wait_for_timeout(250)
                first_key = await _read_first_row_key(page)
            return PageInfo(
                current=via_ui.current,
                total=via_ui.total,
                has_next=via_ui.has_next,
                first_row_key=first_key,
                row_keys=(first_key,) if first_key else (),
            )

    applied = False
    try:
        applied = bool(
            await page.evaluate(
                """(pageNum) => {
            const href = String(window.location.href || '');
            const hashIndex = href.indexOf('#');
            if (hashIndex < 0) {
                return false;
            }
            const hash = href.slice(hashIndex + 1);
            let path = hash;
            let query = '';
            const qIndex = hash.indexOf('?');
            if (qIndex >= 0) {
                path = hash.slice(0, qIndex);
                query = hash.slice(qIndex + 1);
            }
            if (!path.includes('product/list/single')) {
                path = '/page/product/list/single';
            }
            const params = new URLSearchParams(query);
            params.set('pageNum', String(pageNum));
            if (!params.get('status')) {
                params.set('status', '2');
            }
            if (!params.get('pageSize')) {
                params.set('pageSize', '100');
            }
            window.location.hash = path + '?' + params.toString();
            return true;
        }""",
                page_num,
            )
        )
    except Exception:  # noqa: BLE001
        applied = False
    if not applied:
        current_url = getattr(page, "url", "") or ""
        parsed = urlparse(current_url)
        fragment = parsed.fragment or "/page/product/list/single"
        path = fragment.split("?", 1)[0] or "/page/product/list/single"
        query = fragment.split("?", 1)[1] if "?" in fragment else ""
        params = parse_qs(query, keep_blank_values=True)
        flat = {k: (v[-1] if v else "") for k, v in params.items()}
        flat["pageNum"] = str(page_num)
        flat.setdefault("status", "2")
        flat.setdefault(
            "pageSize", str(int(getattr(__import__("config"), "LIST_PAGE_SIZE", 100)))
        )
        from urllib.parse import urlencode

        new_hash = path + "?" + urlencode(flat)
        target = f"{parsed.scheme}://{parsed.netloc}{parsed.path}#{new_hash}"
        await page.goto(target, wait_until="domcontentloaded")

    # 等待 URL + 列表内容真正切换；不要在此 ensure_down_list 重置页码。
    try:
        return await _wait_list_page_content(
            page,
            target_page=page_num,
            before_page=current,
            before_first_key=before_first_key,
            timeout_ms=12000,
        )
    except PaginationStalledError:
        # hash 改写未驱动表格时，回退完整 goto 再等一次
        current_url = getattr(page, "url", "") or ""
        parsed = urlparse(current_url if isinstance(current_url, str) else "")
        fragment = parsed.fragment or "/page/product/list/single"
        path = fragment.split("?", 1)[0] or "/page/product/list/single"
        query = fragment.split("?", 1)[1] if "?" in fragment else ""
        params = parse_qs(query, keep_blank_values=True)
        flat = {k: (v[-1] if v else "") for k, v in params.items()}
        flat["pageNum"] = str(page_num)
        flat.setdefault("status", "2")
        flat.setdefault(
            "pageSize", str(int(getattr(__import__("config"), "LIST_PAGE_SIZE", 100)))
        )
        from urllib.parse import urlencode

        new_hash = path + "?" + urlencode(flat)
        target = (
            f"{parsed.scheme or 'https'}://{parsed.netloc or 'yiyao.meituan.com'}"
            f"{parsed.path or '/main/frame'}#{new_hash}"
        )
        await page.goto(target, wait_until="domcontentloaded")
        return await _wait_list_page_content(
            page,
            target_page=page_num,
            before_page=current,
            before_first_key=before_first_key,
            timeout_ms=10000,
        )


async def goto_table_page_num(page: Page, page_num: int) -> PageInfo:
    """通用表格跳页：不依赖已下架 URL，可用于审核驳回列表。"""
    if page_num <= 0:
        raise ValueError(f"无效页码: {page_num}")
    before = await read_page_info(page, include_row_keys=False)
    if before.current == page_num:
        return before

    frame = get_frame(page)
    selectors = (
        f"div.pagination-wrapper li:text-is('{page_num}') a",
        f"div.pagination-wrapper a:text-is('{page_num}')",
        f"div.pagination-wrapper li:text-is('{page_num}')",
        f"ul.roo-pagination li:text-is('{page_num}')",
        f"ul.roo-pagination a:text-is('{page_num}')",
        f"ul.roo-pagination li button:text-is('{page_num}')",
        f"ul.roo-pagination li span:text-is('{page_num}')",
    )
    for selector in selectors:
        try:
            item = frame.locator(selector).first
            if await item.count() == 0 or not await item.is_visible():
                continue
            await item.click(timeout=3000)
            await page.wait_for_timeout(800)
            after = await read_page_info(page, include_row_keys=False)
            if after.current == page_num:
                return after
        except Exception:  # noqa: BLE001
            continue

    if page_num == before.current + 1:
        return await click_next_page(page, before)
    raise PaginationStalledError(
        f"无法从第 {before.current} 页跳到第 {page_num} 页"
    )


async def row_key_present(page: Page, row_key: str) -> bool:
    """当前可见列表是否包含指定主键。

    优先用属性选择器；审核驳回表格没有 ``data-row-key`` 时，回退到行内
    SPUID 文本匹配，避免把仍然存在的行误判为“已消失”。
    """
    key = (row_key or "").strip()
    if not key:
        return False
    frame = get_frame(page)
    for attr in S.ROW_KEY_ATTRIBUTES:
        try:
            loc = frame.locator(f"{S.LIST_ROW}[{attr}='{_escape_css_string(key)}']")
            if await loc.count() > 0:
                return True
        except Exception:  # noqa: BLE001
            continue
    try:
        rows = frame.locator(S.LIST_ROW)
        count = await rows.count()
        for index in range(min(count, 100)):
            try:
                if key in (await rows.nth(index).inner_text()):
                    return True
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass
    return False


async def ensure_row_visible(
    page: Page,
    row_key: str = "",
    title: str = "",
) -> None:
    """确保目标商品行在当前列表可见：先查当前页，再从第 1 页顺序翻找。

    用于清单处理阶段，避免每次整页 scan_visible_rows。
    """
    key = (row_key or "").strip()
    if not key and not title:
        raise RuntimeError("ensure_row_visible 需要 row_key 或 title")

    try:
        await ensure_down_list(page)
    except Exception:  # noqa: BLE001
        pass
    try:
        await ensure_page_size(
            page, int(getattr(__import__("config"), "LIST_PAGE_SIZE", 100))
        )
    except Exception:  # noqa: BLE001
        pass
    await ensure_list_fully_rendered(page)

    if key and await row_key_present(page, key):
        return

    info = await goto_list_page_num(page, 1)
    visited = 0
    max_pages = info.total if info.total and info.total > 0 else 50
    while visited < max_pages:
        visited += 1
        if key and await row_key_present(page, key):
            return
        if not key and title:
            try:
                await _row_by_title(get_frame(page), title)
                return
            except Exception:  # noqa: BLE001
                pass
        info = await read_page_info(page)
        if not info.has_next:
            break
        info = await click_next_page(page, info)

    detail = f"key={key or '-'} title={title or '-'}"
    raise RuntimeError(f"未在已下架列表中找到目标商品（{detail}）")


def _query_from_page_url(url: str) -> dict[str, list[str]]:
    """从主框架 SPA hash 查询串解析参数。"""
    fragment = urlparse(url or "").fragment
    query = fragment.split("?", 1)[1] if "?" in fragment else ""
    return parse_qs(query)


def _page_size_from_url(url: str) -> int | None:
    """从 URL hash 读取 pageSize。"""
    value = _query_from_page_url(url).get("pageSize", [""])[0]
    try:
        size = int(value)
    except (TypeError, ValueError):
        return None
    return size if size > 0 else None


async def read_page_size(page: Page) -> int | None:
    """读取当前每页条数：优先 URL，其次分页条数输入框。"""
    from_url = _page_size_from_url(getattr(page, "url", "") or "")
    if from_url is not None:
        return from_url

    frame = get_frame(page)
    try:
        inp = frame.locator(S.PAGINATION_PAGE_SIZE_INPUT).first
        if await inp.count() == 0:
            return None
        raw = ""
        try:
            raw = (await inp.input_value()) or ""
        except Exception:  # noqa: BLE001
            raw = ""
        if not raw:
            try:
                raw = (await inp.get_attribute("value")) or ""
            except Exception:  # noqa: BLE001
                raw = ""
        if not raw:
            try:
                raw = (await inp.inner_text()) or ""
            except Exception:  # noqa: BLE001
                raw = ""
        match = re.search(r"(\d+)", raw)
        if match:
            return int(match.group(1))
    except Exception:  # noqa: BLE001
        return None
    return None


async def read_total_items(page: Page) -> int | None:
    """读取分页区域的「共 N 条」总数。"""
    try:
        frame = get_frame(page)
    except Exception:  # noqa: BLE001
        return None
    for selector in (
        getattr(S, "PAGINATION_WRAPPER", ""),
        S.PAGINATION_CONTAINER,
        "body",
    ):
        if not selector:
            continue
        try:
            locator = frame.locator(selector).first
            if await locator.count() == 0:
                continue
            text = await locator.inner_text(timeout=3000)
        except Exception:  # noqa: BLE001
            continue
        match = re.search(r"共\s*(\d+)\s*条", text or "")
        if match:
            return int(match.group(1))
    return None


async def ensure_list_fully_rendered(page: Page, *, timeout_ms: int = 6000) -> int:
    """校验当前页行数达到「总数/每页条数」应有值，不足则刷新一次。"""
    total_items = await read_total_items(page)
    if total_items is None:
        return 0
    try:
        info = await read_page_info(page, include_row_keys=False)
    except Exception:  # noqa: BLE001
        info = PageInfo(1, None, False)
    current = max(1, int(info.current or 1))

    async def expected_rows() -> int:
        size = await read_page_size(page) or int(
            getattr(__import__("config"), "LIST_PAGE_SIZE", 100)
        )
        return min(size, max(0, total_items - (current - 1) * size))

    expected = await expected_rows()
    if expected <= 0:
        return 0

    async def wait_rows() -> int:
        deadline = time.monotonic() + timeout_ms / 1000
        count = 0
        frame = get_frame(page)
        while time.monotonic() < deadline:
            count = await frame.locator(S.LIST_ROW).count()
            if isinstance(count, int) and count >= expected:
                return count
            await page.wait_for_timeout(400)
        return count

    count = await wait_rows()
    if isinstance(count, int) and count >= expected:
        return count

    url = getattr(page, "url", "") or ""
    if "product/list/audit" in url:
        await page.reload(wait_until="domcontentloaded")
        await page.wait_for_timeout(1200)
    else:
        # 已下架列表必须带 status=2/pageSize，不能裸 reload 落回“全部商品”。
        size = await read_page_size(page) or int(
            getattr(__import__("config"), "LIST_PAGE_SIZE", 100)
        )
        await _set_page_size_via_url(page, size)
        await page.wait_for_timeout(500)
    expected = await expected_rows()
    count = await wait_rows()
    if isinstance(count, int) and count >= expected:
        return count
    raise RuntimeError(f"列表渲染不完整: 当前 {count} 行，应为 {expected} 行")


async def _wait_for_page_size(
    page: Page,
    size: int,
    *,
    timeout_ms: int = 15000,
) -> int | None:
    """等待列表按目标每页条数重新加载。"""
    deadline = time.monotonic() + timeout_ms / 1000
    last: int | None = None
    while time.monotonic() < deadline:
        last = await read_page_size(page)
        if last == size:
            return last
        await page.wait_for_timeout(120)
    return last


async def _set_page_size_via_ui(page: Page, size: int) -> None:
    """通过分页容器内的“每页条数”下拉切换。"""
    frame = get_frame(page)
    inp = frame.locator(S.PAGINATION_PAGE_SIZE_INPUT).first
    if await inp.count() == 0:
        raise RuntimeError("未找到每页条数控件")
    await inp.scroll_into_view_if_needed()
    await inp.click()
    await page.wait_for_timeout(250)

    option_selector = S.PAGINATION_PAGE_SIZE_OPTION_TEMPLATE.format(size=size)
    last_error: Exception | None = None
    for root in (page, frame):
        try:
            option = root.locator(option_selector).first
            if await option.count() == 0:
                continue
            if hasattr(option, "is_visible"):
                try:
                    if not await option.is_visible():
                        continue
                except Exception:  # noqa: BLE001
                    pass
            await option.click()
            return
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            continue
    # 宽松回退：任意可见文本恰好为目标数字的选项
    for root in (page, frame):
        try:
            option = root.locator(
                f"div.roo-popup:visible :text-is('{size}'), "
                f"ul.roo-select-dropdown :text-is('{size}')"
            ).first
            if await option.count() > 0:
                await option.click()
                return
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            continue
    detail = f": {last_error}" if last_error else ""
    raise RuntimeError(f"未找到每页 {size} 条选项{detail}")


async def _set_page_size_via_url(page: Page, size: int) -> None:
    """通过改写 SPA hash 的 pageSize 参数切换（UI 失败时的可靠回退）。"""
    applied = await page.evaluate(
        """(size) => {
            const href = String(window.location.href || '');
            const hashIndex = href.indexOf('#');
            if (hashIndex < 0) {
                return false;
            }
            const hash = href.slice(hashIndex + 1);
            let path = hash;
            let query = '';
            const qIndex = hash.indexOf('?');
            if (qIndex >= 0) {
                path = hash.slice(0, qIndex);
                query = hash.slice(qIndex + 1);
            }
            if (!path.includes('product/list/single')) {
                path = '/page/product/list/single';
            }
            const params = new URLSearchParams(query);
            params.set('pageSize', String(size));
            if (!params.get('status')) {
                params.set('status', '2');
            }
            if (!params.get('pageNum')) {
                params.set('pageNum', '1');
            }
            window.location.hash = path + '?' + params.toString();
            return true;
        }""",
        size,
    )
    if not applied:
        # 完整 goto 回退：保留已有 query 参数尽量完整
        current = getattr(page, "url", "") or ""
        parsed = urlparse(current)
        fragment = parsed.fragment or "/page/product/list/single"
        path = fragment.split("?", 1)[0] or "/page/product/list/single"
        query = fragment.split("?", 1)[1] if "?" in fragment else ""
        params = parse_qs(query, keep_blank_values=True)
        flat = {k: (v[-1] if v else "") for k, v in params.items()}
        flat["pageSize"] = str(size)
        flat.setdefault("status", "2")
        flat.setdefault("pageNum", "1")
        from urllib.parse import urlencode

        new_hash = path + "?" + urlencode(flat)
        target = f"{parsed.scheme}://{parsed.netloc}{parsed.path}#{new_hash}"
        await page.goto(target, wait_until="domcontentloaded")
    await page.wait_for_timeout(900)


async def ensure_page_size(page: Page, size: int = 100) -> int:
    """确保已下架列表每页条数为指定值（默认 100）。

    先尝试分页 UI，再回退到改写 URL hash 中的 pageSize。
    成功后以 URL/控件回读结果为准。
    """
    if size <= 0:
        raise ValueError(f"无效的每页条数: {size}")

    current = await read_page_size(page)
    if current == size:
        return size

    ui_error: Exception | None = None
    try:
        await _set_page_size_via_ui(page, size)
        after = await _wait_for_page_size(page, size, timeout_ms=12000)
        if after == size:
            await assert_down_list_ready(page)
            return size
    except Exception as exc:  # noqa: BLE001
        ui_error = exc

    try:
        await _set_page_size_via_url(page, size)
        after = await _wait_for_page_size(page, size, timeout_ms=15000)
        if after == size:
            # URL 切换后必须仍在已下架列表
            try:
                await assert_down_list_ready(page)
            except Exception:  # noqa: BLE001
                await ensure_down_list(page)
                after = await _wait_for_page_size(page, size, timeout_ms=8000)
                if after != size:
                    # 回到列表后可能重置 pageSize，再强制一次 URL
                    await _set_page_size_via_url(page, size)
                    after = await _wait_for_page_size(page, size, timeout_ms=8000)
            if after == size:
                return size
    except Exception as exc:  # noqa: BLE001
        detail = f"；UI失败: {ui_error}" if ui_error else ""
        raise RuntimeError(f"无法将每页条数设为 {size}: {exc}{detail}") from exc

    detail = f"；UI失败: {ui_error}" if ui_error else ""
    raise RuntimeError(
        f"无法将每页条数设为 {size}，当前={await read_page_size(page)}{detail}"
    )


def _parse_status(text: str) -> ProductStatus:
    text = (text or "").strip()
    if "审核驳回" in text:
        return ProductStatus.REJECTED
    if "审核中" in text:
        return ProductStatus.IN_REVIEW
    if "审核通过" in text:
        return ProductStatus.APPROVED
    if "售卖中" in text or "出售中" in text or "已上架" in text:
        return ProductStatus.SELLING
    if "已售罄" in text:
        return ProductStatus.SOLD_OUT
    if "已下架" in text:
        return ProductStatus.DOWN
    return ProductStatus.UNKNOWN


async def _read_row_key(row) -> str:
    """从配置的稳定属性读取行主键，读不到则返回空串。"""
    for attr in S.ROW_KEY_ATTRIBUTES:
        try:
            value = await row.get_attribute(attr, timeout=1000)
        except Exception:  # noqa: BLE001
            value = None
        if value and str(value).strip():
            return str(value).strip()
    try:
        text = await row.inner_text(timeout=1000)
    except Exception:  # noqa: BLE001
        text = ""
    match = re.search(r"SPUID\s*[:：]?\s*([A-Za-z0-9_-]+)", text or "", re.IGNORECASE)
    if match:
        return match.group(1)
    return ""


def _is_down_list_url(url: str) -> bool:
    """仅在列表 URL 明确携带 ``status=2`` 时确认已下架。"""
    parsed = urlparse(url or "")
    if "product/list/single" not in parsed.fragment:
        return False
    query = parsed.fragment.split("?", 1)[1] if "?" in parsed.fragment else parsed.query
    return "2" in parse_qs(query).get("status", [])


async def _scope_has_visible(scope, selector: str) -> bool:
    """在 page 或 frame 中判断选择器是否存在可见节点。"""
    try:
        locator = scope.locator(selector)
        count = await locator.count()
        for index in range(min(count, 8)):
            try:
                if await locator.nth(index).is_visible(timeout=700):
                    return True
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        return False
    return False


async def _scope_has_visible_challenge(scope, selector: str) -> bool:
    """只把有实际尺寸的可见验证容器当作挑战，排除 1x1 公告锚点等残留节点。"""
    try:
        locator = scope.locator(selector)
        count = await locator.count()
        for index in range(min(count, 8)):
            item = locator.nth(index)
            if not await item.is_visible(timeout=700):
                continue
            try:
                box = await item.bounding_box()
            except AttributeError:
                box = None
            if box is None:
                # 测试替身或不支持几何信息的实现仍按可见节点处理。
                return True
            try:
                if float(box.get("width", 0)) >= 20 and float(box.get("height", 0)) >= 20:
                    return True
            except (AttributeError, TypeError, ValueError):
                continue
    except Exception:  # noqa: BLE001
        return False
    return False


def _access_scopes(page):
    """返回主页面和当前 frames，兼容测试替身与 Playwright 页面。"""
    scopes = [page]
    try:
        frames = getattr(page, "frames", ())
        if isinstance(frames, (list, tuple)):
            scopes.extend(frame for frame in frames if frame is not page)
    except Exception:  # noqa: BLE001
        pass
    return scopes


async def detect_access_state(page: Page) -> str:
    """识别登录、验证、认证和业务页面状态。

    ``unknown`` 是有意保留的保守状态：未知页面不得被当成已登录，
    只有明确的登录表单、验证控件或业务路由才能推进批量流程。
    """
    scopes = _access_scopes(page)

    # 结构化验证优先于文案：登录页可能同时存在“账号登录”标签和 Yoda 滑块。
    for scope in scopes:
        if await _scope_has_visible_challenge(scope, S.SLIDER_CONTAINER):
            return "verification_required"

    # 账号/密码输入框是登录页的稳定结构，不依赖中文提示文案。
    for scope in scopes:
        if await _scope_has_visible(scope, S.LOGIN_ACCOUNT_INPUT) and await _scope_has_visible(
            scope, S.LOGIN_PASSWORD_INPUT
        ):
            return "login_required"

    page_url = getattr(page, "url", "") or ""
    if not isinstance(page_url, str):
        page_url = ""
    parsed = urlparse(page_url)
    route = f"{parsed.path}{parsed.fragment}".lower()
    # 业务路由优先于泛化文案：商家壳层可能保留“安全验证”等隐藏/提示文本，
    # 只有上面的可见滑块容器才会阻断当前已打开的业务页面。
    if _is_down_list_url(page_url):
        return "business_ready"
    if "login" in route:
        return "login_required"
    if "yiyao.meituan.com" in (parsed.netloc or "").lower():
        return "authenticated"

    probes = (
        ("verification_required", ("滑动验证", "安全验证", "人机验证", "图形验证码", "短信验证码", "输入验证码", "扫码验证")),
        ("login_required", ("账号登录", "扫码登录", "输入账号", "请登录", "登录后")),
    )
    for state, texts in probes:
        for scope in scopes:
            for text in texts:
                try:
                    locator = scope.get_by_text(text, exact=False).first
                    if await locator.count() > 0 and await locator.is_visible(timeout=700):
                        return state
                except Exception:  # noqa: BLE001
                    continue
    return "unknown"


async def wait_for_access_state(page: Page, timeout_seconds: float = 15.0) -> str:
    """等待导航后的访问状态稳定，避免首屏重定向窗口返回 unknown。"""
    deadline = time.monotonic() + timeout_seconds
    state = "unknown"
    while time.monotonic() < deadline:
        state = await detect_access_state(page)
        if state != "unknown":
            return state
        try:
            await page.wait_for_timeout(400)
        except Exception:  # noqa: BLE001
            await asyncio.sleep(0.4)
    return state


async def assert_authenticated_down_list_ready(page: Page) -> None:
    """认证状态明确且已确认停留在商品「已下架」列表才允许继续。"""
    access_state = await detect_access_state(page)
    if access_state == "login_required":
        raise ManualAccessRequiredError(
            "未登录或登录已过期，请在 Chrome 中完成登录后重试。"
        )
    if access_state == "verification_required":
        raise ManualAccessRequiredError(
            "检测到验证码或安全验证，请在 Chrome 中人工完成验证后重试。"
        )
    if access_state == "unknown":
        raise ManualAccessRequiredError("无法确认当前登录态，请重新打开美团商家页面。")
    await assert_down_list_ready(page)


async def assert_authenticated_ready(page: Page) -> None:
    """只确认登录态和业务域，不要求当前在已下架列表。"""
    access_state = await detect_access_state(page)
    if access_state == "login_required":
        raise ManualAccessRequiredError(
            "未登录或登录已过期，请在 Chrome 中完成登录后重试。"
        )
    if access_state == "verification_required":
        raise ManualAccessRequiredError(
            "检测到验证码或安全验证，请在 Chrome 中人工完成验证后重试。"
        )
    if access_state == "unknown":
        raise ManualAccessRequiredError("无法确认当前登录态，请重新打开美团商家页面。")


async def assert_down_list_ready(page: Page) -> None:
    """确认商品列表页、已下架条件与列表容器均成立，否则拒绝继续。"""
    page_url = getattr(page, "url", "") or ""
    if not page_url:
        raise RuntimeError("当前标签缺少商品列表路由，无法确认已下架列表。")
    url_confirms_down_list = _is_down_list_url(page_url)
    parsed = urlparse(page_url)
    if "product/list/single" not in parsed.fragment:
        raise RuntimeError(f"当前标签不是商品已下架列表: {page_url}")
    query = parsed.fragment.split("?", 1)[1] if "?" in parsed.fragment else parsed.query
    statuses = parse_qs(query).get("status", [])
    if statuses and not url_confirms_down_list:
        raise RuntimeError(f"当前标签不是商品已下架列表: {page_url}")

    frame = get_frame(page)
    if not S.LIST_CONTAINER:
        raise RuntimeError("未配置 LIST_CONTAINER，无法确认列表上下文。")
    list_box = frame.locator(S.LIST_CONTAINER).first
    try:
        if await list_box.count() == 0 or not await list_box.is_visible():
            raise RuntimeError("商品已下架列表未渲染完成：未找到列表容器。")
    except AttributeError:
        if await list_box.count() == 0:
            raise RuntimeError("商品已下架列表未渲染完成：未找到列表容器。")

    selected = (
        frame.locator(S.DOWN_FILTER_SELECTED).first if S.DOWN_FILTER_SELECTED else None
    )
    active_down_tab = False
    if selected is not None:
        try:
            if await selected.count() > 0 and await selected.is_visible():
                active_down_tab = True
        except Exception:  # noqa: BLE001
            pass

    if url_confirms_down_list or active_down_tab:
        return
    raise RuntimeError("商品列表已打开，但无法确认已下架筛选处于选中状态。")


async def ensure_down_list(page: Page) -> None:
    """确保回到「已下架」商品列表。

    编辑页被阻断/失败后常停在详情，不回到列表会导致下一轮扫不到行。
    """
    try:
        await assert_down_list_ready(page)
        return
    except Exception:  # noqa: BLE001
        pass

    list_url = "https://yiyao.meituan.com/main/frame#/page/product/list/single"
    last_err: Exception | None = None

    for attempt in range(3):
        # 1) 尝试点返回（壳层或 iframe 内）
        for root in (page, get_frame(page)):
            for sel in (
                "button:has-text('返回')",
                "a:has-text('返回')",
                "[class*='back']:has-text('返回')",
                "span:has-text('返回')",
                "div:has-text('返回列表')",
            ):
                try:
                    btn = root.locator(sel).first
                    if await btn.count() > 0 and await btn.is_visible():
                        await btn.click(timeout=2500)
                        await page.wait_for_timeout(900)
                        break
                except Exception:  # noqa: BLE001
                    continue

        # 2) 强制跳列表路由（SPA hash 变更 + 完整 goto 双保险）
        try:
            if "product/list/single" not in (page.url or ""):
                await page.evaluate(
                    """() => {
                      try {
                        window.location.hash = '#/page/product/list/single';
                      } catch (e) {}
                    }"""
                )
                await page.wait_for_timeout(1000)
            if "product/list/single" not in (page.url or ""):
                await page.goto(list_url, wait_until="domcontentloaded")
                await page.wait_for_timeout(1500)
            else:
                # 已在列表 hash 但仍可能是旧 iframe，再点一次导航刷新内容
                if attempt > 0:
                    await page.goto(list_url, wait_until="domcontentloaded")
                    await page.wait_for_timeout(1500)
        except Exception as exc:  # noqa: BLE001
            last_err = exc

        # 3) 等 iframe 列表特征
        frame = get_frame(page)
        try:
            await frame.locator(S.LIST_ROW).first.wait_for(
                state="visible", timeout=8000
            )
        except Exception:  # noqa: BLE001
            try:
                await frame.locator("ul.roo-tabs-nav").first.wait_for(
                    state="visible", timeout=5000
                )
            except Exception as exc:  # noqa: BLE001
                last_err = exc

        # 4) 切到「已下架」
        try:
            tab = frame.locator(S.DOWN_FILTER).first
            if await tab.count() > 0:
                await tab.click(timeout=8000)
                await page.wait_for_timeout(1000)
        except Exception as exc:  # noqa: BLE001
            last_err = exc

        # 5) 等表格数据真正渲染（空壳列表不算成功）
        try:
            for _ in range(15):
                row_count = await frame.locator(S.LIST_ROW).count()
                if row_count > 0:
                    break
                await page.wait_for_timeout(400)
        except Exception as exc:  # noqa: BLE001
            last_err = exc

        try:
            await assert_down_list_ready(page)
            # 再确认至少有行，或页面明确空态；有容器+选中 Tab 即可返回
            return
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            await page.wait_for_timeout(600)

    raise RuntimeError(f"无法回到已下架列表: {last_err}")


async def logout_account(page: Page) -> bool:
    """退出当前账号并验证登录态已清除。"""
    menu_openers = (
        "div.acctinfo-container-wrapper, div.acctinfo-container, "
        "IMG.ai-avatar, [class*='acctinfo']"
    )
    logout_items = (
        "li.btn-logout, li:has-text('退出登录'), li:has-text('退出'), "
        "div[class*='logout']:has-text('退出'), a:has-text('退出登录')"
    )
    confirm_selectors = (
        "div[role='dialog'] button:has-text('确定'), "
        "div[role='dialog'] button:has-text('退出'), "
        "div[class*='modal'] button:has-text('确定'), "
        "button:has-text('确认退出')"
    )

    menu_visible = False
    for _ in range(8):
        try:
            opener = page.locator(menu_openers).first
            if await opener.count() == 0 or not await opener.is_visible(timeout=1500):
                await page.wait_for_timeout(500)
                continue
            await opener.click(timeout=4000, force=True)
            menu = page.locator("div.acctinfo-dropmenu-container").first
            for _ in range(6):
                if await menu.count() > 0 and await menu.is_visible(timeout=400):
                    menu_visible = True
                    break
                await page.wait_for_timeout(300)
            if menu_visible:
                break
        except Exception:  # noqa: BLE001
            await page.wait_for_timeout(500)

    clicked = False
    if menu_visible:
        try:
            item = page.locator(logout_items).first
            if await item.count() > 0 and await item.is_visible(timeout=1500):
                await item.click(timeout=6000, force=True)
                clicked = True
                await page.wait_for_timeout(800)
        except Exception:  # noqa: BLE001
            clicked = False

    # 确认弹窗必须在最终状态检查之前处理；旧实现的 return 位于此逻辑之前，
    # 导致“需要确认退出”的页面永远不会真正完成登出。
    if clicked:
        try:
            confirm = page.locator(confirm_selectors).first
            if await confirm.count() > 0 and await confirm.is_visible(timeout=1200):
                await confirm.click(timeout=3000, force=True)
                await page.wait_for_timeout(1000)
        except Exception:  # noqa: BLE001
            pass

    try:
        state_after = await detect_access_state(page)
        if state_after != "login_required":
            # 仅清理当前 context 的 Cookie，不触碰浏览器 profile 文件。
            await page.context.clear_cookies()
            await page.goto(
                "https://waimaie.meituan.com/new_fe/login_gw#/login",
                wait_until="domcontentloaded",
            )
            await page.wait_for_timeout(1000)
            state_after = await detect_access_state(page)
    except Exception:  # noqa: BLE001
        return False
    return state_after == "login_required"


_AUDIT_ERROR_MARKERS = (
    "触发{",
    "堆砌",
    "蹭词",
    "审核不通过",
    "审核驳回",
    "不符合",
    "不合规",
    "请修改",
    "请检查",
    "违规",
    "超出类目经营范围",
    "必填",
    "请填写",
    "不能为空",
    "请选择",
)
_AUDIT_REASON_START_MARKERS = (
    "该商品审核不通过",
    "审核不通过",
    "超出类目经营范围",
    "触发{",
    "商品信息存在堆砌",
)
_AUDIT_REASON_END_MARKERS = (
    "包装条形码",
    "条形码",
    "SKUID",
    "SPUID",
    "店内码",
)
_TITLE_STATUS_PREFIXES = (
    "修正后可售",
    "延时下架商品",
    "即将下架",
    "立即下架",
    "可售",
    "不可售",
    "审核驳回",
    "已下架",
    "审核中",
    "售卖中",
    "审核通过",
    "已售罄",
)


def _looks_like_audit_error(text: str) -> bool:
    value = " ".join((text or "").split())
    if len(value) < 4:
        return False
    return any(marker in value for marker in _AUDIT_ERROR_MARKERS)


def _looks_like_row_metadata(text: str) -> bool:
    value = " ".join((text or "").split())
    if not value:
        return True
    if re.fullmatch(
        r"(?:19|20)\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}(?:日)?"
        r"(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?",
        value,
    ):
        return True
    if re.match(r"^\d+[.、)]\s*", value):
        return True
    if value in {
        "已下架",
        "审核驳回",
        "审核中",
        "售卖中",
        "出售中",
        "已售罄",
        "可售",
        "不可售",
        "审核通过",
        "即将下架",
        "立即下架",
        "延时下架商品",
        "立即修改",
        "编辑",
        "上架",
    }:
        return True
    return value.startswith(
        ("UPC", "SPUID", "SKUID", "包装条形码", "条形码", "规格", "价格", "库存")
    )


def _strip_title_status_prefix(text: str) -> str:
    value = (text or "").strip()
    prefixes = sorted(_TITLE_STATUS_PREFIXES, key=len, reverse=True)
    changed = True
    while changed and value:
        changed = False
        for prefix in prefixes:
            if value.startswith(prefix):
                value = value[len(prefix):].strip(" -|｜:：")
                changed = True
                break
    value = re.sub(r"\s+\d+[.、)]\s*$", "", value).strip()
    return value


async def _extract_audit_row_fields(row) -> tuple[str, str]:
    """从审核驳回行提取商品标题和审核结果文本。

    审核驳回表格的列序与已下架表格不同，且不同账号/版本可能增减列。
    这里按内容特征提取：含报错关键词的最长单元格作为审核结果，剩余
    最长文本单元格作为商品标题，避免把 SPUID 或操作按钮当成报错。
    """
    cells: list[str] = []
    try:
        cell_locator = row.locator("td.roo-tableNew-cell")
        count = await cell_locator.count()
    except Exception:  # noqa: BLE001
        count = 0
    for index in range(min(count, 20)):
        try:
            text = " ".join((await cell_locator.nth(index).inner_text()).split())
        except Exception:  # noqa: BLE001
            continue
        if text:
            cells.append(text)

    audit_text = ""
    title = ""
    for text in cells:
        if not _looks_like_audit_error(text):
            continue
        starts = [
            text.find(marker)
            for marker in _AUDIT_REASON_START_MARKERS
            if marker in text
        ]
        reason_start = min(starts) if starts else 0
        if reason_start > 0:
            prefix = text[:reason_start].strip()
            candidate = _strip_title_status_prefix(prefix)
            if (
                len(candidate) >= 4
                and not _looks_like_row_metadata(candidate)
                and not candidate.startswith(("立即下架", "延时下架", "即将下架"))
            ):
                title = candidate
        reason = text[reason_start:].strip()
        for end_marker in _AUDIT_REASON_END_MARKERS:
            end = reason.find(end_marker)
            if end > 0:
                reason = reason[:end].strip()
                break
        if reason:
            audit_text = reason
        break

    title_candidates = []
    for text in cells:
        if text == audit_text or _looks_like_row_metadata(text):
            continue
        # 含审核原因的长文本已经在上方处理，不能再拿来当标题。
        if any(marker in text for marker in _AUDIT_REASON_START_MARKERS):
            if not title:
                starts = [
                    text.find(marker)
                    for marker in _AUDIT_REASON_START_MARKERS
                    if marker in text
                ]
                prefix = text[: min(starts)].strip() if starts else ""
                candidate = _strip_title_status_prefix(prefix)
                if (
                    len(candidate) >= 4
                    and not _looks_like_row_metadata(candidate)
                    and not candidate.startswith(("立即下架", "延时下架", "即将下架"))
                ):
                    title = candidate
            continue
        title_candidates.append(text)
    if not title and title_candidates:
        title = max(title_candidates, key=len)

    if title:
        # 标题单元格偶尔带 UPC/SPUID 等附加信息，截断到标题本身。
        title = re.split(
            r"\s*(?:UPC|SPUID|SKUID|包装条形码|条形码)\s*[:：]",
            title,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0].strip()
        title = _strip_title_status_prefix(title)

    if not title:
        # 表格列序可能随账号/版本变化：逐单元格寻找最长的非元数据文本。
        fallback_candidates: list[str] = []
        for cell in cells:
            for line in (part.strip() for part in cell.splitlines()):
                candidate = _strip_title_status_prefix(line)
                if (
                    len(candidate) >= 4
                    and not _looks_like_row_metadata(candidate)
                    and not any(marker in candidate for marker in _AUDIT_REASON_START_MARKERS)
                ):
                    fallback_candidates.append(candidate)
        if fallback_candidates:
            title = max(fallback_candidates, key=len)
    return title, audit_text


async def scan_visible_rows(page: Page, *, audit_mode: bool = False) -> List[ListRow]:
    """读取当前分页已渲染的可见商品行。"""
    frame = get_frame(page)
    rows = frame.locator(S.LIST_ROW)
    if audit_mode:
        expected = await _audit_expected_total(frame)
        count = await _wait_for_audit_rows(rows, page, expected)
    else:
        count = await rows.count()
        # 列表切换/刷新后表格可能晚于容器出现，给行渲染一个短暂窗口，
        # 避免把仍在加载的 0 行误判为空列表。
        deadline = time.monotonic() + 5
        while count == 0 and time.monotonic() < deadline:
            await page.wait_for_timeout(300)
            count = await rows.count()
    result: list[ListRow] = []

    for i in range(count):
        row = rows.nth(i)
        if not await row.is_visible():
            continue
        # 标题：审核驳回表格与已下架表格列序不同，分别提取。
        audit_result_text = ""
        if audit_mode:
            title, audit_result_text = await _extract_audit_row_fields(row)
        else:
            title = ""
        if not title:
            try:
                title_loc = row.locator(S.LIST_ROW_TITLE).first
                if await title_loc.count() > 0:
                    title = (await title_loc.inner_text()).strip()
            except Exception:  # noqa: BLE001
                title = ""
        if not title:
            try:
                # 第 3 列是商品信息（含名称/UPC）
                info_cell = row.locator("td.roo-tableNew-cell").nth(2)
                raw = (await info_cell.inner_text()).strip()
                title = raw.split("\n")[0].strip() if raw else ""
            except Exception:  # noqa: BLE001
                raw = (await row.inner_text()).strip()
                # 行首常是状态文案，尽量跳过
                parts = [p.strip() for p in raw.split("\n") if p.strip()]
                skip = {"已下架", "审核驳回", "审核中", "售卖中", "已售罄"}
                title = next(
                    (p for p in parts if p not in skip), parts[0] if parts else ""
                )

        if not title:
            continue

        status_text = ""
        try:
            status_loc = row.locator(S.LIST_ROW_STATUS).first
            status_text = (await status_loc.inner_text()).strip()
        except Exception:  # noqa: BLE001
            status_text = await row.inner_text()

        status = _parse_status(status_text)
        # 已下架 Tab 内，部分行状态角标写“已下架”，部分写“审核驳回”。
        # 若整行文本明确含“审核驳回/审核中”，以更具体状态为准。
        try:
            row_text = (await row.inner_text()).strip()
        except Exception:  # noqa: BLE001
            row_text = status_text
        if "审核驳回" in row_text:
            status = ProductStatus.REJECTED
            status_text = "审核驳回"
        elif "审核中" in row_text:
            status = ProductStatus.IN_REVIEW
            status_text = "审核中"
        elif status == ProductStatus.UNKNOWN and "已下架" in row_text:
            status = ProductStatus.DOWN
            status_text = "已下架"

        has_uplist = False
        try:
            btn = row.locator(S.ROW_UPLIST_BUTTON)
            # 行内必须可见可点，避免误判工具栏
            has_uplist = await btn.count() > 0 and await btn.first.is_visible()
        except Exception:  # noqa: BLE001
            has_uplist = False

        row_key = await _read_row_key(row)

        down_reasons: tuple[str, ...] = ()
        try:
            reason_nodes = row.locator(S.LIST_ROW_DOWN_REASON)
            reason_texts = await reason_nodes.all_inner_texts()
            down_reasons = tuple(
                " ".join(text.split()) for text in reason_texts if text.strip()
            )
        except Exception:  # noqa: BLE001
            down_reasons = ()

        if audit_mode:
            # 只把审核结果单元格交给报错解析，避免把商品标题/SPUID 当成报错。
            audit_text = audit_result_text or row_text
        else:
            # 已下架列表没有独立“审核结果”列；整行文本含价格、SKUID 等，
            # 直接交给报错解析会把「27-2」之类价格片段误判成阻断。
            # 只有下架原因本身明确写了堆砌/蹭词时才带上。
            audit_text = "；".join(
                reason
                for reason in down_reasons
                if "堆砌" in reason or "蹭词" in reason
            )

        result.append(
            ListRow(
                title=title,
                status=status,
                has_row_uplist=has_uplist,
                index=i,
                raw_status_text=status_text,
                row_key=row_key,
                down_reasons=down_reasons,
                audit_text=audit_text,
            )
        )
    return result


async def _audit_expected_total(frame: FrameLocator) -> int | None:
    """从选中的「审核驳回 N」Tab 读取本页应有行数。"""
    try:
        selected = frame.locator(S.AUDIT_REJECTED_TAB_SELECTED).first
        if await selected.count() > 0:
            text = await selected.inner_text()
            match = re.search(r"(\d[\d,]*)", text or "")
            if match:
                return int(match.group(1).replace(",", ""))
    except Exception:  # noqa: BLE001
        pass
    return None


async def _wait_for_audit_rows(rows, page: Page, expected: int | None) -> int:
    """审核表先渲染 20 条再补齐；等行数达到 Tab 计数或稳定。"""
    deadline = time.monotonic() + 10
    last = -1
    while time.monotonic() < deadline:
        count = await rows.count()
        if expected is not None and count >= expected:
            return count
        if expected is None and count > 0 and count == last:
            return count
        last = count
        await page.wait_for_timeout(250)
    return last if last >= 0 else await rows.count()


def pick_actionable(rows: List[ListRow]) -> List[ListRow]:
    """只选已下架且具有稳定主键的商品。

    下架原因和行级上架仅用于扫描诊断及保存后的兜底，不能作为详情修复前的
    门禁，否则会漏掉可由详情页完成修复的商品。
    """
    return [
        r
        for r in rows
        if r.status == ProductStatus.DOWN and bool((r.row_key or "").strip())
    ]


def pick_uplist_candidates(rows: List[ListRow]) -> List[ListRow]:
    """已下架阶段只选状态确实为「已下架」且具备稳定主键的商品。

    「已下架」Tab 会混显「审核驳回」和「审核中」行；审核驳回必须走独立的
    「商品审核 → 审核驳回」入口，不能在这里被再次编辑或上架。
    """
    return [
        row
        for row in rows
        if row.status == ProductStatus.DOWN
        and bool((row.row_key or "").strip())
    ]


async def read_title_input(frame: FrameLocator) -> str:
    locator = frame.locator(S.TITLE_INPUT).first
    try:
        return (await locator.input_value()).strip()
    except Exception:  # noqa: BLE001
        return (await locator.inner_text()).strip()


async def fill_title_input(frame: FrameLocator, title: str) -> None:
    value = (title or "").strip()
    if not value:
        raise ValueError("标题不能为空")
    locator = frame.locator(S.TITLE_INPUT).first
    await locator.wait_for(state="visible", timeout=10000)
    await locator.click(force=True)
    await locator.fill(value)
    await locator.press("Tab")
    actual = (await locator.input_value()).strip()
    if actual != value:
        raise RuntimeError(f"标题回填后回读不一致: expected={value!r} actual={actual!r}")


async def count_sku_data_rows(frame: FrameLocator) -> int:
    """统计“售卖规格”表格的数据行，排除表头和空行。"""
    locator = frame.locator(S.SKU_DATA_ROW)
    try:
        count = await locator.count()
    except Exception:  # noqa: BLE001
        return 0
    visible = 0
    for index in range(count):
        try:
            if await locator.nth(index).is_visible():
                visible += 1
        except Exception:  # noqa: BLE001
            continue
    return visible


async def detect_spec_type(frame: FrameLocator) -> tuple[SpecType, int]:
    """按售卖规格数据行数判断单/多规格。"""
    rows = await count_sku_data_rows(frame)
    if rows == 1:
        return SpecType.SINGLE, rows
    if rows >= 2:
        return SpecType.MULTI, rows
    return SpecType.UNKNOWN, rows


async def ensure_audit_rejected(page: Page) -> FrameLocator:
    """进入“商品审核 → 审核驳回”独立列表。"""
    frame = get_frame(page)
    try:
        selected = frame.locator(S.AUDIT_REJECTED_TAB_SELECTED).first
        if await selected.count() > 0 and await selected.is_visible():
            return frame
    except Exception:  # noqa: BLE001
        pass

    async def click_short_text(scope, text: str, max_len: int = 30) -> bool:
        try:
            locator = scope.get_by_text(text, exact=False)
            count = await locator.count()
        except Exception:  # noqa: BLE001
            return False
        for index in range(min(count, 30)):
            item = locator.nth(index)
            try:
                if not await item.is_visible():
                    continue
                label = " ".join((await item.inner_text()).split())
                if label and len(label) <= max_len:
                    await item.click(timeout=5000)
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    on_audit_page = "product/list/audit" in (getattr(page, "url", "") or "")
    if not on_audit_page:
        # 真实菜单结构：商品管理 > 商品审核；父菜单未展开时先展开。
        clicked_menu = await click_short_text(page, S.AUDIT_MENU_TEXT)
        if not clicked_menu:
            await click_short_text(page, S.AUDIT_MENU_PARENT)
            await page.wait_for_timeout(800)
            clicked_menu = await click_short_text(page, S.AUDIT_MENU_TEXT)
        if clicked_menu:
            await page.wait_for_timeout(600)
        # 菜单可能只切换了外框，内容 iframe 还没挂载；直接路由兜底。
        if "product/list/audit" not in (getattr(page, "url", "") or ""):
            await page.goto(AUDIT_LIST_URL, wait_until="domcontentloaded")
            await page.wait_for_timeout(1000)

    frame = get_frame(page)

    async def wait_for_tab(scope, timeout_seconds: float = 8.0) -> bool:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            try:
                if await scope.get_by_text(S.AUDIT_REJECTED_TAB, exact=False).count() > 0:
                    return True
            except Exception:  # noqa: BLE001
                pass
            await page.wait_for_timeout(300)
        return False

    await wait_for_tab(frame)
    # 审核页顶部是计数筛选（全部/审核中/审核驳回/审核通过/延时下架）。
    # 只点短文本，避免点进某一行审核结果里的“审核驳回”。
    clicked = False
    for scope in (frame, page):
        if await click_short_text(scope, S.AUDIT_REJECTED_TAB, max_len=24):
            clicked = True
            break
    if not clicked:
        # 真实页面偶发外框已切路由但 iframe 仍为空，直接路由重进后再点。
        await page.goto(AUDIT_LIST_URL, wait_until="domcontentloaded")
        await page.wait_for_timeout(1000)
        frame = get_frame(page)
        await wait_for_tab(frame)
        for scope in (frame, page):
            if await click_short_text(scope, S.AUDIT_REJECTED_TAB, max_len=24):
                clicked = True
                break
    if not clicked:
        raise RuntimeError("未找到“商品审核 → 审核驳回”入口。")
    await page.wait_for_timeout(1200)
    frame = get_frame(page)
    try:
        selected = frame.locator(S.AUDIT_REJECTED_TAB_SELECTED).first
        if await selected.count() > 0 and await selected.is_visible():
            return frame
    except Exception:  # noqa: BLE001
        pass
    # 有的页面选中态不在 roo-tabs；只要表格出现就继续，后续读取报错再校验。
    if await frame.locator(S.LIST_ROW).count() > 0:
        return frame
    raise RuntimeError("审核驳回列表未渲染完成。")


async def ensure_audit_page_size(page: Page, size: int = 100) -> int:
    """审核驳回列表的每页条数；不调用已下架列表断言。"""
    current = await read_page_size(page)
    if current == size:
        return size
    await _set_page_size_via_ui(page, size)
    after = await _wait_for_page_size(page, size, timeout_ms=12000)
    if after != size:
        raise RuntimeError(f"审核驳回列表每页条数设置失败，当前={after}")
    return after


async def scan_audit_rows(page: Page) -> List[ListRow]:
    return await scan_visible_rows(page, audit_mode=True)


async def click_row_audit_edit(
    page: Page,
    *,
    title: str = "",
    row_key: str = "",
) -> None:
    """审核驳回列表：优先“立即修改”，回退“编辑”/标题。"""
    frame = get_frame(page)
    # 从编辑页返回后审核列表会重新渲染；给目标行一个短暂的等待窗口。
    deadline = time.monotonic() + 8
    while True:
        try:
            row = await _row_by_identity(frame, title=title, row_key=row_key)
            break
        except RuntimeError:
            if time.monotonic() >= deadline:
                raise
            await page.wait_for_timeout(300)
    button = row.locator(S.ROW_AUDIT_EDIT_BUTTON).first
    if await button.count() > 0:
        await button.click()
        return
    title_loc = row.locator(S.LIST_ROW_TITLE).first
    if await title_loc.count() > 0:
        await title_loc.click()
        return
    raise RuntimeError(f"审核驳回行未找到“立即修改/编辑”按钮: {row_key or title}")


async def click_row_edit(
    page: Page,
    title: str = "",
    row_key: str = "",
) -> None:
    """点击指定行的编辑。优先 row_key，标题仅作回退。"""
    frame = get_frame(page)
    row = await _row_by_identity(frame, title=title, row_key=row_key)
    btn = row.locator(S.ROW_EDIT_BUTTON).first
    if await btn.count() == 0:
        # 有的后台点击标题进编辑
        await row.locator(S.LIST_ROW_TITLE).first.click()
        return
    await btn.click()


async def click_row_uplist(
    page: Page,
    title: str = "",
    row_key: str = "",
) -> None:
    """点击行级上架，绝不点批量工具栏。优先 row_key。"""
    frame = get_frame(page)
    row = await _row_by_identity(frame, title=title, row_key=row_key)
    btn = row.locator(S.ROW_UPLIST_BUTTON).first
    if await btn.count() == 0:
        raise RuntimeError(f"行内未找到上架按钮: key={row_key or '-'} title={title}")
    await btn.click()


_UPLIST_COUNT_RE = re.compile(
    r"共需上架\s*(\d+)\s*个[，,]\s*上架成功\s*(\d+)\s*个[，,]\s*上架失败\s*(\d+)\s*个"
)
_UPLIST_REASON_RE = re.compile(
    r"「([^」]+)」\s*(\d+)\s*个[，,]\s*涉及商品[：:]\s*(.+)", re.DOTALL
)


def parse_uplist_modal_text(text: str) -> UplistResult:
    """解析行级上架结果弹窗；格式见 spec 5.4.2。"""
    raw = (text or "").strip()
    counts = _UPLIST_COUNT_RE.search(raw)
    total = success = fail = 0
    if counts:
        total, success, fail = (int(value) for value in counts.groups())
    toast_success = bool(
        re.search(r"(?:商品)?上架成功[～~]?", raw)
        and "上架失败" not in raw
        and "共需上架" not in raw
    )
    if toast_success:
        total, success, fail = 1, 1, 0
    reason = ""
    affected_count = 0
    product_titles: tuple[str, ...] = ()
    reason_match = _UPLIST_REASON_RE.search(raw)
    if reason_match:
        reason = reason_match.group(1).strip()
        affected_count = int(reason_match.group(2))
        product_blob = reason_match.group(3)
        product_blob = re.split(r"\r?\n", product_blob, maxsplit=1)[0]
        product_blob = re.sub(
            r"\s*(?:确定|知道了|关闭)\s*$", "", product_blob
        ).strip()
        product_titles = tuple(
            part.strip()
            for part in re.split(r"[、；;]\s*", product_blob)
            if part.strip()
        )

    if toast_success:
        outcome = UplistOutcome.SUCCESS
    elif counts:
        if total == 1 and success == 1 and fail == 0:
            outcome = UplistOutcome.SUCCESS
        elif total == 1 and success == 0 and fail == 1:
            outcome = UplistOutcome.FAILED
        else:
            outcome = UplistOutcome.UNKNOWN
    else:
        outcome = UplistOutcome.UNKNOWN
    return UplistResult(
        outcome=outcome,
        total=total,
        success=success,
        fail=fail,
        reason=reason,
        affected_count=affected_count,
        product_titles=product_titles,
        raw_text=raw,
    )


async def _wait_uplist_text(page: Page, *, timeout_ms: int = 6000) -> str:
    deadline = time.monotonic() + timeout_ms / 1000
    scopes = [page, get_frame(page)]
    while time.monotonic() < deadline:
        for scope in scopes:
            for selector in (S.UPLIST_MODAL, S.UPLIST_TOAST):
                try:
                    locator = scope.locator(selector)
                    count = await locator.count()
                except Exception:  # noqa: BLE001
                    continue
                for index in range(min(count, 8)):
                    item = locator.nth(index)
                    try:
                        if not await item.is_visible():
                            continue
                        text = (await item.inner_text()).strip()
                    except Exception:  # noqa: BLE001
                        continue
                    if any(
                        token in text
                        for token in ("共需上架", "上架成功", "上架失败", "维护频次")
                    ):
                        return text
        await page.wait_for_timeout(250)
    return ""


async def close_uplist_modal(page: Page) -> None:
    """关闭上架结果弹窗；真实按钮文案可能是“确 定”（带空格）。"""
    for scope in (page, get_frame(page)):
        try:
            buttons = scope.locator(
                "div.roo-modal:visible button, "
                "div[class*='modal']:visible button, "
                "div[class*='dialog']:visible button"
            )
            for index in range(min(await buttons.count(), 12)):
                button = buttons.nth(index)
                try:
                    if not await button.is_visible():
                        continue
                    label = "".join((await button.inner_text()).split())
                except Exception:  # noqa: BLE001
                    continue
                if label in {"确定", "知道了", "关闭", "确认"}:
                    await button.click(timeout=3000)
                    await page.wait_for_timeout(300)
                    return
        except Exception:  # noqa: BLE001
            continue
    for scope in (page, get_frame(page)):
        for selector in (
            "div.roo-modal:visible [class*='close']",
            "div[class*='modal']:visible [class*='close']",
            "div.roo-modal:visible button[aria-label*='close' i]",
        ):
            try:
                button = scope.locator(selector).first
                if await button.count() > 0 and await button.is_visible():
                    await button.click(timeout=2500)
                    await page.wait_for_timeout(300)
                    return
            except Exception:  # noqa: BLE001
                continue
    with contextlib.suppress(Exception):
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(300)


_BLOCKING_MODAL_SELECTOR = "div.roo-modal:visible, div[role='dialog']:visible"


async def _blocking_modal_count(page: Page) -> int:
    """统计当前可见的阻断弹窗；测试替身返回非整数时按 0 处理。"""
    total = 0
    scopes = [page]
    try:
        scopes.append(get_frame(page))
    except Exception:  # noqa: BLE001
        pass
    for scope in scopes:
        try:
            value = await scope.locator(_BLOCKING_MODAL_SELECTOR).count()
        except Exception:  # noqa: BLE001
            continue
        if isinstance(value, int) and value > 0:
            total += value
    return total


async def dismiss_blocking_modals(page: Page) -> int:
    """清理上一件遗留的结果/字段更新弹窗，避免遮挡下一件操作。

    字段更新提示优先选择“暂不更新”，绝不接受平台建议值覆盖商品字段。
    """
    dismissed = 0
    for _ in range(3):
        try:
            frame = get_frame(page)
        except Exception:  # noqa: BLE001
            frame = None
        try:
            if frame is not None:
                field_modal = frame.locator(_BLOCKING_MODAL_SELECTOR).filter(
                    has_text="字段更新提示"
                ).first
                count = await field_modal.count()
                if (
                    isinstance(count, int)
                    and count > 0
                    and await field_modal.is_visible()
                ):
                    button = field_modal.locator("button:has-text('暂不更新')").first
                    if await button.count() > 0 and await button.is_visible():
                        await button.click(timeout=5000)
                        await page.wait_for_timeout(350)
                        dismissed += 1
                        continue
        except Exception:  # noqa: BLE001
            pass

        if await _blocking_modal_count(page) == 0:
            break
        await close_uplist_modal(page)
        await page.wait_for_timeout(350)
        dismissed += 1
        if await _blocking_modal_count(page) == 0:
            break
    return dismissed


async def click_row_uplist_and_read(
    page: Page,
    *,
    title: str = "",
    row_key: str = "",
) -> UplistResult:
    """点击行级上架并读取结果弹窗；不会点击批量工具栏。"""
    await click_row_uplist(page, title=title, row_key=row_key)
    text = await _wait_uplist_text(page)
    result = parse_uplist_modal_text(text)
    await close_uplist_modal(page)
    return result


async def verify_absent(
    page: Page,
    title: str = "",
    row_key: str = "",
) -> bool:
    """刷新后确认该商品不在当前列表中（上架完成判据）。"""
    await reload_and_get_frame(page)
    # 刷新后若仍处于已下架上下文，不要点 Tab（会把页码重置回第 1 页）。
    try:
        await assert_down_list_ready(page)
    except Exception:  # noqa: BLE001
        await ensure_down_list(page)
    frame = get_frame(page)

    if row_key:
        try:
            await _row_by_key(frame, row_key)
            return False
        except RuntimeError:
            return True

    # 标题回退：归一化斜杠/空白后再比
    rows = frame.locator(S.LIST_ROW)
    count = await rows.count()
    target = _normalize_title(title)
    if not target:
        return True
    for i in range(count):
        row = rows.nth(i)
        try:
            cell = (await row.locator(S.LIST_ROW_TITLE).inner_text()).strip()
        except Exception:  # noqa: BLE001
            cell = (await row.inner_text()).strip()
        cell_n = _normalize_title(cell.split("\n")[0] if cell else "")
        if cell_n == target or target in cell_n or cell_n in target:
            return False
    return True


async def _row_confirmation_from_locator(row, key: str) -> RowConfirmation:
    status_text = ""
    try:
        status_text = (
            await row.locator(S.LIST_ROW_STATUS).first.inner_text()
        ).strip()
    except Exception:  # noqa: BLE001
        status_text = await row.inner_text()
    has_row_uplist = False
    try:
        button = row.locator(S.ROW_UPLIST_BUTTON).first
        has_row_uplist = await button.count() > 0 and await button.is_visible()
    except Exception:  # noqa: BLE001
        pass
    return RowConfirmation(key, _parse_status(status_text), has_row_uplist)


async def _confirm_row_across_pages(
    page: Page,
    row_key: str,
    *,
    audit_mode: bool,
) -> RowConfirmation | None:
    """刷新后扫描目标列表全部分页，确认 row_key 是否仍存在。"""
    await reload_and_get_frame(page)
    if audit_mode:
        if "product/list/audit" not in (getattr(page, "url", "") or ""):
            await ensure_audit_rejected(page)
    else:
        try:
            await assert_down_list_ready(page)
        except Exception:  # noqa: BLE001
            await ensure_down_list(page)

    # 留出异步列表刷新时间，再开始跨页确认。
    await page.wait_for_timeout(800)
    try:
        info = await read_page_info(page, include_row_keys=False)
    except Exception:
        try:
            if await get_frame(page).locator(S.LIST_ROW).count() == 0:
                return None
        except Exception:  # noqa: BLE001
            pass
        raise

    if info.current != 1:
        if audit_mode:
            info = await goto_table_page_num(page, 1)
        else:
            info = await goto_list_page_num(page, 1)

    visited_first_keys: set[tuple[int, str]] = set()
    for _ in range(60):
        frame = get_frame(page)
        try:
            row = await _row_by_key(frame, row_key)
        except RuntimeError:
            row = None
        if row is not None:
            return await _row_confirmation_from_locator(row, row_key)

        info = await read_page_info(page, include_row_keys=False)
        if not info.has_next:
            return None
        marker = (int(info.current or 1), (info.first_row_key or "").strip())
        if marker in visited_first_keys:
            raise PaginationStalledError(
                f"确认第 {info.current} 页状态时检测到分页未变化"
            )
        visited_first_keys.add(marker)
        info = await click_next_page(
            page,
            info,
            allow_url_fallback=not audit_mode,
        )
    raise PaginationStalledError("保存后确认跨页扫描超过 60 页")


async def confirm_row_after_save(
    page: Page,
    row_key: str,
    *,
    timeout_ms: int = 12000,
) -> RowConfirmation | None:
    """刷新后跨全部分页确认商品是否仍在已下架列表。

    返回 ``None`` 表示目标行已消失；存在时返回该行最新状态。
    ``timeout_ms`` 保留为兼容参数，跨页扫描由分页上限保护。
    """
    key = (row_key or "").strip()
    if not key:
        raise ValueError("confirm_row_after_save 需要 row_key")
    return await _confirm_row_across_pages(page, key, audit_mode=False)


async def confirm_row_after_audit_save(
    page: Page,
    row_key: str,
    *,
    timeout_ms: int = 10000,
) -> RowConfirmation | None:
    """审核驳回保存后，按 row_key 确认行是否仍停留在审核驳回列表。"""
    key = (row_key or "").strip()
    if not key:
        raise ValueError("confirm_row_after_audit_save 需要 row_key")
    return await _confirm_row_across_pages(page, key, audit_mode=True)


# 兼容旧调用名
async def verify_title_absent(page: Page, title: str) -> bool:
    return await verify_absent(page, title=title)


def _normalize_title(text: str) -> str:
    """标题归一化：统一斜杠与空白，减少全角/半角差异导致的找不到行。"""
    if not text:
        return ""
    t = text.replace("／", "/").replace("\\", "/")
    t = re.sub(r"\s+", "", t)
    return t.strip()


async def _row_by_identity(
    frame: FrameLocator,
    title: str = "",
    row_key: str = "",
):
    """优先主键定位，失败再按标题。"""
    if row_key and str(row_key).strip():
        try:
            return await _row_by_key(frame, str(row_key).strip())
        except RuntimeError:
            # 主键未命中时再试标题
            pass
    if title:
        return await _row_by_title(frame, title)
    raise RuntimeError("定位行失败：未提供 row_key 或 title")


async def _batch_inner_texts(locator) -> list[str]:
    """一次读取一组节点的 innerText；测试替身无 evaluate_all 时返回空。"""
    try:
        values = await locator.evaluate_all(
            "(nodes) => nodes.map(n => (n.innerText || '').trim())"
        )
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(values, list):
        return []
    return [str(value) for value in values]


async def _row_by_key(frame: FrameLocator, row_key: str):
    """通过安全转义的属性选择器直达主键行，禁止遍历整页列表。"""
    key = (row_key or "").strip()
    if not key:
        raise RuntimeError("列表中找不到空主键行")
    escaped_key = _escape_css_string(key)
    for attr in S.ROW_KEY_ATTRIBUTES:
        candidate = frame.locator(f"{S.LIST_ROW}[{attr}='{escaped_key}']")
        if await candidate.count() > 0:
            return candidate.first
    # 审核驳回表格不一定有 data-row-key；用行文本里的 SPUID 兜底。
    try:
        rows = frame.locator(S.LIST_ROW)
        texts = await _batch_inner_texts(rows)
        for index, text in enumerate(texts[:100]):
            if key in text:
                return rows.nth(index)
        if not texts:
            count = await rows.count()
            for index in range(min(count, 100)):
                row = rows.nth(index)
                try:
                    text = await row.inner_text(timeout=1500)
                except Exception:  # noqa: BLE001
                    continue
                if key in text:
                    return row
    except Exception:  # noqa: BLE001
        pass
    raise RuntimeError(f"列表中找不到主键行: {key}")


def _escape_css_string(value: str) -> str:
    """将属性字符串编码为 CSS 十六进制转义，避免主键破坏选择器。"""
    return "".join(f"\\{ord(char):x} " for char in value)


async def _row_by_title(frame: FrameLocator, title: str):
    rows = frame.locator(S.LIST_ROW)
    count = await rows.count()
    target = _normalize_title(title)
    # 一次性读取标题列，避免缺行时逐行等待 30 秒超时。
    title_locator = frame.locator(S.LIST_ROW_TITLE)
    cells = await _batch_inner_texts(title_locator)
    for i, cell in enumerate(cells[:count]):
        cell_n = _normalize_title(cell.split("\n")[0] if cell else "")
        if (
            cell == title
            or cell.startswith(title)
            or title in cell
            or cell_n == target
            or target in cell_n
            or cell_n in target
        ):
            return rows.nth(i)
    if not cells:
        for i in range(count):
            row = rows.nth(i)
            try:
                cell = (await row.locator(S.LIST_ROW_TITLE).inner_text(timeout=1500)).strip()
            except Exception:  # noqa: BLE001
                cell = (await row.inner_text(timeout=1500)).strip()
            cell_n = _normalize_title(cell.split("\n")[0] if cell else "")
            if (
                cell == title
                or cell.startswith(title)
                or title in cell
                or cell_n == target
                or target in cell_n
                or cell_n in target
            ):
                return row
    # 退回 has_text
    escaped = re.escape(title)
    candidate = rows.filter(has_text=re.compile(escaped))
    if await candidate.count() == 0:
        # 再试把全角斜杠替换后再匹配
        alt = title.replace("／", "/").replace("/", "／")
        if alt != title:
            candidate = rows.filter(has_text=re.compile(re.escape(alt)))
        if await candidate.count() == 0:
            raise RuntimeError(f"列表中找不到标题行: {title}")
    return candidate.first
