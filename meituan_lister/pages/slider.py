"""滑块验证码检测与自动滑动。

保守策略：检测到滑块 → 自动模拟拖拽 → 失败重试 → 人工兜底。
不绕过任何验证码，不引入第三方打码服务。
"""

from __future__ import annotations

import inspect

import asyncio
import math
import random
import time
from typing import TYPE_CHECKING, Awaitable, Optional

from meituan_lister.pages import selectors as S

if TYPE_CHECKING:
    from collections.abc import Callable

    from playwright.async_api import Page

    EventCallback = Callable[..., object]
    SuccessProbe = Callable[[], Awaitable[bool]]

# 重试递增等待（秒）
_SLIDER_RETRY_DELAYS = [0.5, 1.0, 2.0, 3.0]


async def _slider_scopes(page):
    """返回主页面和所有 iframe，避免只探测外层页面。"""
    scopes = [page]
    try:
        frames = getattr(page, "frames", ())
        if isinstance(frames, (list, tuple)):
            scopes.extend(frame for frame in frames if frame is not page)
    except Exception:  # noqa: BLE001
        pass
    return scopes


async def _find_slider_scope(page):
    for scope in await _slider_scopes(page):
        try:
            locator = scope.locator(S.SLIDER_CONTAINER)
            if inspect.isawaitable(locator):
                locator = await locator
            visible = await locator.first.is_visible(timeout=1200)
            if visible is True:
                return scope
        except Exception:  # noqa: BLE001
            continue
    return None


async def detect_slider(page: Page) -> bool:
    """检测主页面及 iframe 中是否存在可见滑块验证码。"""
    return await _find_slider_scope(page) is not None


async def _random_slide_path(
    page: Page,
    track_width: int,
    target_offset: int,
    box: dict,
) -> None:
    """带随机噪声的鼠标拖拽路径，模拟真人操作。

    使用分段贝塞尔曲线 + 随机抖动 + 变速（慢→快→慢），避免匀速直线被检测。
    """
    start_x = box["x"] + box["width"] / 2
    start_y = box["y"] + box["height"] / 2

    target_x = start_x + target_offset + random.randint(-4, 4)
    target_y = start_y + random.randint(-3, 3)

    # 起始停顿：真人从移动到按下之间有延迟
    await page.mouse.move(start_x, start_y)
    await page.wait_for_timeout(random.randint(80, 220))
    await page.mouse.down()
    await page.wait_for_timeout(random.randint(60, 180))

    # 先小幅试探移动（真人拖动前常有微小位移）
    probe = random.randint(3, 10)
    await page.mouse.move(start_x + probe, start_y + random.randint(-2, 2))
    await page.wait_for_timeout(random.randint(30, 90))

    steps = random.randint(45, 65)
    for i in range(1, steps + 1):
        t = i / steps
        # 速度曲线：前 20% 慢（起步），中段快，末段慢（对齐）
        if t < 0.25:
            ease = (t / 0.25) ** 2 * 0.45
        elif t < 0.8:
            ease = 0.45 + ((t - 0.25) / 0.55) * 0.45
        else:
            ease = 0.9 + ((t - 0.8) / 0.2) * 0.1
        jitter_y = math.sin(t * math.pi * 3.5) * random.uniform(0.5, 2.2)
        x = start_x + (target_x - start_x) * ease
        y = start_y + (target_y - start_y) * ease + jitter_y
        await page.mouse.move(x, y)
        await asyncio.sleep(random.uniform(0.012, 0.024))

    # 末段微调：接近目标时小幅度来回（模拟对齐缺口）
    for _ in range(random.randint(1, 3)):
        nudge = random.uniform(-2.5, 2.5)
        await page.mouse.move(target_x + nudge, target_y + random.uniform(-1, 1))
        await asyncio.sleep(random.uniform(0.02, 0.05))

    await page.wait_for_timeout(random.randint(80, 200))
    await page.mouse.up()


async def _slider_failed_hint(page: Page) -> str:
    """读取滑块失败提示文案（如「验证失败，请重试」），用于日志与判定。"""
    try:
        hint = await page.evaluate(
            """() => {
                const tip = document.getElementById('yodaSliderTip')
                    || document.querySelector('[class*="slider-tip"]')
                    || document.querySelector('[class*="verify-msg"]');
                if (!tip) return '';
                const style = getComputedStyle(tip);
                if (style.display === 'none' || !tip.offsetParent) return '';
                return (tip.textContent || '').trim().slice(0, 40);
            }"""
        )
        return str(hint)
    except Exception:  # noqa: BLE001
        return ""


async def _confirm_success(success_probe: Optional[SuccessProbe]) -> bool:
    """验证滑块消失后是否真的进入后续认证状态。"""
    if success_probe is None:
        return True
    try:
        return bool(await success_probe())
    except Exception:  # noqa: BLE001
        return False


async def slide_to_pass(
    page: Page,
    max_retries: int = 3,
    on_event: Optional[EventCallback] = None,
    success_probe: Optional[SuccessProbe] = None,
) -> bool:
    """自动滑动滑块验证码，返回是否通过。

    参数:
        max_retries: 最大重试次数（默认 3）。
        on_event: 可选事件回调。

    返回:
        True 表示滑块验证通过，False 表示失败。
    """
    for attempt in range(1, max_retries + 1):
        try:
            scope = await _find_slider_scope(page)
            if scope is None:
                # 调用方已通过 detect_slider 确认挑战存在，但异步重绘可能
                # 让当前探测窗口暂时不可见；先以主页面作为本轮操作上下文。
                scope = page
            slider_btn_locator = scope.locator(S.SLIDER_BUTTON)
            if inspect.isawaitable(slider_btn_locator):
                slider_btn_locator = await slider_btn_locator
            slider_btn = slider_btn_locator.first
            if not await slider_btn.is_visible(timeout=1500):
                # 按钮不可见：可能已通过（滑块消失）或非 yoda 滑块
                if await detect_slider(page):
                    continue
                return await _confirm_success(success_probe)

            btn_box = await slider_btn.bounding_box()
            if not btn_box:
                return False

            # 滑块通常需要拖拽整个轨道宽度减去按钮宽度
            track_width = await _measure_track_width(scope)
            # #yodaBox 是真实可拖拽把手（z-index 2），轨道宽度减去把手宽度
            # 才是最大 left；再留 1px，避免越过轨道右边界被判定失败。
            target_offset = max(track_width - btn_box["width"] - 1, 100)

            await _random_slide_path(page, track_width, target_offset, btn_box)
            await page.wait_for_timeout(1000)

            # 验证是否通过：滑块消失或成功标志出现
            if not await detect_slider(page):
                return await _confirm_success(success_probe)
            success_locator = scope.locator(S.SLIDER_SUCCESS)
            if inspect.isawaitable(success_locator):
                success_locator = await success_locator
            success = success_locator.first
            try:
                if await success.is_visible(timeout=800):
                    return await _confirm_success(success_probe)
            except Exception:  # noqa: BLE001
                pass

            hint = await _slider_failed_hint(page)
            if hint and "成功" in hint:
                return await _confirm_success(success_probe)

            if attempt < max_retries:
                delay = _SLIDER_RETRY_DELAYS[
                    min(attempt - 1, len(_SLIDER_RETRY_DELAYS) - 1)
                ]
                if on_event is not None:
                    try:
                        on_event(("slider_retry", f"滑块第 {attempt} 次未通过，{delay:.1f}s 后重试"))
                    except Exception:  # noqa: BLE001
                        pass
                await asyncio.sleep(delay)

        except Exception:  # noqa: BLE001
            if attempt >= max_retries:
                return False
            await asyncio.sleep(1)

    return False


async def _measure_track_width(scope) -> int:
    """测量滑块轨道宽度。

    优先使用轨道元素，退回到滑块容器宽度。
    """
    try:
        track = scope.locator(S.SLIDER_TRACK)
        if await track.is_visible(timeout=1000):
            box = await track.bounding_box()
            if box:
                return int(box["width"])
    except Exception:  # noqa: BLE001
        pass

    try:
        container = scope.locator(S.SLIDER_CONTAINER)
        box = await container.bounding_box()
        if box:
            return int(box["width"])
    except Exception:  # noqa: BLE001
        pass

    return 280  # 默认轨道宽度


async def slide_with_human_fallback(
    page: Page,
    max_retries: int = 3,
    wait_for_human_seconds: int = 30,
    on_event: Optional[EventCallback] = None,
    success_probe: Optional[SuccessProbe] = None,
) -> str:
    """自动滑动滑块，失败后等待人工处理。

    参数:
        max_retries: 自动滑动最大重试次数。
        wait_for_human_seconds: 等待人工处理的秒数。
        on_event: 可选事件回调。

    返回:
        'ok' 表示滑块验证通过，'manual' 表示需要人工处理。
    """
    if not await detect_slider(page):
        return "ok" if await _confirm_success(success_probe) else "manual"

    if on_event is not None:
        try:
            on_event(("slider_detected", "检测到滑块验证码，尝试自动滑动"))
        except Exception:  # noqa: BLE001
            pass

    if await slide_to_pass(
        page, max_retries=max_retries, on_event=on_event, success_probe=success_probe
    ):
        return "ok"

    if on_event is not None:
        try:
            on_event(
                ("slider_failed", f"自动滑动{max_retries}次均失败，等待人工处理{wait_for_human_seconds}秒")
            )
        except Exception:  # noqa: BLE001
            pass

    deadline = time.monotonic() + wait_for_human_seconds
    while time.monotonic() < deadline:
        if not await detect_slider(page) and await _confirm_success(success_probe):
            return "ok"
        await asyncio.sleep(1)

    return "manual"


__all__ = [
    "detect_slider",
    "slide_to_pass",
    "slide_with_human_fallback",
]
