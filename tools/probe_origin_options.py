"""只读打开产地下拉并探测可见选项，不保存。"""

from __future__ import annotations

import asyncio
import json

from playwright.async_api import async_playwright


async def main() -> None:
    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp("http://127.0.0.1:9222")
        page = next(p for c in browser.contexts for p in c.pages if "yiyao.meituan.com" in (p.url or ""))
        frame = page.frame(name="hashframe")
        if frame is None:
            raise RuntimeError("未找到 hashframe")
        inp = frame.locator("span#row_id_1200000085 input[placeholder='请选择']").first
        print("before", await inp.input_value())
        await inp.click(force=True)
        await page.wait_for_timeout(500)
        data = await frame.evaluate(
            r"""() => {
              const text = (el) => (el.innerText || el.textContent || '').replace(/\s+/g,' ').trim();
              return [...document.querySelectorAll('.roo-popup, [class*="dropdown"]')]
                .filter(el => { const r=el.getBoundingClientRect(); return r.width>0 && r.height>0; })
                .map(el => ({text:text(el), html:el.outerHTML.slice(0,5000)}));
            }"""
        )
        print(json.dumps(data, ensure_ascii=False, indent=2))
    finally:
        await pw.stop()


if __name__ == "__main__":
    asyncio.run(main())
