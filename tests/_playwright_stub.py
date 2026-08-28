"""单元测试的 Playwright 类型桩，避免未安装浏览器依赖时阻断测试发现。"""

import sys
from types import ModuleType


def install_playwright_stub() -> None:
    """仅在 Playwright 不可用时提供导入所需的类型名。"""
    try:
        import playwright.async_api  # noqa: F401
    except ModuleNotFoundError as exc:
        if exc.name != "playwright":
            raise
    else:
        return

    playwright = ModuleType("playwright")
    playwright.__path__ = []
    async_api = ModuleType("playwright.async_api")

    class Browser:
        pass

    class FrameLocator:
        pass

    class Page:
        pass

    class Playwright:
        pass

    def async_playwright():
        raise AssertionError("单元测试不得启动真实 Playwright")

    async_api.Browser = Browser
    async_api.FrameLocator = FrameLocator
    async_api.Page = Page
    async_api.Playwright = Playwright
    async_api.async_playwright = async_playwright
    playwright.async_api = async_api
    sys.modules["playwright"] = playwright
    sys.modules["playwright.async_api"] = async_api
