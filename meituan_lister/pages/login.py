"""保守的登录辅助：仅在明确未登录且无验证码时使用本地密文凭据。"""

from __future__ import annotations

from playwright.async_api import Page

from meituan_lister.pages import selectors as S
from meituan_lister.pages.product_list import (
    ManualAccessRequiredError,
    detect_access_state,
)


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
    agreement_checkbox = await _unique_visible(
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
            await agreement_checkbox.check()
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
    state = await detect_access_state(page)
    if state == "verification_required":
        raise ManualAccessRequiredError(
            "检测到验证码或安全验证，请人工完成验证后重试。"
        )
    if state == "login_required":
        raise ManualAccessRequiredError("自动登录提交后仍处于登录页，请人工登录。")
