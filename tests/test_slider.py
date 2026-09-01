"""滑块验证码模块测试。"""

import unittest
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

from meituan_lister.pages.slider import (
    _measure_track_width,
    _random_slide_path,
    detect_slider,
    slide_to_pass,
    slide_with_human_fallback,
)


class SliderDetectTests(unittest.IsolatedAsyncioTestCase):
    async def test_detects_slider_when_visible(self):
        page = MagicMock()
        locator = AsyncMock()
        locator.is_visible.return_value = True
        locator.first = locator
        page.locator.return_value = locator

        result = await detect_slider(page)

        self.assertTrue(result)
        page.locator.assert_called_once()

    async def test_returns_false_when_not_visible(self):
        page = MagicMock()
        locator = AsyncMock()
        locator.is_visible.side_effect = Exception("timeout")
        locator.first = locator
        page.locator.return_value = locator

        result = await detect_slider(page)

        self.assertFalse(result)

    async def test_returns_false_when_exception_occurs(self):
        page = MagicMock()
        page.locator.side_effect = Exception("any error")

        result = await detect_slider(page)

        self.assertFalse(result)


class SliderMeasureTrackTests(unittest.IsolatedAsyncioTestCase):
    async def test_measures_track_width_when_visible(self):
        page = MagicMock()
        track_locator = AsyncMock()
        track_locator.is_visible.return_value = True
        track_locator.bounding_box.return_value = {"width": 280, "height": 40, "x": 100, "y": 200}
        container_locator = AsyncMock()
        page.locator.side_effect = lambda sel: track_locator

        width = await _measure_track_width(page)

        self.assertEqual(width, 280)

    async def test_falls_back_to_container_width(self):
        page = MagicMock()
        track_locator = AsyncMock()
        track_locator.is_visible.return_value = False
        container_locator = AsyncMock()
        container_locator.is_visible.return_value = True
        container_locator.bounding_box.return_value = {"width": 300, "height": 50, "x": 100, "y": 200}

        call_count = 0

        def locator_side_effect(sel):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return track_locator  # SLIDER_TRACK
            return container_locator  # SLIDER_CONTAINER

        page.locator.side_effect = locator_side_effect

        width = await _measure_track_width(page)

        self.assertEqual(width, 300)

    async def test_returns_default_when_none_visible(self):
        page = MagicMock()
        track_locator = AsyncMock()
        track_locator.is_visible = AsyncMock(return_value=False)
        container_locator = AsyncMock()
        container_locator.bounding_box = AsyncMock(return_value=None)

        def locator_side_effect(sel):
            from meituan_lister.pages import selectors as S
            if sel == S.SLIDER_TRACK:
                return track_locator
            return container_locator

        page.locator.side_effect = locator_side_effect

        width = await _measure_track_width(page)

        self.assertEqual(width, 280)


class SliderSlideToPassTests(unittest.IsolatedAsyncioTestCase):
    async def test_returns_true_if_no_slider(self):
        page = MagicMock()
        slider_btn = AsyncMock()
        slider_btn.is_visible.return_value = False
        slider_btn.first = slider_btn
        page.locator.return_value = slider_btn

        result = await slide_to_pass(page, max_retries=3)

        self.assertTrue(result)

    async def test_returns_true_on_successful_slide(self):
        page = MagicMock()
        page.mouse = MagicMock()
        page.mouse.move = AsyncMock()
        page.mouse.down = AsyncMock()
        page.mouse.up = AsyncMock()
        page.wait_for_timeout = AsyncMock()
        asyncio_sleep = AsyncMock()

        # Button: visible → bounding box → then not visible (slide succeeded)
        slider_btn = AsyncMock()
        slider_btn.is_visible.side_effect = [True, False]
        slider_btn.bounding_box.return_value = {"x": 100, "y": 200, "width": 40, "height": 40}
        slider_btn.first = slider_btn

        # Track: visible with width
        track_locator = AsyncMock()
        track_locator.is_visible.return_value = True
        track_locator.bounding_box.return_value = {"width": 280, "height": 40, "x": 100, "y": 200}

        # Container fallback not needed
        container_locator = AsyncMock()
        container_locator.is_visible.return_value = False
        container_locator.bounding_box.return_value = None

        # detect_slider patched to return False after slide
        detect_slider_patch = AsyncMock(return_value=False)

        def locator_side_effect(sel):
            from meituan_lister.pages import selectors as S
            if sel == S.SLIDER_BUTTON:
                return slider_btn
            if sel == S.SLIDER_TRACK:
                return track_locator
            if sel == S.SLIDER_CONTAINER:
                return container_locator
            return AsyncMock()

        page.locator.side_effect = locator_side_effect

        with patch("meituan_lister.pages.slider.detect_slider", detect_slider_patch):
            result = await slide_to_pass(page, max_retries=3)

        self.assertTrue(result)
        self.assertGreater(page.mouse.move.await_count, 1)
        self.assertEqual(page.mouse.down.await_count, 1)
        self.assertEqual(page.mouse.up.await_count, 1)

    async def test_retries_on_failure(self):
        page = MagicMock()
        page.mouse = MagicMock()
        page.mouse.move = AsyncMock()
        page.mouse.down = AsyncMock()
        page.mouse.up = AsyncMock()
        page.wait_for_timeout = AsyncMock()

        # Button stays visible through attempts, then disappears
        slider_btn = AsyncMock()
        slider_btn.is_visible.side_effect = [True, True, True, False]
        slider_btn.bounding_box.return_value = {"x": 100, "y": 200, "width": 40, "height": 40}
        slider_btn.first = slider_btn

        track_locator = AsyncMock()
        track_locator.is_visible.return_value = True
        track_locator.bounding_box.return_value = {"width": 280, "height": 40, "x": 100, "y": 200}

        container_locator = AsyncMock()
        container_locator.is_visible.return_value = False
        container_locator.bounding_box.return_value = None

        success_locator = AsyncMock()
        success_locator.is_visible.return_value = False
        success_locator.first = success_locator

        # detect_slider returns True (slider persists) then False
        detect_slider_patch = AsyncMock(side_effect=[True, True, False])

        def locator_side_effect(sel):
            from meituan_lister.pages import selectors as S
            if sel == S.SLIDER_BUTTON:
                return slider_btn
            if sel == S.SLIDER_TRACK:
                return track_locator
            if sel == S.SLIDER_CONTAINER:
                return container_locator
            if sel == S.SLIDER_SUCCESS:
                return success_locator
            return AsyncMock()

        page.locator.side_effect = locator_side_effect

        with patch("meituan_lister.pages.slider.detect_slider", detect_slider_patch):
            result = await slide_to_pass(page, max_retries=3)

        self.assertTrue(result)

    async def test_returns_false_when_all_retries_exhausted(self):
        page = MagicMock()
        page.mouse = MagicMock()
        page.mouse.move = AsyncMock()
        page.mouse.down = AsyncMock()
        page.mouse.up = AsyncMock()
        page.wait_for_timeout = AsyncMock()

        # Button always visible
        slider_btn = AsyncMock()
        slider_btn.is_visible.return_value = True
        slider_btn.bounding_box.return_value = {"x": 100, "y": 200, "width": 40, "height": 40}
        slider_btn.first = slider_btn

        track_locator = AsyncMock()
        track_locator.is_visible.return_value = True
        track_locator.bounding_box.return_value = {"width": 280, "height": 40, "x": 100, "y": 200}

        container_locator = AsyncMock()
        container_locator.is_visible.return_value = False
        container_locator.bounding_box.return_value = None

        success_locator = AsyncMock()
        success_locator.is_visible.return_value = False
        success_locator.first = success_locator

        def locator_side_effect(sel):
            from meituan_lister.pages import selectors as S
            if sel == S.SLIDER_BUTTON:
                return slider_btn
            if sel == S.SLIDER_TRACK:
                return track_locator
            if sel == S.SLIDER_CONTAINER:
                return container_locator
            if sel == S.SLIDER_SUCCESS:
                return success_locator
            return AsyncMock()

        page.locator.side_effect = locator_side_effect

        # detect_slider always returns True (slider persists)
        detect_slider_patch = AsyncMock(return_value=True)

        with patch("meituan_lister.pages.slider.detect_slider", detect_slider_patch):
            result = await slide_to_pass(page, max_retries=2)

        self.assertFalse(result)


class SliderWithHumanFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_returns_ok_when_no_slider(self):
        page = MagicMock()
        with patch(
            "meituan_lister.pages.slider.detect_slider",
            new=AsyncMock(return_value=False),
        ):
            result = await slide_with_human_fallback(page, max_retries=3, wait_for_human_seconds=10)
        self.assertEqual(result, "ok")

    async def test_returns_ok_when_slider_passed(self):
        page = MagicMock()
        with patch(
            "meituan_lister.pages.slider.detect_slider",
            new=AsyncMock(return_value=True),
        ):
            with patch(
                "meituan_lister.pages.slider.slide_to_pass",
                new=AsyncMock(return_value=True),
            ):
                result = await slide_with_human_fallback(page, max_retries=3, wait_for_human_seconds=10)
        self.assertEqual(result, "ok")

    async def test_returns_manual_when_slider_fails_and_human_waits(self):
        page = MagicMock()
        # detect_slider returns True throughout (slider never goes away)
        with patch(
            "meituan_lister.pages.slider.detect_slider",
            new=AsyncMock(return_value=True),
        ):
            with patch(
                "meituan_lister.pages.slider.slide_to_pass",
                new=AsyncMock(return_value=False),
            ):
                result = await slide_with_human_fallback(page, max_retries=2, wait_for_human_seconds=1)
        self.assertEqual(result, "manual")

    async def test_calls_on_event_callback(self):
        page = MagicMock()
        events = []
        on_event = lambda e: events.append(e)

        with patch(
            "meituan_lister.pages.slider.detect_slider",
            new=AsyncMock(return_value=True),
        ):
            with patch(
                "meituan_lister.pages.slider.slide_to_pass",
                new=AsyncMock(return_value=False),
            ):
                await slide_with_human_fallback(page, max_retries=1, wait_for_human_seconds=1, on_event=on_event)

        self.assertGreaterEqual(len(events), 1)


class SliderRandomPathTests(unittest.IsolatedAsyncioTestCase):
    async def test_simulates_mouse_movement(self):
        page = MagicMock()
        page.mouse = MagicMock()
        page.mouse.move = AsyncMock()
        page.mouse.down = AsyncMock()
        page.mouse.up = AsyncMock()
        page.wait_for_timeout = AsyncMock()

        box = {"x": 100, "y": 200, "width": 40, "height": 40}

        await _random_slide_path(page, track_width=280, target_offset=240, box=box)

        self.assertGreater(page.mouse.move.await_count, 1)  # 多步移动
        self.assertEqual(page.mouse.down.await_count, 1)
        self.assertEqual(page.mouse.up.await_count, 1)


if __name__ == "__main__":
    unittest.main()