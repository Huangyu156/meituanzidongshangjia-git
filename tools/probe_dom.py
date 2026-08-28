"""附着 CDP，从当前美团商家页提取候选选择器（只读，不点击）。

用法：
  1. 用 start_chrome_debug.bat 打开专用 Chrome 并登录
  2. 手动进入「商品管理 → 已下架」列表
  3. python tools/probe_dom.py
  4. 如需再采编辑页，先手动点进一个商品编辑页，再：
     python tools/probe_dom.py --mode edit
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from playwright.async_api import Frame, Page, async_playwright

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402


async def _frames(page: Page) -> list[tuple[str, Frame]]:
    out: list[tuple[str, Frame]] = [("main", page.main_frame)]
    for i, fr in enumerate(page.frames):
        if fr == page.main_frame:
            continue
        name = fr.name or f"frame-{i}"
        url = fr.url or ""
        out.append((f"{name}|{url[:120]}", fr))
    return out


async def _collect_list_signals(frame: Frame) -> dict:
    return await frame.evaluate(
        """() => {
          const abs = (el) => {
            if (!el || el.nodeType !== 1) return '';
            const parts = [];
            let cur = el;
            for (let depth = 0; cur && cur.nodeType === 1 && depth < 6; depth++) {
              let part = cur.tagName.toLowerCase();
              if (cur.id) {
                part += '#' + cur.id;
                parts.unshift(part);
                break;
              }
              const cls = (cur.className && typeof cur.className === 'string')
                ? cur.className.trim().split(/\\s+/).filter(Boolean).slice(0, 3).join('.')
                : '';
              if (cls) part += '.' + cls;
              const parent = cur.parentElement;
              if (parent) {
                const siblings = Array.from(parent.children).filter(c => c.tagName === cur.tagName);
                if (siblings.length > 1) {
                  part += `:nth-of-type(${siblings.indexOf(cur) + 1})`;
                }
              }
              parts.unshift(part);
              cur = parent;
            }
            return parts.join(' > ');
          };

          const textOf = (el) => (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
          const attrs = (el, names) => {
            const o = {};
            for (const n of names) {
              const v = el.getAttribute(n);
              if (v) o[n] = v;
            }
            return o;
          };

          const all = Array.from(document.querySelectorAll('body *'));
          const withText = (re) => all.filter(el => re.test(textOf(el))).slice(0, 30).map(el => ({
            tag: el.tagName.toLowerCase(),
            text: textOf(el).slice(0, 80),
            role: el.getAttribute('role') || '',
            className: (typeof el.className === 'string' ? el.className : '').slice(0, 120),
            id: el.id || '',
            href: el.getAttribute('href') || '',
            data: attrs(el, ['data-id','data-product-id','data-spu-id','data-sku-id','data-key','data-row-key','data-testid','aria-selected','aria-checked']),
            selector: abs(el),
          }));

          const tables = Array.from(document.querySelectorAll('table, [role="table"], .ant-table, .roo-table, [class*="table"]')).slice(0, 20).map(el => ({
            tag: el.tagName.toLowerCase(),
            className: (typeof el.className === 'string' ? el.className : '').slice(0, 160),
            id: el.id || '',
            rows: el.querySelectorAll('tr, [role="row"]').length,
            selector: abs(el),
            sampleRowAttrs: (() => {
              const row = el.querySelector('tbody tr, tr, [role="row"]');
              return row ? attrs(row, ['data-id','data-product-id','data-spu-id','data-sku-id','data-key','data-row-key','id']) : {};
            })(),
            sampleCells: (() => {
              const row = el.querySelector('tbody tr, tr, [role="row"]');
              if (!row) return [];
              return Array.from(row.querySelectorAll('td, th, [role="cell"], [role="gridcell"]')).slice(0, 8).map((c, i) => ({
                i,
                text: textOf(c).slice(0, 60),
                className: (typeof c.className === 'string' ? c.className : '').slice(0, 80),
                selector: abs(c),
              }));
            })(),
          }));

          const buttons = Array.from(document.querySelectorAll('button, a, [role="button"], span, div'))
            .filter(el => /^(编辑|上架|下架|保存|提交|搜索|查询|重置)$/.test(textOf(el)) || /编辑|上架|保存/.test(textOf(el)))
            .slice(0, 40)
            .map(el => ({
              text: textOf(el).slice(0, 40),
              tag: el.tagName.toLowerCase(),
              className: (typeof el.className === 'string' ? el.className : '').slice(0, 120),
              disabled: !!(el.disabled || el.getAttribute('aria-disabled') === 'true'),
              selector: abs(el),
              inRow: !!el.closest('tr, [role="row"]'),
            }));

          const tabs = withText(/已下架|审核中|审核驳回|全部|出售中|仓库中/);
          const iframes = Array.from(document.querySelectorAll('iframe')).map(el => ({
            src: el.getAttribute('src') || '',
            id: el.id || '',
            name: el.getAttribute('name') || '',
            className: (typeof el.className === 'string' ? el.className : '').slice(0, 120),
            selector: abs(el),
          }));

          return {
            url: location.href,
            title: document.title,
            bodyTextSample: textOf(document.body).slice(0, 300),
            iframes,
            tables,
            tabs,
            buttons,
            downTexts: withText(/已下架/),
            inputs: Array.from(document.querySelectorAll('input, textarea')).slice(0, 40).map(el => ({
              type: el.getAttribute('type') || el.tagName.toLowerCase(),
              name: el.getAttribute('name') || '',
              placeholder: el.getAttribute('placeholder') || '',
              ariaLabel: el.getAttribute('aria-label') || '',
              className: (typeof el.className === 'string' ? el.className : '').slice(0, 120),
              selector: abs(el),
            })),
          };
        }"""
    )


async def _collect_edit_signals(frame: Frame) -> dict:
    return await frame.evaluate(
        """() => {
          const abs = (el) => {
            if (!el || el.nodeType !== 1) return '';
            const parts = [];
            let cur = el;
            for (let depth = 0; cur && cur.nodeType === 1 && depth < 6; depth++) {
              let part = cur.tagName.toLowerCase();
              if (cur.id) {
                part += '#' + cur.id;
                parts.unshift(part);
                break;
              }
              const cls = (cur.className && typeof cur.className === 'string')
                ? cur.className.trim().split(/\\s+/).filter(Boolean).slice(0, 3).join('.')
                : '';
              if (cls) part += '.' + cls;
              parts.unshift(part);
              cur = cur.parentElement;
            }
            return parts.join(' > ');
          };
          const textOf = (el) => (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
          const labels = Array.from(document.querySelectorAll('label, .ant-form-item-label, [class*="label"]'))
            .map(el => ({
              text: textOf(el).slice(0, 40),
              selector: abs(el),
              required: /\\*|必填|required/i.test(textOf(el) + ' ' + (el.className || '')),
            }))
            .filter(x => x.text)
            .slice(0, 80);
          const controls = Array.from(document.querySelectorAll('input, textarea, select, button, [role="button"], [role="combobox"]'))
            .slice(0, 120)
            .map(el => ({
              tag: el.tagName.toLowerCase(),
              type: el.getAttribute('type') || '',
              name: el.getAttribute('name') || '',
              placeholder: el.getAttribute('placeholder') || '',
              ariaLabel: el.getAttribute('aria-label') || '',
              text: textOf(el).slice(0, 40),
              className: (typeof el.className === 'string' ? el.className : '').slice(0, 120),
              selector: abs(el),
            }));
          const errors = Array.from(document.querySelectorAll('.ant-form-item-explain, .ant-form-item-explain-error, [class*="error"], [class*="validate"]'))
            .map(el => ({ text: textOf(el).slice(0, 80), selector: abs(el), className: (typeof el.className === 'string' ? el.className : '').slice(0, 120) }))
            .filter(x => x.text)
            .slice(0, 40);
          return {
            url: location.href,
            title: document.title,
            labels,
            controls,
            errors,
            bodyTextSample: textOf(document.body).slice(0, 400),
          };
        }"""
    )


async def probe(mode: str, cdp: str, out_path: Path) -> dict:
    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp(cdp)
        pages: list[Page] = []
        for ctx in browser.contexts:
            pages.extend(ctx.pages)
        if not pages:
            raise RuntimeError("没有可附着的页面")

        # 优先美团域名页
        page = None
        for p in pages:
            host = (p.url or "").lower()
            if "meituan.com" in host or "meituan.net" in host:
                page = p
                break
        page = page or pages[0]
        await page.bring_to_front()

        report: dict = {
            "mode": mode,
            "page": {"title": await page.title(), "url": page.url},
            "frames": [],
        }

        for label, frame in await _frames(page):
            try:
                if mode == "edit":
                    data = await _collect_edit_signals(frame)
                else:
                    data = await _collect_list_signals(frame)
                report["frames"].append({"frame": label, "data": data})
            except Exception as exc:  # noqa: BLE001
                report["frames"].append({"frame": label, "error": str(exc)})

        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return report
    finally:
        await pw.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="只读探测美团后台 DOM 候选选择器")
    parser.add_argument("--cdp", default=config.CDP_ENDPOINT)
    parser.add_argument("--mode", choices=["list", "edit"], default="list")
    parser.add_argument(
        "--out",
        default=str(ROOT / "tools" / "probe_output" / "dom_probe.json"),
    )
    args = parser.parse_args()
    report = asyncio.run(probe(args.mode, args.cdp, Path(args.out)))
    print(f"title={report['page']['title']!r}")
    print(f"url={report['page']['url']}")
    print(f"frames={len(report['frames'])}")
    print(f"written={args.out}")
    # 简要提示是否像登录页
    url = report["page"]["url"]
    if "login" in url:
        print("警告: 当前仍是登录页，请先登录并打开「已下架」列表后再探测。")


if __name__ == "__main__":
    main()
