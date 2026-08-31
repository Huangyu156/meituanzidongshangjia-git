"""保守的登录辅助：仅在明确未登录且无验证码时使用本地密文凭据。"""

from __future__ import annotations

from playwright.async_api import Page

from meituan_lister.pages import selectors as S
from meituan_lister.pages.product_list import (
    ManualAccessRequiredError,
    detect_access_state,
)
from meituan_lister.pages.slider import slide_with_human_fallback


async def _unique_visible(page: Page, selector: str, name: str):
    """返回唯一可见控件；多实例或未找到均拒绝自动化。"""
    locator = page.locator(selector)
    try:
        count = await locator.count()
    except Exception as exc:  # noqa: BLE001
        raise ManualAccessRequiredError(f"无法定位{name}，请人工登录。") from exc
    visible = []
    for index in range(count):
        candidate = locator.nth(index)
        try:
            if await candidate.is_visible():
                visible.append(candidate)
        except Exception:  # noqa: BLE001
            continue
    if len(visible) != 1:
        raise ManualAccessRequiredError(f"{name}无法唯一定位，请人工登录。")
    return visible[0]


async def _unique_existing(page: Page, selector: str, name: str):
    """返回唯一存在的控件（不要求可见，用于隐藏式 checkbox）。"""
    locator = page.locator(selector)
    try:
        count = await locator.count()
    except Exception as exc:  # noqa: BLE001
        raise ManualAccessRequiredError(f"无法定位{name}，请人工登录。") from exc
    if count != 1:
        raise ManualAccessRequiredError(f"{name}无法唯一定位，请人工登录。")
    return locator.first


async def _check_agreement_label(page: Page, checkbox) -> None:
    """勾选隐私协议：checkbox 隐藏时点击对应可见 label，否则直接 Playwright check。

    美团登录页（waimaie.meituan.com）的 checkbox 使用 display:none / opacity:0，
    但有个 <label for="checkbox"> 渲染可见样式，点击 label 等效于勾选。
    """
    try:
        label = page.locator(S.LOGIN_PRIVACY_AGREEMENT_LABEL).first
        if await label.count() > 0 and await label.is_visible(timeout=800):
            await label.click()
            return
    except Exception:  # noqa: BLE001
        pass
    try:
        await checkbox.check()
    except Exception:  # noqa: BLE001
        pass


async def login_with_credentials(page: Page, account: str, password: str) -> None:
    """刷新账号登录页后，尝试一次账号密码登录。"""
    initial_state = await detect_access_state(page)
    if initial_state == "verification_required":
        raise ManualAccessRequiredError(
            "检测到验证码或安全验证，请人工完成验证后重试。"
        )
    if initial_state != "login_required":
        return

    try:
        await page.reload(wait_until="domcontentloaded")
    except Exception as exc:  # noqa: BLE001
        raise ManualAccessRequiredError("登录页刷新失败，请人工登录。") from exc

    refreshed_state = await detect_access_state(page)
    if refreshed_state == "verification_required":
        raise ManualAccessRequiredError(
            "刷新后检测到验证码或安全验证，请人工完成验证后重试。"
        )
    if refreshed_state != "login_required":
        return

    account_input = await _unique_visible(page, S.LOGIN_ACCOUNT_INPUT, "账号输入框")
    password_input = await _unique_visible(page, S.LOGIN_PASSWORD_INPUT, "密码输入框")
    agreement_checkbox = await _unique_existing(
        page,
        S.LOGIN_PRIVACY_AGREEMENT_CHECKBOX,
        "隐私协议复选框",
    )
    submit_button = await _unique_visible(page, S.LOGIN_SUBMIT_BUTTON, "登录按钮")
    # 填写前后二次检查，避免验证码晚到时误提交。
    if await detect_access_state(page) == "verification_required":
        raise ManualAccessRequiredError(
            "检测到验证码或安全验证，请人工完成验证后重试。"
        )
    await account_input.fill(account)
    await password_input.fill(password)
    if await detect_access_state(page) == "verification_required":
        raise ManualAccessRequiredError(
            "检测到验证码或安全验证，请人工完成验证后重试。"
        )
    try:
        if not await agreement_checkbox.is_checked():
            await _check_agreement_label(page, agreement_checkbox)
        if not await agreement_checkbox.is_checked():
            raise ManualAccessRequiredError("未能勾选美团外卖商家隐私协议，请人工确认。")
    except ManualAccessRequiredError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ManualAccessRequiredError(
            "无法勾选美团外卖商家隐私协议，请人工确认。"
        ) from exc
    if await detect_access_state(page) == "verification_required":
        raise ManualAccessRequiredError(
            "检测到验证码或安全验证，请人工完成验证后重试。"
        )
    await submit_button.click()
    await page.wait_for_timeout(1200)

    # 登录后处理人机滑条验证（与 browser_saved 路径保持一致）。
    slider_result = await slide_with_human_fallback(page, max_retries=3, wait_for_human_seconds=30)
    if slider_result != "ok":
        raise ManualAccessRequiredError("滑块验证码未能通过，请人工完成滑块后重试。")

    state = await detect_access_state(page)
    if state == "verification_required":
        raise ManualAccessRequiredError(
            "检测到验证码或安全验证，请人工完成验证后重试。"
        )
    if state == "login_required":
        raise ManualAccessRequiredError("自动登录提交后仍处于登录页，请人工登录。")
