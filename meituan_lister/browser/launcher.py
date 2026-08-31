"""安全查找、启动并连接专用 Chrome 浏览器。

换机一键连接：首选端口被其他程序占用时，自动向后扫描备选端口
（9222~9222+CDP_FAILOVER_PORTS-1）启动/复用本软件专用 Chrome；
绝不终止或接管任何外部进程。
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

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
# 端口自动切换：从首选端口起向后尝试的端口数量（9222 → 9241）。
CDP_FAILOVER_PORTS = 20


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


def _port_free(port: int) -> bool:
    """检查本机端口是否可绑定（空闲）。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _endpoint_with_port(endpoint: str, port: int) -> str:
    """把 endpoint 的端口替换为指定值。"""
    parsed = urlsplit(endpoint)
    netloc = f"{parsed.hostname or '127.0.0.1'}:{port}"
    return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def resolve_available_endpoint(
    endpoint: str = DEFAULT_ENDPOINT,
    ports_to_try: int = CDP_FAILOVER_PORTS,
) -> tuple[str, str]:
    """端口自动切换：返回 (可用 endpoint, 说明)。

    扫描顺序（从首选端口起向后 ports_to_try 个）：
      1. 已有 Chrome CDP 在监听 → 直接复用（换机场景常见：上次启动的专用 Chrome 还在）；
      2. 端口空闲 → 选中，用于启动新实例；
      3. 端口被非 Chrome 程序占用 → 跳过，继续下一个。
    全部不可用时返回首选端口与失败说明，由上层按原语义报错。
    """
    parsed = urlsplit(endpoint)
    base_port = parsed.port or 9222
    for offset in range(ports_to_try):
        port = base_port + offset
        candidate = _endpoint_with_port(endpoint, port)
        response = probe_cdp(candidate)
        if response is not None:
            if classify_cdp_response(response) == "chrome":
                note = (
                    "首选端口被占用，已自动复用附近的 Chrome 调试端口 "
                    f"{port}。"
                    if offset
                    else f"已复用端口 {port} 上的 Chrome。"
                )
                return candidate, note
            continue  # 被其他程序占用，跳过
        if _port_free(port):
            note = (
                f"首选端口 {base_port} 被占用，已自动切换到空闲端口 {port}。"
                if offset
                else ""
            )
            return candidate, note
    return (
        _endpoint_with_port(endpoint, base_port),
        f"{base_port}~{base_port + ports_to_try - 1} 端口均不可用。",
    )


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
    """复用 Chrome CDP 或启动专用实例；首选端口被占用时自动切换到可用端口。

    换机一键连接：9222 被其他程序占用时，自动扫描 9222+1 起的备选端口，
    在空闲端口上启动本软件专用 Chrome（或复用附近已有的 Chrome 调试端口）。
    绝不终止或接管任何外部进程。
    """
    resolved, note = resolve_available_endpoint(endpoint)
    if probe_cdp(resolved) is not None:
        if classify_cdp_response(probe_cdp(resolved) or {}) == "chrome":
            message = "已复用运行中的 Chrome。" + (f"（{note}）" if note else "")
            return LaunchResult(True, message, reused=True, endpoint=resolved)
        return LaunchResult(
            False,
            "端口已被其他程序占用，未启动或终止任何进程。",
            endpoint=resolved,
        )

    chrome = find_chrome()
    if chrome is None:
        return LaunchResult(
            False, "未找到 Chrome，请安装 Google Chrome 后重试。", endpoint=resolved
        )

    resolved_profile = Path(profile) if profile is not None else profile_dir()
    try:
        resolved_profile.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(
            [str(chrome), *build_chrome_args(resolved_profile, resolved)]
        )
    except OSError as exc:
        return LaunchResult(False, f"启动 Chrome 失败: {exc}", endpoint=resolved)

    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        response = probe_cdp(resolved)
        if response is not None:
            if classify_cdp_response(response) == "chrome":
                message = "Chrome 已启动并连接。" + (f"（{note}）" if note else "")
                return LaunchResult(True, message, endpoint=resolved)
            return LaunchResult(
                False, "端口已被其他程序占用，未接管该端口。", endpoint=resolved
            )
        time.sleep(0.25)
    return LaunchResult(
        False,
        f"Chrome 已启动，但在 {timeout_seconds:g} 秒内未连接 CDP。",
        endpoint=resolved,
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
