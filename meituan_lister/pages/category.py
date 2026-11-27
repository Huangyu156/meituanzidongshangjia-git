"""类目树选择：优先用搜索结果完整路径，避免点到隐藏级联节点。"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Iterable, Optional

from playwright.async_api import Frame, FrameLocator, Page

from meituan_lister.browser.frames import get_frame
from meituan_lister.domain.models import CategoryPath
from meituan_lister.domain.rules import (
    CATEGORY_ROOT,
    CATEGORY_SECOND,
)
from meituan_lister.pages import selectors as S


def preferred_category_paths(target: CategoryPath | str) -> list[str]:
    """生成类目搜索时优先匹配的完整/半路径文案。"""
    if isinstance(target, CategoryPath):
        level1, level2, leaf = target.level1, target.level2, target.level3
    else:
        level1, level2, leaf = CATEGORY_ROOT, CATEGORY_SECOND, (target or "").strip()
    paths = [
        f"{level1} > {level2} > {leaf}",
        f"{level1}>{level2}>{leaf}",
        f"{level2} > {leaf}",
        leaf,
    ]
    # 去重且保序
    seen: set[str] = set()
    out: list[str] = []
    for p in paths:
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return out


def searchable_category_keyword(value: str) -> str:
    """类目搜索不接受括号等字符；用去掉括号的稳定关键词搜索。"""
    return re.sub(r"[（(][^）)]*[）)]", "", value or "").strip()


def score_category_option(text: str, leaf: str, preferred: Iterable[str]) -> Optional[int]:
    """给可见搜索结果打分，越小越优先；不匹配返回 None。"""
    t = " ".join((text or "").split())
    if not t:
        return None
    leaf = (leaf or "").strip()
    compact = t.replace(" ", "")
    preferred_list = [ " ".join(p.split()) for p in preferred ]

    for idx, pref in enumerate(preferred_list):
        pref_c = pref.replace(" ", "")
        if t == pref or compact == pref_c:
            return idx
        if t.endswith(pref) or compact.endswith(pref_c):
            return 100 + idx
        if pref in t or pref_c in compact:
            return 200 + idx

    # 必须至少包含叶子，避免点到无关类目
    if leaf and (leaf in t or leaf.replace(" ", "") in compact):
        # 同时含一级/二级的更优
        bonus = 0
        if CATEGORY_ROOT in t:
            bonus -= 20
        if CATEGORY_SECOND in t:
            bonus -= 10
        return 500 + len(t) + bonus
    return None


async def read_category_path(frame: FrameLocator) -> CategoryPath | None:
    """只读解析编辑页当前完整三级类目，格式不完整时返回 None。"""
    value = await _read_category_value(frame)
    try:
        return CategoryPath.parse(value)
    except ValueError:
        return None


async def category_is_locked(
    frame_loc: FrameLocator, *, wait_ms: int = 2500
) -> bool:
    """类目控件是否被平台锁定（如商品已关联平台商品库，只能编辑部分字段）。

    表单数据加载期间输入框会短暂 disabled，先等待再判定，避免误报。
    """
    loc = frame_loc.locator(S.CATEGORY_INPUT).first
    try:
        if await loc.count() == 0:
            return False
        if await loc.is_enabled():
            return False
        deadline = time.monotonic() + wait_ms / 1000
        while time.monotonic() < deadline:
            await asyncio.sleep(0.25)
            if await loc.is_enabled():
                return False
        return True
    except Exception:  # noqa: BLE001
        return False


async def select_category(page: Page, target: CategoryPath | str) -> str:
    """选择完整目标类目，并严格校验最终三级路径。"""
    expected = target if isinstance(target, CategoryPath) else CategoryPath(
        CATEGORY_ROOT, CATEGORY_SECOND, target
    )
    leaf = expected.level3
    frame_loc = get_frame(page)
    real_frame = _resolve_content_frame(page)
    await _wait_loading_clear(frame_loc)

    current = await _read_category_value(frame_loc)
    if current:
        try:
            if CategoryPath.parse(current) == expected:
                return current
        except ValueError:
            pass
        # 旧值/半选值会让级联搜索仍以旧路径为上下文，导致只能点到一级。
        await _clear_category_selection(frame_loc)

    preferred = preferred_category_paths(expected)

    # 策略 1：直接搜叶子，点完整路径搜索结果（真实 DOM 已验证最稳）
    await _open_and_search(page, frame_loc, real_frame, leaf)
    if await _click_visible_option(page, real_frame, leaf, preferred):
        value = await _read_category_value(frame_loc)
        try:
            selected = CategoryPath.parse(value)
        except ValueError:
            selected = None
        if selected == expected:
            return value

    # 策略 2：搜一级关键词，再逐级搜二级/叶子
    await _open_and_search(
        page, frame_loc, real_frame, searchable_category_keyword(expected.level1)
    )
    await _click_visible_option(
        page,
        real_frame,
        expected.level1,
        [expected.level1],
    )
    await asyncio.sleep(0.4)
    await _open_and_search(page, frame_loc, real_frame, expected.level2)
    await _click_visible_option(
        page,
        real_frame,
        expected.level2,
        [f"{expected.level1} > {expected.level2}", expected.level2],
    )
    await asyncio.sleep(0.4)
    await _open_and_search(page, frame_loc, real_frame, leaf)
    await _click_visible_option(page, real_frame, leaf, preferred)

    value = await _read_category_value(frame_loc)
    try:
        selected = CategoryPath.parse(value)
    except ValueError as exc:
        raise RuntimeError(f"类目未选到完整三级路径，当前值: {value}") from exc
    if selected != expected:
        raise RuntimeError(
            f"类目路径校验失败，目标: {expected.display}，当前: {selected.display}"
        )
    return value


def _resolve_content_frame(page: Page) -> Frame:
    """拿到商品内容 iframe 的真实 Frame，供 evaluate 使用。"""
    fr = page.frame(name="hashframe")
    if fr is not None:
        return fr
    for candidate in page.frames:
        url = candidate.url or ""
        if "yiyao.meituan.com/page/" in url:
            return candidate
    if page.main_frame:
        return page.main_frame
    raise RuntimeError("找不到商品内容 iframe")


async def _wait_loading_clear(frame: FrameLocator, timeout_ms: int = 25000) -> None:
    """等待类目区域 loading/backdrop 不再拦截点击。"""
    loading = frame.locator(
        "div#row_id_category span.roo-loading:not(.hidden), "
        "div[class*='_product-category_'] span.roo-loading:not(.hidden), "
        "div#row_id_category div.backdrop:not(.hidden), "
        "div[class*='_product-category_'] div.backdrop:not(.hidden)"
    )
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        try:
            count = await loading.count()
            if count == 0:
                return
            visible = False
            for i in range(min(count, 6)):
                loc = loading.nth(i)
                try:
                    if await loc.is_visible():
                        box = await loc.bounding_box()
                        if box and box.get("width", 0) > 0 and box.get("height", 0) > 0:
                            visible = True
                            break
                except Exception:  # noqa: BLE001
                    continue
            if not visible:
                return
        except Exception:  # noqa: BLE001
            return
        await asyncio.sleep(0.2)


async def _clear_category_selection(frame_loc: FrameLocator) -> None:
    """清空已选/半选的级联值，避免在旧路径上搜索导致只选中一级。"""
    scope = frame_loc.locator("div#row_id_category").first
    inp = frame_loc.locator(S.CATEGORY_INPUT).first
    for _ in range(4):
        try:
            current = (await inp.input_value()).strip()
        except Exception:  # noqa: BLE001
            current = ""
        if not current:
            return
        try:
            clear_icon = scope.locator("i.roo-icon-times-circle").first
            if await clear_icon.count() > 0 and await clear_icon.is_visible():
                await clear_icon.click(timeout=3000, force=True)
            else:
                await inp.click(force=True)
                await inp.press("Control+A")
                await inp.press("Backspace")
                await inp.press("Escape")
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(0.4)
    try:
        if (await inp.input_value()).strip():
            raise RuntimeError("旧类目未能清空，停止搜索以免只选中一级类目")
    except RuntimeError:
        raise
    except Exception:  # noqa: BLE001
        pass


async def _open_and_search(
    page: Page,
    frame_loc: FrameLocator,
    real_frame: Frame,
    keyword: str,
) -> None:
    loc = frame_loc.locator(S.CATEGORY_INPUT).first
    await loc.wait_for(state="visible", timeout=20000)
    await _wait_loading_clear(frame_loc)
    await loc.scroll_into_view_if_needed()

    # 打开输入框：优先 force click，失败再 JS/坐标
    for attempt in range(3):
        try:
            if attempt == 0:
                await loc.click(timeout=5000, force=True)
            elif attempt == 1:
                await loc.evaluate(
                    """(el) => {
                      el.focus();
                      ['mousedown','mouseup','click'].forEach((type) => {
                        el.dispatchEvent(new MouseEvent(type, {
                          bubbles: true, cancelable: true, view: window
                        }));
                      });
                    }"""
                )
            else:
                box = await loc.bounding_box()
                if box:
                    iframe = page.locator(S.PRODUCT_IFRAME).first
                    ibox = await iframe.bounding_box()
                    if ibox:
                        await page.mouse.click(
                            ibox["x"] + box["x"] + box["width"] / 2,
                            ibox["y"] + box["y"] + box["height"] / 2,
                        )
            break
        except Exception:  # noqa: BLE001
            await _wait_loading_clear(frame_loc)
            await asyncio.sleep(0.25)

    try:
        await loc.fill("")
    except Exception:  # noqa: BLE001
        await real_frame.evaluate(
            """() => {
              const el = document.querySelector(
                'div#row_id_category input.roo-input, div[class*="_product-category_"] input.roo-input'
              );
              if (!el) return;
              el.value = '';
              el.dispatchEvent(new Event('input', {bubbles:true}));
              el.dispatchEvent(new Event('change', {bubbles:true}));
            }"""
        )
    await loc.type(keyword, delay=35)
    # 等搜索结果 popup 出现
    await _wait_search_popup(real_frame, timeout_ms=8000)


async def _wait_search_popup(real_frame: Frame, timeout_ms: int = 8000) -> None:
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        ready = await real_frame.evaluate(
            """() => {
              const pops = [...document.querySelectorAll(
                "div.roo-popup[class*='category-cascader-dropdown'], div.roo-popup.bottom-start"
              )];
              return pops.some((p) => {
                const r = p.getBoundingClientRect();
                return r.width > 50 && r.height > 30;
              });
            }"""
        )
        if ready:
            await asyncio.sleep(0.25)
            return
        await asyncio.sleep(0.15)


async def _click_visible_option(
    page: Page,
    real_frame: Frame,
    leaf_or_token: str,
    preferred: Iterable[str],
) -> bool:
    """点击搜索下拉中真正可见的选项（有宽高），必要时用 page.mouse。"""
    preferred_list = list(preferred)
    js = """
    ({ token, preferred }) => {
      const textOf = (el) => (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
      const scoreOf = (text) => {
        const t = text.replace(/\\s+/g, ' ').trim();
        if (!t) return null;
        const compact = t.replace(/\\s+/g, '');
        for (let idx = 0; idx < preferred.length; idx++) {
          const pref = (preferred[idx] || '').replace(/\\s+/g, ' ').trim();
          const prefC = pref.replace(/\\s+/g, '');
          if (!pref) continue;
          if (t === pref || compact === prefC) return idx;
          if (t.endsWith(pref) || compact.endsWith(prefC)) return 100 + idx;
          if (t.includes(pref) || compact.includes(prefC)) return 200 + idx;
        }
        if (token && (t.includes(token) || compact.includes(String(token).replace(/\\s+/g, '')))) {
          let bonus = 0;
          if (t.includes('日用百货(药)')) bonus -= 20;
          if (t.includes('日用品')) bonus -= 10;
          return 500 + t.length + bonus;
        }
        return null;
      };

      // 只在有尺寸的 popup 内找有尺寸的 a/li
      const pops = [...document.querySelectorAll('div.roo-popup')].filter((p) => {
        const r = p.getBoundingClientRect();
        return r.width > 50 && r.height > 30;
      });
      const matches = [];
      for (const popup of pops) {
        const nodes = [...popup.querySelectorAll('a, li')];
        for (const el of nodes) {
          const t = textOf(el);
          const sc = scoreOf(t);
          if (sc == null) continue;
          const r = el.getBoundingClientRect();
          if (r.width <= 0 || r.height <= 0) continue;
          matches.push({
            text: t,
            score: sc,
            x: r.x + r.width / 2,
            y: r.y + r.height / 2,
            w: r.width,
            h: r.height,
            tag: el.tagName,
          });
        }
      }
      matches.sort((a, b) => a.score - b.score || a.text.length - b.text.length);
      if (!matches.length) {
        return { ok: false, matches: [] };
      }
      const m = matches[0];

      // 再定位元素做 JS click
      for (const popup of pops) {
        for (const el of popup.querySelectorAll('a, li')) {
          const t = textOf(el);
          if (t !== m.text) continue;
          const r = el.getBoundingClientRect();
          if (r.width <= 0 || r.height <= 0) continue;
          el.scrollIntoView({ block: 'nearest' });
          el.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true, view: window }));
          el.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true, view: window }));
          el.click();
          return { ok: true, via: 'js', ...m };
        }
      }
      return { ok: false, needMouse: true, ...m, matches: matches.slice(0, 8) };
    }
    """

    last = None
    for _ in range(10):
        try:
            result = await real_frame.evaluate(
                js, {"token": leaf_or_token, "preferred": preferred_list}
            )
        except Exception as exc:  # noqa: BLE001
            last = {"ok": False, "error": str(exc)}
            await asyncio.sleep(0.25)
            continue
        last = result
        if result and result.get("ok"):
            await asyncio.sleep(0.45)
            return True
        if result and result.get("needMouse") and result.get("w", 0) > 0:
            try:
                iframe = page.locator(S.PRODUCT_IFRAME).first
                box = await iframe.bounding_box()
                if box:
                    await page.mouse.click(
                        box["x"] + float(result["x"]),
                        box["y"] + float(result["y"]),
                    )
                    await asyncio.sleep(0.45)
                    return True
            except Exception as exc:  # noqa: BLE001
                last = {"ok": False, "error": str(exc), "prev": result}
        await asyncio.sleep(0.25)

    # 不在这里抛，留给上层换策略；但最后一次失败信息保留
    if last and not last.get("ok"):
        return False
    return False


async def _read_category_value(frame: FrameLocator) -> str:
    loc = frame.locator(S.CATEGORY_INPUT).first
    try:
        val = await loc.input_value()
        if val:
            return val.strip()
    except Exception:  # noqa: BLE001
        pass
    try:
        ph = await loc.get_attribute("placeholder")
        if ph:
            return ph.strip()
    except Exception:  # noqa: BLE001
        pass
    try:
        return (await loc.inner_text()).strip()
    except Exception:  # noqa: BLE001
        return ""
