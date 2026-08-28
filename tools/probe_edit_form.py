"""只读打开一个已下架商品的编辑页，提取表单选择器。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from playwright.async_api import async_playwright

OUT = Path("tools/probe_output/edit_form_detail.json")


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
        assert page is not None
        await page.bring_to_front()
        frame = page.frame(name="hashframe")
        if frame is None:
            raise RuntimeError("no hashframe")

        # 确保在已下架
        tab = frame.locator("li.tab-item", has_text="已下架").first
        if await tab.count():
            await tab.click()
            await page.wait_for_timeout(2000)

        # 优先点带「上架」的行的编辑；否则任意编辑
        rows = frame.locator("tbody.roo-tableNew-tbody > tr.roo-tableNew-row")
        count = await rows.count()
        target = None
        for i in range(count):
            row = rows.nth(i)
            text = await row.inner_text()
            ops = row.locator("div[class*='_opreation'] div[class*='_item_']")
            op_texts = []
            n = await ops.count()
            for j in range(n):
                op_texts.append((await ops.nth(j).inner_text()).strip())
            if "上架" in op_texts and "编辑" in op_texts:
                target = row
                break
        if target is None and count:
            target = rows.nth(0)
        if target is None:
            raise RuntimeError("no rows")

        edit_btn = target.locator("div[class*='_opreation'] div[class*='_item_']", has_text="编辑").first
        await edit_btn.click()
        await page.wait_for_timeout(5000)

        # 编辑可能在同 hashframe 内跳转，也可能新开
        report = {"pages": []}
        for p in [page] + [x for ctx in browser.contexts for x in ctx.pages]:
            try:
                title = await p.title()
            except Exception:
                continue
            report["pages"].append({"title": title, "url": p.url})

        # 在当前 page 的所有 frame 探测表单
        frames_out = []
        for fr in page.frames:
            try:
                data = await fr.evaluate(
                    r"""() => {
                      const textOf = el => (el.innerText || el.textContent || '').replace(/\s+/g,' ').trim();
                      const abs = el => {
                        if (!el || el.nodeType !== 1) return '';
                        const parts = [];
                        let cur = el;
                        for (let d=0; cur && cur.nodeType===1 && d<6; d++) {
                          let p = cur.tagName.toLowerCase();
                          if (cur.id) { parts.unshift(p+'#'+cur.id); break; }
                          const cls = (typeof cur.className==='string'?cur.className:'').trim().split(/\s+/).filter(Boolean).slice(0,3).join('.');
                          if (cls) p += '.'+cls;
                          parts.unshift(p); cur = cur.parentElement;
                        }
                        return parts.join(' > ');
                      };
                      const body = textOf(document.body);
                      if (!body || body.length < 20) return null;
                      const labels = [...document.querySelectorAll('label, .roo-form-item-label, [class*="label"], .ant-form-item-label')]
                        .map(el => ({text: textOf(el).slice(0,40), cls: (el.className||'').toString().slice(0,120), selector: abs(el), required: /(\*|必填)/.test(textOf(el))}))
                        .filter(x => x.text && x.text.length <= 20)
                        .slice(0, 100);
                      const controls = [...document.querySelectorAll('input, textarea, select, button, [role="button"], [role="combobox"], .roo-select, .roo-input')]
                        .slice(0, 150)
                        .map(el => ({
                          tag: el.tagName.toLowerCase(),
                          type: el.getAttribute('type')||'',
                          name: el.getAttribute('name')||'',
                          placeholder: el.getAttribute('placeholder')||'',
                          aria: el.getAttribute('aria-label')||'',
                          text: textOf(el).slice(0,40),
                          cls: (typeof el.className==='string'?el.className:'').slice(0,140),
                          selector: abs(el),
                        }));
                      const interesting = controls.filter(c =>
                        /保存|提交|类目|搜索|产地|配送|品牌|UPC|条码|包装|取消|确定/.test(
                          `${c.text} ${c.placeholder} ${c.name} ${c.aria} ${c.cls}`
                        )
                      );
                      const errors = [...document.querySelectorAll('[class*="error"], [class*="explain"], .roo-form-item-explain')]
                        .map(el => ({text: textOf(el).slice(0,80), cls:(el.className||'').toString().slice(0,120), selector: abs(el)}))
                        .filter(x => x.text)
                        .slice(0, 40);
                      return {
                        url: location.href,
                        title: document.title,
                        body: body.slice(0, 800),
                        labels,
                        interesting,
                        controls: controls.slice(0, 80),
                        errors,
                      };
                    }"""
                )
                if data:
                    frames_out.append({"name": fr.name, "url": fr.url, "data": data})
            except Exception as exc:  # noqa: BLE001
                frames_out.append({"name": fr.name, "url": fr.url, "error": str(exc)})

        report["frames"] = frames_out
        OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print("pages", report["pages"])
        for fr in frames_out:
            d = fr.get("data")
            if not d:
                print("frame err", fr.get("name"), fr.get("error"))
                continue
            print("\nFRAME", fr.get("name"), d.get("url"))
            print("body", (d.get("body") or "")[:300])
            print("labels:")
            for x in (d.get("labels") or [])[:40]:
                print(" ", x)
            print("interesting controls:")
            for x in (d.get("interesting") or [])[:50]:
                print(" ", x)
            print("errors:")
            for x in (d.get("errors") or [])[:20]:
                print(" ", x)
    finally:
        await pw.stop()


if __name__ == "__main__":
    asyncio.run(main())
