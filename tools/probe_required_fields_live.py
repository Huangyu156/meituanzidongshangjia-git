"""只读探测当前商品详情页的品牌和指定文本字段。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from playwright.async_api import async_playwright

OUT = Path("tools/probe_output/required_fields_live.json")
TARGETS = ("品牌", "产品名称", "批准文号", "生产企业", "使用方法", "用法用量", "有效期", "贮藏", "产品储存条件")


async def main() -> None:
    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp("http://127.0.0.1:9222")
        page = next(
            (
                p
                for context in browser.contexts
                for p in context.pages
                if "yiyao.meituan.com" in (p.url or "")
            ),
            None,
        )
        if page is None:
            raise RuntimeError("未找到美团买药页面")
        frame = page.frame(name="hashframe")
        if frame is None:
            raise RuntimeError("未找到 hashframe")

        result = await frame.evaluate(
            r"""(targets) => {
              const textOf = (el) => (el && (el.innerText || el.textContent) || '')
                .replace(/\s+/g, ' ').trim();
              const items = [];
              const labels = [...document.querySelectorAll(
                'div[class*="_category-attr-list_"] label.control-label, '
                + 'div[class*="_category-attr-list_"] [class*="label"]'
              )];
              for (const label of labels) {
                const labelText = textOf(label);
                if (!targets.some((target) => labelText.includes(target))) continue;
                const group = label.closest('.form-group, [class*="_attr-item_"]');
                if (!group) continue;
                const controls = [...group.querySelectorAll(
                  'input, textarea, select, button, [role="combobox"], '
                  + '.roo-select, .roo-cascader, .roo-dropdown, [class*="selector"]'
                )].map((el) => ({
                  tag: el.tagName.toLowerCase(),
                  type: el.getAttribute('type') || '',
                  value: 'value' in el ? el.value : '',
                  placeholder: el.getAttribute('placeholder') || '',
                  role: el.getAttribute('role') || '',
                  className: typeof el.className === 'string' ? el.className : '',
                  text: textOf(el),
                  disabled: !!el.disabled,
                  readonly: !!el.readOnly,
                  html: el.outerHTML.slice(0, 1600),
                }));
                items.push({
                  label: labelText,
                  groupText: textOf(group),
                  groupClass: typeof group.className === 'string' ? group.className : '',
                  controls,
                  html: group.outerHTML.slice(0, 6000),
                });
              }
              const visiblePopups = [...document.querySelectorAll('.roo-popup, [class*="dropdown"]')]
                .filter((el) => {
                  const rect = el.getBoundingClientRect();
                  return rect.width > 0 && rect.height > 0;
                })
                .map((el) => ({text: textOf(el).slice(0, 1000), html: el.outerHTML.slice(0, 3000)}));
              return {url: location.href, items, visiblePopups};
            }""",
            list(TARGETS),
        )
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已写入 {OUT}，字段数={len(result['items'])}")
        for item in result["items"]:
            print(item["label"], "|", item["groupText"][:120])
            for control in item["controls"]:
                print(" ", control["tag"], control["value"], control["placeholder"], control["text"][:80])
    finally:
        await pw.stop()


if __name__ == "__main__":
    asyncio.run(main())
