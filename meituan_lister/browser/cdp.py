"""CDP 附着已登录 Chrome，定位商家后台标签页。"""

from __future__ import annotations

from typing import Optional, Tuple
from urllib.parse import urlparse

from playwright.async_api import Browser, Page, Playwright, async_playwright


async def attach_browser(
    endpoint: str = "http://127.0.0.1:9222",
) -> Tuple[Playwright, Browser]:
    """连接到已启动调试端口的 Chrome。

    调用方负责在结束时关闭 Playwright 驱动（browser 一般不 close，以免关掉用户 Chrome）。
    """
    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp(endpoint)
    except Exception as exc:  # noqa: BLE001 - 给用户可读错误
        await pw.stop()
        raise RuntimeError(
            f"无法连接 CDP `{endpoint}`。请先用 --remote-debugging-port 启动 Chrome，"
            f"并确认端口正确。原始错误: {exc}"
        ) from exc
    return pw, browser


async def find_merchant_page(
    browser: Browser,
    keyword: str = "美团",
) -> Page:
    """在已有上下文中查找标题包含关键字的标签页。"""
    pages: list[Page] = []
    for context in browser.contexts:
        pages.extend(context.pages)

    if not pages:
        raise RuntimeError("Chrome 中没有打开的标签页。请先打开美团商家后台。")

    # 只接受标题命中且域名属于美团的页面，避免标题可伪造导致误附着。
    for page in pages:
        title = ""
        try:
            title = await page.title()
        except Exception:  # noqa: BLE001
            continue
        host = (urlparse(page.url or "").hostname or "").lower()
        if keyword and keyword in title and _is_meituan_host(host):
            await page.bring_to_front()
            return page

    # 其次：严格按美团域名匹配，不能因为只有一个标签页而误选无关页面。
    for page in pages:
        host = (urlparse(page.url or "").hostname or "").lower()
        if _is_meituan_host(host):
            await page.bring_to_front()
            return page

    titles: list[str] = []
    for page in pages:
        try:
            titles.append(await page.title())
        except Exception:  # noqa: BLE001
            titles.append(page.url)
    raise RuntimeError(
        "未找到商家后台标签页。请打开美团买药/商家后台后再运行。\n"
        f"当前标签: {titles}"
    )


def _is_meituan_host(host: str) -> bool:
    """只接受美团受控域名，避免误附着任意单标签页。"""
    return host == "meituan.com" or host.endswith(".meituan.com") or host.endswith(".meituan.net")


async def optional_page_by_url_contains(
    browser: Browser, fragment: str
) -> Optional[Page]:
    """按 URL 片段查找页面，找不到返回 None。"""
    for context in browser.contexts:
        for page in context.pages:
            if fragment in (page.url or ""):
                return page
    return None
