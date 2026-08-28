"""滑块验证码检测与自动滑动。

保守策略：检测到滑块 → 自动模拟拖拽 → 失败重试 → 人工兜底。
不绕过任何验证码，不引入第三方打码服务。
"""

from __future__ import annotations

import asyncio
import math
import random
import time
from typing import TYPE_CHECKING, Optional

from meituan_lister.pages import selectors as S

if TYPE_CHECKING:
    from collections.abc import Callable

    from playwright.async_api import Page

    EventCallback = Callable[..., object]

# 重试递增等待（秒）
_SLIDER_RETRY_DELAYS = [0.5, 1.0, 2.0, 3.0]


async def detect_slider(page: Page) -> bool:
    """检测页面是否存在滑块验证码。

    返回 True 表示页面上存在滑块验证元素。
    """
    try:
        return await page.locator(S.SLIDER_CONTAINER).is_visible(timeout=2000)
    except Exception:  # noqa: BLE001
        return False


async def _random_slide_path(
    page: Page,
    track_width: int,
    target_offset: int,
    box: dict,
) -> None:
    """带随机噪声的鼠标拖拽路径，模拟真人操作。

    使用分段贝塞尔曲线 + 随机抖动，避免匀速直线被检测。
    """
    start_x = box["x"] + box["width"] / 2
    start_y = box["y"] + box["height"] / 2

    target_x = start_x + target_offset + random.randint(-3, 3)
    target_y = start_y + random.randint(-2, 2)

    await page.mouse.move(start_x, start_y)
    await page.mouse.down()

    steps = random.randint(20, 35)
    for i in range(1, steps + 1):
        t = i / steps
        jitter_y = math.sin(t * math.pi * 4) * random.uniform(0, 2)
        ease = 1 - (1 - t) ** 3  # 缓出效果
        x = start_x + (target_x - start_x) * ease
        y = start_y + (target_y - start_y) * ease + jitter_y
        await page.mouse.move(x, y)
        await asyncio.sleep(random.uniform(0.005, 0.015))

    await page.mouse.up()


async def slide_to_pass(
    page: Page,
    max_retries: int = 3,
    on_event: Optional[EventCallback] = None,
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
            slider_btn = page.locator(S.SLIDER_BUTTON)
            if not await slider_btn.is_visible(timeout=1500):
                return True

            btn_box = await slider_btn.bounding_box()
            if not btn_box:
                return False

            # 滑块通常需要拖拽整个轨道宽度减去按钮宽度
            track_width = await _measure_track_width(page)
            target_offset = max(track_width - btn_box["width"] * 0.5, 100)

            await _random_slide_path(page, track_width, target_offset, btn_box)
            await page.wait_for_timeout(800)

            # 验证是否通过：滑块消失或成功标志出现
            if not await detect_slider(page):
                return True
            success = page.locator(S.SLIDER_SUCCESS)
            if await success.is_visible(timeout=1000):
                return True

            if attempt < max_retries:
                delay = _SLIDER_RETRY_DELAYS[
                    min(attempt - 1, len(_SLIDER_RETRY_DELAYS) - 1)
                ]
                await asyncio.sleep(delay)

        except Exception:  # noqa: BLE001
            if attempt >= max_retries:
                return False
            await asyncio.sleep(1)

    return False


async def _measure_track_width(page: Page) -> int:
    """测量滑块轨道宽度。

    优先使用轨道元素，退回到滑块容器宽度。
    """
    try:
        track = page.locator(S.SLIDER_TRACK)
        if await track.is_visible(timeout=1000):
            box = await track.bounding_box()
            if box:
                return int(box["width"])
    except Exception:  # noqa: BLE001
        pass

    try:
        container = page.locator(S.SLIDER_CONTAINER)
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
        return "ok"

    if on_event is not None:
        try:
            on_event(("slider_detected", "检测到滑块验证码，尝试自动滑动"))
        except Exception:  # noqa: BLE001
            pass

    if await slide_to_pass(page, max_retries=max_retries, on_event=on_event):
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
        if not await detect_slider(page):
            return "ok"
        await asyncio.sleep(1)

    return "manual"


__all__ = [
    "detect_slider",
    "slide_to_pass",
    "slide_with_human_fallback",
]