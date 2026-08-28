"""iframe 工具：内容在 iframe 内，刷新后必须重建定位器。"""

from __future__ import annotations

from playwright.async_api import FrameLocator, Page

import config

# 默认值与 selectors.PRODUCT_IFRAME 对齐；调用方可显式传入。
DEFAULT_PRODUCT_IFRAME = "iframe#hashframe"


def get_frame(page: Page, selector: str | None = None) -> FrameLocator:
    """获取商品内容 iframe，不刷新。"""
    if selector is None:
        try:
            from meituan_lister.pages import selectors as S

            selector = S.PRODUCT_IFRAME or DEFAULT_PRODUCT_IFRAME
        except Exception:  # noqa: BLE001
            selector = DEFAULT_PRODUCT_IFRAME
    return page.frame_locator(selector).first


async def reload_and_get_frame(
    page: Page,
    selector: str | None = None,
    wait_ms: int | None = None,
) -> FrameLocator:
    """刷新页面后重新获取 iframe。

    对应 SKILL：保存/上架/重置后旧定位器失效，必须 reload + 重建。
    """
    await page.reload(wait_until="domcontentloaded")
    await page.wait_for_timeout(
        wait_ms if wait_ms is not None else config.RELOAD_WAIT_MS
    )
    return get_frame(page, selector)
