"""列表页：扫描当前可见行、点编辑/行级上架。"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import List
from urllib.parse import parse_qs, urlparse

from playwright.async_api import FrameLocator, Page

from meituan_lister.browser.frames import get_frame, reload_and_get_frame
from meituan_lister.domain.models import ListRow, PageInfo
from meituan_lister.domain.rules import ProductStatus
from meituan_lister.pages import selectors as S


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
        text = (
            await root.locator(S.PAGINATION_CURRENT_PAGE).first.inner_text()
        ).strip()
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

    if current is None:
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


async def click_next_page(page: Page, before: PageInfo) -> PageInfo:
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
                if more_pages_expected:
                    return await goto_list_page_num(
                        page, max(1, int(before.current or 1) + 1)
                    )
                raise
        except PaginationStalledError:
            raise
        except Exception:
            if more_pages_expected:
                return await goto_list_page_num(
                    page, max(1, int(before.current or 1) + 1)
                )
            raise RuntimeError("下一页不可用") from None

    if more_pages_expected:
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
    if current == page_num:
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


async def row_key_present(page: Page, row_key: str) -> bool:
    """当前可见列表是否包含指定主键（属性选择器直达，不整表文本扫描）。"""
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

    if key and await row_key_present(page, key):
        return

    info = await goto_list_page_num(page, 1)
    visited = 0
    max_pages = info.total if info.total and info.total > 0 else 50
    while visited < max_pages:
        visited += 1
        if key and await row_key_present(page, key):
            return
        if title:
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
    if "已下架" in text:
        return ProductStatus.DOWN
    if "审核驳回" in text:
        return ProductStatus.REJECTED
    if "审核中" in text:
        return ProductStatus.IN_REVIEW
    return ProductStatus.UNKNOWN


async def _read_row_key(row) -> str:
    """从配置的稳定属性读取行主键，读不到则返回空串。"""
    for attr in S.ROW_KEY_ATTRIBUTES:
        try:
            value = await row.get_attribute(attr)
        except Exception:  # noqa: BLE001
            value = None
        if value and str(value).strip():
            return str(value).strip()
    return ""


def _is_down_list_url(url: str) -> bool:
    """仅在列表 URL 明确携带 ``status=2`` 时确认已下架。"""
    parsed = urlparse(url or "")
    if "product/list/single" not in parsed.fragment:
        return False
    query = parsed.fragment.split("?", 1)[1] if "?" in parsed.fragment else parsed.query
    return "2" in parse_qs(query).get("status", [])


async def detect_access_state(page: Page) -> str:
    """识别当前页面是否需要人工登录或完成安全验证。

    仅对明确可见的页面文案作判断；未命中时返回 ``ready``，仍须由列表上下文
    校验确认业务页面，避免把未知页面误判为已登录。
    """
    probes = (
        # 登录态判定优先：登录页的「账号登录/验证码登录」是登录方式 Tab，
        # 不是人机验证，必须先识别为 login_required，否则切号流程会误判。
        ("login_required", "账号登录"),
        ("login_required", "扫码登录"),
        ("login_required", "输入账号"),
        ("login_required", "请登录"),
        ("login_required", "登录后"),
        # 真正的人机验证/滑块判定：用不会与登录 Tab 名混淆的精确词。
        ("verification_required", "滑动验证"),
        ("verification_required", "安全验证"),
        ("verification_required", "人机验证"),
        ("verification_required", "图形验证码"),
        ("verification_required", "短信验证码"),
        ("verification_required", "输入验证码"),
        ("verification_required", "扫码验证"),
    )
    # 登录与安全验证通常由外层页面承载；仅检查主页面可避免业务 iframe
    # 尚未创建时把探测本身变成启动失败。
    for state, text in probes:
        try:
            locator = page.get_by_text(text, exact=False).first
            if await locator.count() > 0 and await locator.is_visible():
                return state
        except Exception:  # noqa: BLE001
            continue
    return "ready"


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
    await assert_down_list_ready(page)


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
    """账号退出登录：点击右上角账号区 → 弹出菜单 → 点「退出」。

    2026-08-31 实测 DOM：账号区 div.acctinfo-container-wrapper，
    弹出 div.acctinfo-dropmenu-container，登出项 li.btn-logout。
    任何一步定位失败返回 False（不强行跳登出 URL），由调用方关闭 Chrome 兜底。
    """
    menu_openers = (
        "div.acctinfo-container-wrapper, "
        "div.acctinfo-container, "
        "IMG.ai-avatar"
    )
    logout_items = (
        "li.btn-logout, "
        "li:has-text('退出登录'), li:has-text('退出'), "
        "div[class*='logout']:has-text('退出'), "
        "a:has-text('退出登录')"
    )

    # 打开菜单：账号区点击是「开/关」切换，无法预知当前状态。
    # 采用「点击 + 轮询确认」：若点击把已开的菜单关了，下一轮点击会重新打开，
    # 最多 4 轮覆盖所有 toggle 组合；每轮点击后轮询确认菜单真正可见。
    # 登录后页面渲染可能未稳定（React 事件未绑定），4 轮仍失败时刷新页面重试。
    menu_visible = False
    for phase in range(2):
        for attempt in range(4):
            try:
                opener = page.locator(menu_openers).first
                if await opener.count() == 0 or not await opener.is_visible(timeout=2000):
                    await page.wait_for_timeout(800)
                    continue
                # 点击可能被正在加载/重绘的页面拦截；重试轮用 force 点击兜底。
                if attempt == 0:
                    await opener.click(timeout=3000)
                else:
                    await opener.click(timeout=3000, force=True)
                # 轮询确认菜单出现（弹出动画期间 is_visible 可能短暂为 False）
                menu_visible = False
                for _ in range(6):
                    await page.wait_for_timeout(500)
                    try:
                        menu_container = page.locator("div.acctinfo-dropmenu-container").first
                        if await menu_container.count() > 0 and await menu_container.is_visible(timeout=300):
                            menu_visible = True
                            break
                    except Exception:  # noqa: BLE001
                        continue
                if menu_visible:
                    break
                await page.wait_for_timeout(800)
            except Exception:  # noqa: BLE001 - 导航/重绘导致点击异常，重试
                await page.wait_for_timeout(1200)
        if menu_visible:
            break
        if phase == 0:
            # 登录跳转后 React 事件可能未绑定：刷新页面等稳定后重试。
            try:
                await page.reload(wait_until="domcontentloaded")
                await page.wait_for_timeout(4000)
            except Exception:  # noqa: BLE001
                pass

    if menu_visible:
        # 菜单已确认打开，定位登出项。
        try:
            logout_item = page.locator(logout_items).first
            if await logout_item.count() > 0 and await logout_item.is_visible(timeout=2000):
                try:
                    # 菜单弹出有动画，元素可能短暂不稳定；加长超时让 Playwright 等到可点。
                    await logout_item.click(timeout=8000)
                    await page.wait_for_timeout(1500)
                except Exception:  # noqa: BLE001
                    pass
        except Exception:  # noqa: BLE001
            pass

    # 登出兜底：清掉美团域 cookie 并跳转登录页，保证切号一定干净。
    # UI 登出成功后页面已跳转登录页，兜底无需再执行；任何路径失败都强制清理。
    try:
        state_after = await detect_access_state(page)
        if state_after != "login_required":
            await page.context.clear_cookies()
            await page.goto(
                "https://waimaie.meituan.com/new_fe/login_gw#/login",
                wait_until="domcontentloaded",
            )
            await page.wait_for_timeout(2000)
            state_after = await detect_access_state(page)
    except Exception:  # noqa: BLE001
        pass
    return state_after == "login_required"

    # 确认弹窗（如有）点「确定/退出」；没有弹窗也视为已退出。
    confirm_selectors = (
        "div[role='dialog'] button:has-text('确定'), "
        "div[role='dialog'] button:has-text('退出'), "
        "div[class*='modal'] button:has-text('确定'), "
        "button:has-text('确认退出')"
    )
    try:
        confirm = page.locator(confirm_selectors).first
        if await confirm.count() > 0 and await confirm.is_visible(timeout=1200):
            await confirm.click(timeout=2000)
            await page.wait_for_timeout(1500)
    except Exception:  # noqa: BLE001
        pass
    return True


async def scan_visible_rows(page: Page) -> List[ListRow]:
    """读取当前分页已渲染的可见商品行。"""
    frame = get_frame(page)
    rows = frame.locator(S.LIST_ROW)
    count = await rows.count()
    result: list[ListRow] = []

    for i in range(count):
        row = rows.nth(i)
        if not await row.is_visible():
            continue
        # 标题：优先专用选择器，失败则取商品信息列文本首段
        title = ""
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

        result.append(
            ListRow(
                title=title,
                status=status,
                has_row_uplist=has_uplist,
                index=i,
                raw_status_text=status_text,
                row_key=row_key,
                down_reasons=down_reasons,
            )
        )
    return result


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


async def verify_absent(
    page: Page,
    title: str = "",
    row_key: str = "",
) -> bool:
    """刷新后确认该商品不在当前列表中（上架完成判据）。"""
    await reload_and_get_frame(page)
    # 回到已下架上下文，避免刷新后落到全部商品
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


async def confirm_row_after_save(
    page: Page,
    row_key: str,
    *,
    timeout_ms: int = 12000,
) -> RowConfirmation | None:
    """刷新后按 row_key 轻量轮询确认商品是否仍在已下架列表。

    返回 ``None`` 表示目标行已消失；存在时仅读取该行状态和行级上架能力，
    不扫描或解析当前页其他商品。
    """
    key = (row_key or "").strip()
    if not key:
        raise ValueError("confirm_row_after_save 需要 row_key")
    await reload_and_get_frame(page)
    await ensure_down_list(page)
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        frame = get_frame(page)
        try:
            row = await _row_by_key(frame, key)
        except RuntimeError:
            return None

        status_text = ""
        try:
            status_text = (
                await row.locator(S.LIST_ROW_STATUS).first.inner_text()
            ).strip()
        except Exception:  # noqa: BLE001
            status_text = await row.inner_text()
        status = _parse_status(status_text)
        has_row_uplist = False
        try:
            button = row.locator(S.ROW_UPLIST_BUTTON).first
            has_row_uplist = await button.count() > 0 and await button.is_visible()
        except Exception:  # noqa: BLE001
            pass
        confirmation = RowConfirmation(key, status, has_row_uplist)
        if time.monotonic() >= deadline:
            return confirmation
        # 保存后的异步列表刷新可能短暂保留旧行；只轮询目标 row_key。
        await page.wait_for_timeout(250)
        if not await row_key_present(page, key):
            return None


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
    raise RuntimeError(f"列表中找不到主键行: {key}")


def _escape_css_string(value: str) -> str:
    """将属性字符串编码为 CSS 十六进制转义，避免主键破坏选择器。"""
    return "".join(f"\\{ord(char):x} " for char in value)


async def _row_by_title(frame: FrameLocator, title: str):
    rows = frame.locator(S.LIST_ROW)
    count = await rows.count()
    target = _normalize_title(title)
    # 先精确/归一化找
    for i in range(count):
        row = rows.nth(i)
        try:
            cell = (await row.locator(S.LIST_ROW_TITLE).inner_text()).strip()
        except Exception:  # noqa: BLE001
            cell = (await row.inner_text()).strip()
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
