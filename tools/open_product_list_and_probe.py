"""打开商品列表并深度探测 DOM（只读点击菜单，不点上架）。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "tools" / "probe_output"
OUT_DIR.mkdir(parents=True, exist_ok=True)


async def click_text(page, text: str, exact: bool = True):
    loc = page.locator(f"text={text}")
    count = await loc.count()
    for i in range(min(count, 30)):
        el = loc.nth(i)
        try:
            t = (await el.inner_text()).strip().replace("\n", " ")
            if exact and not (t == text or t.startswith(text)):
                continue
            if await el.is_visible():
                await el.click(timeout=3000)
                return True, f"main:{i}:{t}"
        except Exception:
            continue
    return False, f"not found {text} count={count}"


async def deep_probe(page, out_path: Path) -> dict:
    report = {
        "page": {"title": await page.title(), "url": page.url},
        "frames": [],
    }
    js = r"""
() => {
  const textOf = el => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
  const abs = el => {
    if (!el || el.nodeType !== 1) return '';
    const parts = [];
    let cur = el;
    for (let d = 0; cur && cur.nodeType === 1 && d < 6; d++) {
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
  const attrs = (el, names) => {
    const o = {};
    for (const n of names) {
      const v = el.getAttribute(n);
      if (v) o[n] = v;
    }
    return o;
  };
  const all = [...document.querySelectorAll('body *')];
  const withText = re => all.filter(el => re.test(textOf(el))).slice(0, 40).map(el => ({
    text: textOf(el).slice(0, 60),
    tag: el.tagName.toLowerCase(),
    cls: (typeof el.className === 'string' ? el.className : '').slice(0, 140),
    role: el.getAttribute('role') || '',
    ariaSelected: el.getAttribute('aria-selected') || '',
    ariaChecked: el.getAttribute('aria-checked') || '',
    data: attrs(el, ['data-id','data-product-id','data-spu-id','data-sku-id','data-key','data-row-key','data-testid','data-status']),
    selector: abs(el),
  }));
  const tables = [...document.querySelectorAll('table, .roo-table, .ant-table, [class*="table"], [role="table"]')]
    .slice(0, 15)
    .map(el => {
      const row = el.querySelector('tbody tr, tr, [role="row"]');
      return {
        tag: el.tagName.toLowerCase(),
        cls: (typeof el.className === 'string' ? el.className : '').slice(0, 160),
        id: el.id || '',
        rows: el.querySelectorAll('tr, [role="row"]').length,
        selector: abs(el),
        sampleRowAttrs: row ? attrs(row, ['data-id','data-product-id','data-spu-id','data-sku-id','data-key','data-row-key','id','class']) : {},
        sampleRowHtml: row ? row.outerHTML.slice(0, 800) : '',
        cells: row ? [...row.querySelectorAll('td, th, [role="cell"], [role="gridcell"]')].slice(0, 12).map((c, i) => ({
          i,
          text: textOf(c).slice(0, 100),
          cls: (typeof c.className === 'string' ? c.className : '').slice(0, 120),
          selector: abs(c),
          html: c.outerHTML.slice(0, 300),
        })) : [],
      };
    });
  const buttons = [...document.querySelectorAll('button, a, [role="button"], span, div')]
    .filter(el => {
      const t = textOf(el);
      return /^(编辑|上架|下架|保存|提交|搜索|查询|重置|批量上架|批量下架)$/.test(t)
        || (t.length <= 8 && /(编辑|上架|下架|保存)/.test(t));
    })
    .slice(0, 80)
    .map(el => ({
      text: textOf(el).slice(0, 30),
      tag: el.tagName.toLowerCase(),
      cls: (typeof el.className === 'string' ? el.className : '').slice(0, 140),
      inRow: !!el.closest('tr, [role="row"]'),
      disabled: !!(el.disabled || el.getAttribute('aria-disabled') === 'true'),
      selector: abs(el),
    }));
  return {
    url: location.href,
    title: document.title,
    body: textOf(document.body).slice(0, 1000),
    iframes: [...document.querySelectorAll('iframe')].map(el => ({
      src: el.src || el.getAttribute('src') || '',
      id: el.id || '',
      name: el.name || '',
      cls: (typeof el.className === 'string' ? el.className : '').slice(0, 100),
      selector: abs(el),
    })),
    tabs: withText(/已下架|审核中|审核驳回|全部|出售中|仓库中|售卖中|已上架/),
    down: withText(/已下架/),
    tables,
    buttons,
    inputs: [...document.querySelectorAll('input, textarea')].slice(0, 50).map(el => ({
      type: el.type || '',
      name: el.name || '',
      placeholder: el.placeholder || '',
      aria: el.getAttribute('aria-label') || '',
      cls: (typeof el.className === 'string' ? el.className : '').slice(0, 120),
      selector: abs(el),
    })),
  };
}
"""
    for i, fr in enumerate(page.frames):
        try:
            data = await fr.evaluate(js)
            report["frames"].append(
                {"i": i, "name": fr.name, "url": fr.url, "data": data}
            )
        except Exception as exc:  # noqa: BLE001
            report["frames"].append(
                {"i": i, "name": fr.name, "url": fr.url, "error": str(exc)}
            )
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


async def main() -> None:
    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp("http://127.0.0.1:9222")
        page = None
        for ctx in browser.contexts:
            for p in ctx.pages:
                if "yiyao.meituan.com" in (p.url or ""):
                    page = p
                    break
            if page:
                break
        if page is None:
            raise RuntimeError("未找到 yiyao.meituan.com 页面")

        await page.bring_to_front()
        ok, info = await click_text(page, "商品列表", exact=True)
        print("click 商品列表", ok, info)
        await page.wait_for_timeout(5000)
        print("after click", await page.title(), page.url)

        report = await deep_probe(page, OUT_DIR / "product_list_probe.json")
        print("FRAME_COUNT", len(report["frames"]))
        for fr in report["frames"]:
            if "error" in fr:
                print("FRAME ERR", fr["i"], fr.get("url"), fr["error"])
                continue
            d = fr["data"]
            body = d.get("body") or ""
            if not body and not d.get("tables") and not d.get("tabs"):
                continue
            print(f"\n=== {fr['i']} {fr.get('name')} {d.get('url')} ===")
            print("body", body[:350])
            print("tabs:")
            for t in (d.get("tabs") or [])[:25]:
                print(" ", t)
            print("tables:")
            for t in (d.get("tables") or [])[:8]:
                slim = {k: t[k] for k in t if k not in ("cells", "sampleRowHtml")}
                print(" ", slim)
                print("  cells", t.get("cells"))
                print("  rowHtml", (t.get("sampleRowHtml") or "")[:400])
            print("buttons:")
            for b in (d.get("buttons") or [])[:40]:
                print(" ", b)
            print("down:")
            for t in (d.get("down") or [])[:20]:
                print(" ", t)
    finally:
        await pw.stop()


if __name__ == "__main__":
    asyncio.run(main())
