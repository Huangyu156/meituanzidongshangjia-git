"""安全查找、启动并连接专用 Chrome 浏览器。"""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from meituan_lister.browser.cdp import attach_browser
from meituan_lister.pages.login import login_with_credentials
from meituan_lister.pages import product_list
from meituan_lister.security.credentials import CredentialError, load_credentials

DEFAULT_ENDPOINT = "http://127.0.0.1:9222"
PRODUCT_LIST_URL = "https://yiyao.meituan.com/main/frame#/page/product/list/single"
CHROME_CANDIDATES = (
    Path(os.environ.get("PROGRAMFILES", "")) / "Google/Chrome/Application/chrome.exe",
    Path(os.environ.get("PROGRAMFILES(X86)", ""))
    / "Google/Chrome/Application/chrome.exe",
    Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
)


def profile_dir(local_app_data: str | None = None) -> Path:
    """返回一键启动专用的 Chrome 用户目录。"""
    root = (
        local_app_data
        if local_app_data is not None
        else os.environ.get("LOCALAPPDATA", "")
    )
    return Path(root) / "MeituanAutoLister" / "ChromeProfile"


def find_chrome() -> Path | None:
    """按 Windows 常见安装位置查找 Chrome，不启动或终止任何进程。"""
    for candidate in CHROME_CANDIDATES:
        if candidate.is_file():
            return candidate
    return None


def build_chrome_args(
    chrome_profile: Path, endpoint: str = DEFAULT_ENDPOINT
) -> list[str]:
    """构造专用 Chrome 启动参数，并保留调用方指定的端口。"""
    from urllib.parse import urlparse

    port = urlparse(endpoint).port or 9222
    return [
        f"--remote-debugging-port={port}",
        f"--user-data-dir={chrome_profile}",
        "--profile-directory=Default",
        "--restore-last-session",
        "--no-first-run",
        "--no-default-browser-check",
        PRODUCT_LIST_URL,
    ]


def classify_cdp_response(data: dict[str, Any]) -> str:
    """识别 CDP 端点是否由 Chrome 提供。"""
    browser = str(data.get("Browser", ""))
    return (
        "chrome" if browser.lower().startswith(("chrome/", "chromium/")) else "foreign"
    )


def probe_cdp(endpoint: str = DEFAULT_ENDPOINT) -> dict[str, Any] | None:
    """只读探测 CDP 版本信息；连接失败或无效响应返回 None。"""
    url = endpoint.rstrip("/") + "/json/version"
    try:
        with urllib.request.urlopen(url, timeout=2) as response:
            data = json.loads(response.read().decode("utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, json.JSONDecodeError, urllib.error.URLError):
        return None


@dataclass
class LaunchResult:
    ok: bool
    message: str
    reused: bool = False
    endpoint: str = ""


def ensure_chrome(
    endpoint: str = DEFAULT_ENDPOINT,
    timeout_seconds: float = 15,
    profile: Path | str | None = None,
) -> LaunchResult:
    """复用 Chrome CDP 或启动专用实例，绝不接管其他程序的端口。"""
    existing = probe_cdp(endpoint)
    if existing is not None:
        if classify_cdp_response(existing) == "chrome":
            return LaunchResult(
                True, "已复用运行中的 Chrome。", reused=True, endpoint=endpoint
            )
        return LaunchResult(
            False, "端口已被其他程序占用，未启动或终止任何进程。", endpoint=endpoint
        )

    chrome = find_chrome()
    if chrome is None:
        return LaunchResult(
            False, "未找到 Chrome，请安装 Google Chrome 后重试。", endpoint=endpoint
        )

    resolved_profile = Path(profile) if profile is not None else profile_dir()
    try:
        resolved_profile.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(
            [str(chrome), *build_chrome_args(resolved_profile, endpoint)]
        )
    except OSError as exc:
        return LaunchResult(False, f"启动 Chrome 失败: {exc}", endpoint=endpoint)

    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        response = probe_cdp(endpoint)
        if response is not None:
            if classify_cdp_response(response) == "chrome":
                return LaunchResult(True, "Chrome 已启动并连接。", endpoint=endpoint)
            return LaunchResult(
                False, "端口已被其他程序占用，未接管该端口。", endpoint=endpoint
            )
        time.sleep(0.25)
    return LaunchResult(
        False,
        f"Chrome 已启动，但在 {timeout_seconds:g} 秒内未连接 CDP。",
        endpoint=endpoint,
    )


async def open_product_list(endpoint: str = DEFAULT_ENDPOINT) -> LaunchResult:
    """附着 Chrome 并确认已登录、已进入商品「已下架」列表。"""
    pw, browser = await attach_browser(endpoint)
    try:
        page = None
        for context in browser.contexts:
            for candidate in context.pages:
                if "yiyao.meituan.com" in (candidate.url or ""):
                    page = candidate
                    break
            if page is not None:
                break
        if page is None:
            context = (
                browser.contexts[0] if browser.contexts else await browser.new_context()
            )
            page = await context.new_page()
        await page.goto(PRODUCT_LIST_URL, wait_until="domcontentloaded")
        await page.bring_to_front()
        try:
            await product_list.assert_authenticated_down_list_ready(page)
        except product_list.ManualAccessRequiredError as exc:
            if await product_list.detect_access_state(page) != "login_required":
                return LaunchResult(False, str(exc), endpoint=endpoint)
            try:
                credentials = load_credentials()
            except CredentialError as credential_exc:
                return LaunchResult(False, str(credential_exc), endpoint=endpoint)
            if credentials is None:
                return LaunchResult(False, str(exc), endpoint=endpoint)
            try:
                await login_with_credentials(page, *credentials)
                # 登录后始终重新导航并确认业务上下文与已下架条件。
                await page.goto(PRODUCT_LIST_URL, wait_until="domcontentloaded")
                await page.bring_to_front()
                await product_list.assert_authenticated_down_list_ready(page)
            except product_list.ManualAccessRequiredError as login_exc:
                return LaunchResult(False, str(login_exc), endpoint=endpoint)
            except Exception as login_exc:  # noqa: BLE001
                return LaunchResult(
                    False,
                    f"自动登录后商品列表未准备就绪: {login_exc}",
                    endpoint=endpoint,
                )
        except Exception as exc:  # noqa: BLE001
            return LaunchResult(
                False,
                f"商品列表未准备就绪（未确认已下架列表）: {exc}",
                endpoint=endpoint,
            )
        return LaunchResult(
            True, "已复用登录态并确认商品列表“已下架”。", endpoint=endpoint
        )
    finally:
        await pw.stop()
