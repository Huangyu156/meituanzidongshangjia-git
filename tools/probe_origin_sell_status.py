"""只读探测详情页产地类型与上架控件，不保存。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from playwright.async_api import async_playwright

OUT = Path("tools/probe_output/origin_sell_status_live.json")


async def main() -> None:
    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp("http://127.0.0.1:9222")
        page = next(
            p
            for context in browser.contexts
            for p in context.pages
            if "yiyao.meituan.com" in (p.url or "")
        )
        frame = page.frame(name="hashframe")
        if frame is None:
            raise RuntimeError("未找到 hashframe")
        data = await frame.evaluate(
            r"""() => {
              const text = (el) => (el?.innerText || el?.textContent || '').replace(/\s+/g, ' ').trim();
              const byLabel = (name) => {
                const labels = [...document.querySelectorAll('div[class*="_category-attr-list_"] label.control-label')];
                const label = labels.find((el) => text(el) === name);
                const group = label?.closest('.form-group, [class*="_attr-item_"]');
                return group ? {
                  label: text(label),
                  text: text(group),
                  html: group.outerHTML.slice(0, 8000),
                  inputs: [...group.querySelectorAll('input')].map((el) => ({
                    value: el.value, placeholder: el.placeholder, checked: el.checked,
                    type: el.type, className: el.className,
                  })),
                } : null;
              };
              const sell = document.querySelector('#row_id_sellStatus');
              return {
                url: location.href,
                origin: byLabel('产地类型'),
                sellStatus: sell ? {text: text(sell), html: sell.outerHTML.slice(0, 8000)} : null,
                visibleDomestic: [...document.querySelectorAll('*')]
                  .filter((el) => text(el) === '国产' && el.getBoundingClientRect().width > 0)
                  .slice(0, 20).map((el) => ({tag: el.tagName, className: el.className, html: el.outerHTML.slice(0, 1200)})),
              };
            }"""
        )
        OUT.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(data, ensure_ascii=False, indent=2))
    finally:
        await pw.stop()


if __name__ == "__main__":
    asyncio.run(main())
