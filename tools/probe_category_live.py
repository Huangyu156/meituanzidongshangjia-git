"""只读探测编辑页类目级联 DOM（不点保存/上架）。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from playwright.async_api import async_playwright

OUT = Path("tools/probe_output/category_live_probe.json")

JS_INSPECT = r"""() => {
  const textOf = el => (el.innerText || el.textContent || '').replace(/\s+/g,' ').trim();
  const info = {};
  const cat = document.querySelector('div#row_id_category, div[class*="_product-category_"]');
  info.cat_html_snip = cat ? cat.outerHTML.slice(0, 1500) : null;
  const input = document.querySelector(
    'div#row_id_category input.roo-input, div[class*="_product-category_"] input.roo-input, div[class*="_pure-cascader_"] input.roo-input'
  );
  if (input) {
    const r = input.getBoundingClientRect();
    info.input = {
      value: input.value,
      placeholder: input.placeholder,
      disabled: input.disabled,
      className: input.className,
      rect: {x: r.x, y: r.y, w: r.width, h: r.height},
      visible: !!(r.width && r.height),
    };
  } else {
    info.input = null;
  }
  info.loadings = [...document.querySelectorAll('span.roo-loading, div.backdrop')].slice(0, 12).map(el => {
    const r = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    return {
      tag: el.tagName,
      className: String(el.className).slice(0, 120),
      text: textOf(el).slice(0, 40),
      display: st.display,
      visibility: st.visibility,
      opacity: st.opacity,
      w: r.width,
      h: r.height,
      html: el.outerHTML.slice(0, 220),
    };
  });
  const drops = [...document.querySelectorAll(
    "div[class*='_category-cascader-dropdown-container_'], div.roo-popup, div.roo-dropdown-menu-cascader, div.roo-cascader, div[class*='cascader-dropdown']"
  )];
  info.dropdowns = drops.map(d => {
    const r = d.getBoundingClientRect();
    const st = getComputedStyle(d);
    return {
      className: String(d.className).slice(0, 160),
      display: st.display,
      visibility: st.visibility,
      opacity: st.opacity,
      w: r.width,
      h: r.height,
      text: textOf(d).slice(0, 240),
      html: d.outerHTML.slice(0, 600),
    };
  });
  info.cascader_texts = [...document.querySelectorAll('div.cascader-text, a.roo-cascader-option-item')].slice(0, 50).map(el => {
    const r = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    return {
      text: textOf(el).slice(0, 80),
      tag: el.tagName,
      className: String(el.className).slice(0, 120),
      display: st.display,
      visibility: st.visibility,
      opacity: st.opacity,
      w: r.width,
      h: r.height,
      title: el.getAttribute('title'),
    };
  });
  return info;
}"""

JS_DEEP = r"""() => {
  const textOf = el => (el.innerText || el.textContent || '').replace(/\s+/g,' ').trim();
  const opts = [...document.querySelectorAll('a.roo-cascader-option-item, div.cascader-text, li.roo-cascader-menu-item, div.roo-cascader-menu-item')].map(el => {
    const rr = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    let p = el;
    const path = [];
    for (let i = 0; i < 7 && p; i++) {
      path.push(p.tagName + '.' + String(p.className).slice(0, 50));
      p = p.parentElement;
    }
    return {
      text: textOf(el).slice(0, 80),
      w: rr.width,
      h: rr.height,
      x: rr.x,
      y: rr.y,
      display: st.display,
      visibility: st.visibility,
      opacity: st.opacity,
      pointerEvents: st.pointerEvents,
      path,
    };
  });
  const menus = [...document.querySelectorAll('ul.roo-cascader-menu, div.roo-cascader-menus, div[class*="cascader"]')].map(el => {
    const rr = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    return {
      className: String(el.className).slice(0, 140),
      w: rr.width,
      h: rr.height,
      display: st.display,
      visibility: st.visibility,
      text: textOf(el).slice(0, 200),
    };
  });
  return {opts: opts.slice(0, 80), menus: menus.slice(0, 30)};
}"""


async def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    pw = await async_playwright().start()
    browser = await pw.chromium.connect_over_cdp("http://127.0.0.1:9222")

    page = None
    for ctx in browser.contexts:
        for p in ctx.pages:
            if "product/detail" in p.url or "/edit" in p.url:
                page = p
                break
        if page:
            break
    if page is None:
        for ctx in browser.contexts:
            for p in ctx.pages:
                if "yiyao.meituan.com" in p.url and "product" in p.url:
                    page = p
                    break
            if page:
                break
    if page is None:
        raise RuntimeError("找不到商家后台页面")

    await page.bring_to_front()
    print("PAGE", await page.title(), page.url)

    frame = page.frame(name="hashframe")
    if frame is None:
        for f in page.frames:
            if "yiyao.meituan.com/page/" in (f.url or ""):
                frame = f
                break
    if frame is None:
        raise RuntimeError("找不到 hashframe")
    print("FRAME", frame.url)

    data: dict = {"page_url": page.url, "frame_url": frame.url}
    data["before_open"] = await frame.evaluate(JS_INSPECT)

    # 打开下拉
    await frame.evaluate(
        """() => {
      const el = document.querySelector('div#row_id_category input.roo-input, div[class*="_product-category_"] input.roo-input');
      if (!el) return false;
      el.scrollIntoView({block:'center'});
      el.focus();
      ['mousedown','mouseup','click','focus'].forEach(type => {
        el.dispatchEvent(new MouseEvent(type, {bubbles:true, cancelable:true, view:window}));
      });
      return true;
    }"""
    )
    await asyncio.sleep(1.0)
    data["after_click_open_frame"] = await frame.evaluate(JS_INSPECT)
    data["after_click_open_page"] = await page.evaluate(JS_INSPECT)

    # Playwright 输入搜索词
    loc = page.frame_locator("iframe#hashframe").locator(
        "div#row_id_category input.roo-input, div[class*='_product-category_'] input.roo-input"
    ).first
    try:
        await loc.click(force=True, timeout=8000)
        await loc.fill("")
        await loc.type("日用百货", delay=40)
        await asyncio.sleep(1.5)
        data["after_type_pw_frame"] = await frame.evaluate(JS_INSPECT)
        data["after_type_pw_page"] = await page.evaluate(JS_INSPECT)
        data["deep_frame"] = await frame.evaluate(JS_DEEP)
        data["deep_page"] = await page.evaluate(JS_DEEP)
    except Exception as exc:  # noqa: BLE001
        data["type_pw_error"] = str(exc)
        data["deep_frame"] = await frame.evaluate(JS_DEEP)
        data["deep_page"] = await page.evaluate(JS_DEEP)

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print("wrote", OUT)

    for key in [
        "before_open",
        "after_click_open_frame",
        "after_type_pw_frame",
        "after_type_pw_page",
    ]:
        block = data.get(key) or {}
        print("\n##", key)
        print("input", block.get("input"))
        drops = block.get("dropdowns") or []
        print(
            "dropdowns",
            len(drops),
            [(d.get("w"), d.get("h"), (d.get("text") or "")[:80]) for d in drops[:6]],
        )
        texts = block.get("cascader_texts") or []
        print("cascader_texts", texts[:10])
        print("loadings", block.get("loadings"))

    print("\n## deep_frame opts with size or 日用")
    for o in (data.get("deep_frame") or {}).get("opts") or []:
        if o.get("w", 0) > 0 or "日用" in (o.get("text") or "") or "生活" in (o.get("text") or ""):
            print(o)

    print("\n## deep_page opts with size or 日用")
    for o in (data.get("deep_page") or {}).get("opts") or []:
        if o.get("w", 0) > 0 or "日用" in (o.get("text") or "") or "生活" in (o.get("text") or ""):
            print(o)

    print("\n## menus frame")
    for m in (data.get("deep_frame") or {}).get("menus") or []:
        if m.get("w", 0) > 0:
            print(m)
    print("\n## menus page")
    for m in (data.get("deep_page") or {}).get("menus") or []:
        if m.get("w", 0) > 0:
            print(m)

    await pw.stop()


if __name__ == "__main__":
    asyncio.run(main())
