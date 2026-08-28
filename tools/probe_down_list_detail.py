"""点击「已下架」并提取列表行结构（只读，不点上架）。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "tools" / "probe_output" / "down_list_detail.json"


async def get_product_page(browser):
    for ctx in browser.contexts:
        for p in ctx.pages:
            if "yiyao.meituan.com" in (p.url or "") and "product/list" in (p.url or ""):
                return p
    for ctx in browser.contexts:
        for p in ctx.pages:
            if "yiyao.meituan.com" in (p.url or ""):
                return p
    raise RuntimeError("no yiyao page")


async def main() -> None:
    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp("http://127.0.0.1:9222")
        page = await get_product_page(browser)
        await page.bring_to_front()

        frame = page.frame(name="hashframe")
        if frame is None:
            # fallback by url
            for fr in page.frames:
                if "product/list" in (fr.url or ""):
                    frame = fr
                    break
        if frame is None:
            raise RuntimeError("hashframe not found")

        # 点「已下架」tab
        tab = frame.locator("li.tab-item", has_text="已下架").first
        await tab.wait_for(state="visible", timeout=15000)
        await tab.click()
        await page.wait_for_timeout(3500)

        detail = await frame.evaluate(
            r"""() => {
              const textOf = el => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
              const abs = el => {
                if (!el || el.nodeType !== 1) return '';
                const parts = [];
                let cur = el;
                for (let d = 0; cur && cur.nodeType === 1 && d < 7; d++) {
                  let p = cur.tagName.toLowerCase();
                  if (cur.id) { parts.unshift(p + '#' + cur.id); break; }
                  const cls = (typeof cur.className === 'string' ? cur.className : '')
                    .trim().split(/\s+/).filter(Boolean).slice(0, 3).join('.');
                  if (cls) p += '.' + cls;
                  const parent = cur.parentElement;
                  if (parent) {
                    const sib = [...parent.children].filter(c => c.tagName === cur.tagName);
                    if (sib.length > 1) p += `:nth-of-type(${sib.indexOf(cur) + 1})`;
                  }
                  parts.unshift(p);
                  cur = parent;
                }
                return parts.join(' > ');
              };
              const attrNames = [
                'data-id','data-product-id','data-spu-id','data-sku-id','data-key',
                'data-row-key','data-rowkey','data-testid','id','class','data-record',
                'data-index','data-row-key'
              ];
              const collectAttrs = el => {
                const o = {};
                for (const n of attrNames) {
                  const v = el.getAttribute(n);
                  if (v) o[n] = v.slice(0, 200);
                }
                // also dump all data-*
                for (const a of el.attributes || []) {
                  if (a.name.startsWith('data-') && !o[a.name]) o[a.name] = a.value.slice(0, 200);
                }
                return o;
              };

              const activeTab = document.querySelector('li.tab-item.active');
              const tabs = [...document.querySelectorAll('ul.roo-tabs-nav > li.tab-item')].map(el => ({
                text: textOf(el),
                cls: el.className,
                active: el.classList.contains('active'),
                selector: abs(el),
              }));

              const table = document.querySelector('.roo-tableNew-body table, table.roo-tableNew, .roo-tableNew-container table');
              const bodyRows = [...document.querySelectorAll('tbody.roo-tableNew-tbody > tr.roo-tableNew-row, tbody.roo-tableNew-tbody > tr')]
                .filter(tr => !tr.className.includes('measure') && textOf(tr).length > 0)
                .slice(0, 8);

              const rows = bodyRows.map((tr, idx) => {
                const cells = [...tr.querySelectorAll('td')].map((td, i) => ({
                  i,
                  text: textOf(td).slice(0, 120),
                  cls: td.className,
                  selector: abs(td),
                  html: td.outerHTML.slice(0, 400),
                  attrs: collectAttrs(td),
                  childAttrs: [...td.querySelectorAll('[data-id],[data-spu-id],[data-product-id],[data-sku-id],[id]')].slice(0,5).map(el => ({
                    tag: el.tagName.toLowerCase(),
                    text: textOf(el).slice(0, 40),
                    attrs: collectAttrs(el),
                    selector: abs(el),
                  })),
                }));
                const ops = [...tr.querySelectorAll('div, button, a, span')]
                  .filter(el => /^(编辑|上架|下架|删除|更多)$/.test(textOf(el)))
                  .map(el => ({
                    text: textOf(el),
                    tag: el.tagName.toLowerCase(),
                    cls: el.className,
                    selector: abs(el),
                    parentCls: el.parentElement ? el.parentElement.className : '',
                  }));
                // title candidates
                const titleCandidates = [...tr.querySelectorAll('div, span, a')]
                  .map(el => ({text: textOf(el), cls: el.className, selector: abs(el)}))
                  .filter(x => x.text && x.text.length >= 4 && x.text.length <= 60)
                  .slice(0, 12);
                return {
                  idx,
                  rowCls: tr.className,
                  rowAttrs: collectAttrs(tr),
                  rowSelector: abs(tr),
                  rowText: textOf(tr).slice(0, 200),
                  cells,
                  ops,
                  titleCandidates,
                };
              });

              // batch toolbar buttons (must NOT be used as row uplist)
              const batch = [...document.querySelectorAll('button, a, div, span')]
                .filter(el => /^(上架|下架|批量上架|批量下架)$/.test(textOf(el)))
                .slice(0, 20)
                .map(el => ({
                  text: textOf(el),
                  cls: el.className,
                  inRow: !!el.closest('tr'),
                  selector: abs(el),
                }));

              return {
                url: location.href,
                activeTab: activeTab ? {text: textOf(activeTab), cls: activeTab.className, selector: abs(activeTab)} : null,
                tabs,
                tableSelector: table ? abs(table) : null,
                listContainerCandidates: [
                  abs(document.querySelector('div._tableList_5gjp6_5')),
                  abs(document.querySelector('div._content-product-list_c0j0x_106')),
                  abs(document.querySelector('div.roo-tableNew-wrapper')),
                  abs(document.querySelector('div.crud-table')),
                ].filter(Boolean),
                rows,
                batch,
                bodySample: textOf(document.body).slice(0, 500),
              };
            }"""
        )

        OUT.write_text(json.dumps(detail, ensure_ascii=False, indent=2), encoding="utf-8")
        print("activeTab", detail.get("activeTab"))
        print("tabs", detail.get("tabs"))
        print("listContainers", detail.get("listContainerCandidates"))
        print("tableSelector", detail.get("tableSelector"))
        print("batch", detail.get("batch"))
        print("rows", len(detail.get("rows") or []))
        for r in (detail.get("rows") or [])[:3]:
            print("\nROW", r["idx"], "attrs", r["rowAttrs"], "cls", r["rowCls"])
            print(" text", r["rowText"][:160])
            print(" ops", r["ops"])
            print(" titles", r["titleCandidates"][:8])
            for c in r["cells"][:10]:
                print("  cell", c["i"], c["text"][:80])
                if c["childAttrs"]:
                    print("   childAttrs", c["childAttrs"])
    finally:
        await pw.stop()


if __name__ == "__main__":
    asyncio.run(main())
