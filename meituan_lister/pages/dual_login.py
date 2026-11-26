"""登录双模式：自动填表 vs 浏览器保存凭据（Chrome 密码管理器下拉）。

- mode="autofill"       复用 login.login_with_credentials（本地 DPAPI 凭据自动填表）。
- mode="browser_saved"  聚焦账号框触发 Chrome 原生密码管理器下拉，
                        用 ArrowDown + Enter 选择第一项完成填充，再走登录按钮。
- mode="manual"         不操作（依赖已登录的 profile），直接视为成功。

登录后自动检测并处理滑块验证码（滑条），支持重试与人工兜底。
对外只暴露两个返回码：'ok'（可继续任务）/ 'manual'（需要人工接管）。
任何异常一律收敛为 'manual' 返回，禁止裸抛；本模块不输出任何明文凭据。
"""

from __future__ import annotations

from playwright.async_api import Page

from meituan_lister.pages import selectors as S
from meituan_lister.pages.login import (
    _check_agreement_label,
    _wait_for_login_challenge_or_state,
    _unique_existing,
    _unique_visible,
    login_with_credentials,
)
from meituan_lister.pages.product_list import (
    ManualAccessRequiredError,
    SliderRequiredError,
    detect_access_state,
)
from meituan_lister.pages.slider import slide_with_human_fallback

# 时间参数（与 login.py / edit_form.py 的延时风格一致：毫秒）。
_AUTOFILL_DROPDOWN_WAIT_MS = 800  # 聚焦后等待 Chrome 原生 autofill 下拉渲染
_AUTOFILL_RETRY_WAIT_MS = 400  # 重试轮等待（下拉可能已渲染，可更短）
_AUTOFILL_SELECT_PAUSE_MS = 250  # ArrowDown 选中与 Enter 之间
_FILL_CONFIRM_MS = 600  # Enter 填充后等待落值
_SUBMIT_SETTLE_MS = 1200  # 点击登录后等待页面跳转/校验（与 login.py 一致）
_BROWSER_SAVED_ATTEMPTS = 2  # 密码管理器下拉选择的重试次数

_KNOWN_MODES = frozenset({"autofill", "browser_saved", "manual"})


async def login_by_browser_saved(
    page: Page,
    *,
    slider_retry: int = 3,
    slider_wait_human: int = 30,
) -> str:
    """使用 Chrome 密码管理器保存的凭据完成登录，登录后自动处理滑块验证码。

    流程：检测状态 → 刷新一次 → 聚焦账号框 → 等原生下拉 →
    键盘 ArrowDown 选中第一项 → Enter 填充 → 勾选隐私协议 → 点登录 →
    滑块验证 → 再次 detect_access_state。返回 'ok' 或 'manual'。

    参数:
        slider_retry: 滑块自动滑动最大重试次数。
        slider_wait_human: 滑块失败后等待人工处理的秒数。
    """
    initial_state = await detect_access_state(page)
    if initial_state == "verification_required":
        return "manual"
    if initial_state != "login_required":
        return "ok"

    try:
        await page.reload(wait_until="domcontentloaded")
    except Exception:  # noqa: BLE001
        return "manual"
    refreshed_state = await detect_access_state(page)
    if refreshed_state == "verification_required":
        return "manual"
    if refreshed_state != "login_required":
        return "ok"

    try:
        account_input = await _unique_visible(page, S.LOGIN_ACCOUNT_INPUT, "账号输入框")
        password_input = await _unique_visible(page, S.LOGIN_PASSWORD_INPUT, "密码输入框")
    except ManualAccessRequiredError:
        return "manual"

    if not await _pick_saved_credential(page, account_input, password_input):
        return "manual"

    # 填充完成后还需勾选隐私协议（Chrome 自动填充不会代勾）。
    try:
        # checkbox 真实 DOM 可能被隐藏，由 label 渲染样式；优先点击可见的 label。
        agreement_checkbox = await _unique_existing(
            page,
            S.LOGIN_PRIVACY_AGREEMENT_CHECKBOX,
            "隐私协议复选框",
        )
        if not await agreement_checkbox.is_checked():
            await _check_privacy_agreement(page, agreement_checkbox)
        if not await agreement_checkbox.is_checked():
            return "manual"
    except ManualAccessRequiredError:
        return "manual"
    except Exception:  # noqa: BLE001
        return "manual"

    # 注意：不在提交前检查滑块，因为登录页可能刚触发验证；让后续 slide_with_human_fallback 处理。

    try:
        submit_button = await _unique_visible(page, S.LOGIN_SUBMIT_BUTTON, "登录按钮")
        await submit_button.click()
    except ManualAccessRequiredError:
        return "manual"
    except Exception:  # noqa: BLE001
        return "manual"
    await _wait_for_login_challenge_or_state(page)

    # 登录后检测并处理滑块验证码。
    async def success_probe() -> bool:
        state = await detect_access_state(page)
        return state in ("ready", "authenticated", "business_ready")

    slider_result = await slide_with_human_fallback(
        page,
        max_retries=slider_retry,
        wait_for_human_seconds=0,
        success_probe=success_probe,
    )
    if slider_result != "ok":
        raise SliderRequiredError(
            f"滑块验证码未能通过（自动重试{slider_retry}次，人工等待{slider_wait_human}秒）。"
        )

    state = await detect_access_state(page)
    if state in ("verification_required", "login_required", "unknown"):
        return "manual"
    return "ok"


async def _check_privacy_agreement(page: Page, checkbox) -> None:
    """勾选隐私协议：checkbox 隐藏时点击对应可见 label，否则直接勾选。"""
    await _check_agreement_label(page, checkbox)


async def _pick_saved_credential(
    page: Page,
    account_input,
    password_input,
) -> bool:
    """聚焦账号框，用键盘选中密码管理器下拉第一项并回车填充。

    原生下拉不是 DOM，只能延时等待后键盘操作；填充成功后两个输入框
    都应出现非空值。返回是否填充成功。
    """
    for attempt in range(_BROWSER_SAVED_ATTEMPTS):
        try:
            await account_input.focus()
        except Exception:  # noqa: BLE001
            return False
        pause = (
            _AUTOFILL_DROPDOWN_WAIT_MS
            if attempt == 0
            else _AUTOFILL_RETRY_WAIT_MS
        )
        await page.wait_for_timeout(pause)
        try:
            await page.keyboard.press("ArrowDown")
            await page.wait_for_timeout(_AUTOFILL_SELECT_PAUSE_MS)
            await page.keyboard.press("Enter")
        except Exception:  # noqa: BLE001
            return False
        await page.wait_for_timeout(_FILL_CONFIRM_MS)
        try:
            account_text = await account_input.input_value()
            password_text = await password_input.input_value()
        except Exception:  # noqa: BLE001
            return False
        if account_text.strip() and password_text.strip():
            return True
    return False


async def login_dual(
    page: Page,
    *,
    mode: str,
    account: str,
    password: str | None = None,
    slider_retry: int = 3,
    slider_wait_human: int = 30,
) -> str:
    """按 mode 选择登录路径，返回 'ok' 或 'manual'。

    - 'autofill'：复用 login_with_credentials（DPAPI 凭据自动填表）。
    - 'browser_saved'：走 login_by_browser_saved（Chrome 密码管理器下拉）。
    - 'manual'：不操作，直接返回 'ok'（依赖已登录的 profile）。
    - 其它 mode：视为需人工接管，返回 'manual'。

    slider_retry / slider_wait_human 仅在 browser_saved 模式生效，
    控制登录后滑块验证码的重试次数与人工兜底等待时间。
    """
    try:
        if mode == "autofill":
            if not password:
                return "manual"
            await login_with_credentials(page, account, password)
            return "ok"
        if mode == "browser_saved":
            return await login_by_browser_saved(
                page,
                slider_retry=slider_retry,
                slider_wait_human=slider_wait_human,
            )
        if mode == "manual":
            return "ok"
        return "manual"
    except SliderRequiredError:
        raise  # 透传，让批量层按 on_slider_failure 策略处理
    except ManualAccessRequiredError:
        return "manual"
    except Exception:  # noqa: BLE001
        return "manual"


__all__ = ["login_by_browser_saved", "login_dual"]
