"""轮询等待商家后台离开登录页后，自动跑 DOM 探测。"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.probe_dom import probe  # noqa: E402


async def wait_and_probe(timeout_sec: int = 900, interval: float = 5.0) -> None:
    deadline = time.time() + timeout_sec
    out = ROOT / "tools" / "probe_output" / "list_probe.json"
    print(f"等待登录并进入后台，最长 {timeout_sec}s ...")
    while time.time() < deadline:
        pw = await async_playwright().start()
        try:
            browser = await pw.chromium.connect_over_cdp("http://127.0.0.1:9222")
            pages = [p for ctx in browser.contexts for p in ctx.pages]
            interesting = []
            for p in pages:
                url = p.url or ""
                title = ""
                try:
                    title = await p.title()
                except Exception:
                    pass
                if "meituan" in url:
                    interesting.append((title, url))
            print("当前美团页:")
            for t, u in interesting:
                print(f"  - {t!r} | {u}")

            ready = any(
                ("login" not in u.lower())
                and ("logon" not in u.lower())
                and ("epassport" not in u.lower())
                and ("meituan.com" in u)
                for _, u in interesting
            )
            if ready:
                print("检测到已离开登录页，开始探测...")
                report = await probe("list", "http://127.0.0.1:9222", out)
                print("探测完成:", report["page"])
                print("输出:", out)
                return
        except Exception as exc:  # noqa: BLE001
            print(f"轮询异常: {exc}")
        finally:
            await pw.stop()
        await asyncio.sleep(interval)
    raise SystemExit("超时仍未检测到已登录后台页面")


if __name__ == "__main__":
    asyncio.run(wait_and_probe())
