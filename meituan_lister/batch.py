# -*- coding: utf-8 -*-
"""多账号串行轮换批量编排（P1–P4 方案 · 方案稿 v1.0 落地）。

对外契约（app.py 批量控制台调用点保持不变）：
    from meituan_lister.batch import run_batch
    result = run_batch(
        accounts_file=accounts_file,
        dry_run=dry_run,
        on_event=on_event,
        stop_event=stop_event,
    )
    # 同步入口，返回 RunSummary 批次汇总；内部以 asyncio 驱动异步编排。

同时提供 async 核心 run_batch_async(config, *, on_event=None, stop_event=None)，
供 CLI / 测试等需要 await 的场景直接复用。

CLI：
    python -m meituan_lister.batch --config config/accounts.json [--dry-run | --execute]

设计要点（仅保留手动多账号批量兼容；v1.4.0 已移除定时入口）：
    - 严格串行：一个账号跑完 → 安全关闭该账号专用 Chrome → 冷却延迟 → 下一账号；
    - 每账号独立 profile + 独立 CDP 端口（accounts.json 指定）；
    - 登录三模式按 credential.mode 分派：autofill / browser_saved / manual（profile 视为已登录直接过）；
    - 失败不阻塞整批：on_login_failure / on_manual_block / on_account_crash_retry 策略；
    - global_timeout_minutes 整批超时兜底；stop_event 协作取消（用户停止即冷静收尾）；
    - 关闭专用 Chrome 三道保险：CDP Browser.close 优雅关闭 → profile 白名单 taskkill 兜底，
      （绝不执行无 user-data-dir 过滤的全量清理，用户日常 Chrome 天然不受影响）;
    - 全程无 GUI / 无弹窗（CLI 纯控制台输出）。
"""

from __future__ import annotations

import argparse
import asyncio
import glob
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Union

from meituan_lister.accounts import (
    AccountConfig,
    AccountsConfig,
    PolicyConfig,
    load_accounts,
)
from meituan_lister.browser import cdp, launcher
from meituan_lister.browser.cdp import attach_browser, find_merchant_page, optional_page_by_url_contains
from meituan_lister.browser.launcher import PRODUCT_LIST_URL, ensure_chrome, probe_cdp
from meituan_lister.domain.models import (
    CategoryPath,
    RunEvent,
    RunStatus,
    RunSummary,
)
from meituan_lister.domain.rules import SELECTABLE_CATEGORY_PATHS
from meituan_lister.flow.audit_rejected import run_audit_rejected
from meituan_lister.flow.pagination import run_all_pages
from meituan_lister.llm.client import LLMClient
from meituan_lister.llm.config import load_llm_config
from meituan_lister.llm.rewriter import TitleRewriter
from meituan_lister.pages import product_list
from meituan_lister.pages.dual_login import login_dual
from meituan_lister.pages.product_list import (
    ManualAccessRequiredError,
    SliderRequiredError,
)
from meituan_lister.security.credentials import CredentialError, load_credentials

EventCallback = Callable[[RunEvent], Any]

_STOP_SENTINEL = "stop"

# F1/F2: 单账号执行默认超时上限（秒）。整批超时剩余更短时以剩余为准。
ACCOUNT_DEFAULT_TIMEOUT = 600


# ---------------------------------------------------------------------------
# 事件辅助
# ---------------------------------------------------------------------------


_PROGRESS_LOG_PATH: Optional[Path] = None


def _set_progress_log(path: Optional[Path]) -> None:
    """设置执行进度落盘文件；None 表示不落盘。进程异常退出仍可看进度。"""
    global _PROGRESS_LOG_PATH
    _PROGRESS_LOG_PATH = path


def _ensure_default_progress_log() -> None:
    """入口未显式配置进度文件时，默认落盘到当前目录 run.log（追加、逐条 flush）。"""
    if _PROGRESS_LOG_PATH is None:
        _set_progress_log(Path("run.log"))


def _emit(on_event: EventCallback | None, event: RunEvent) -> None:
    """通知观察者；回调失败不得影响批量编排；同时按事件 flush 落盘进度。"""
    if _PROGRESS_LOG_PATH is not None:
        try:
            stamp = time.strftime("%H:%M:%S")
            with _PROGRESS_LOG_PATH.open("a", encoding="utf-8") as fh:
                fh.write(
                    f"[{stamp}] {event.kind} / {event.status.value} / "
                    f"{event.account_id or '-'} / {event.message or ''}\n"
                )
        except Exception:  # noqa: BLE001
            pass
    if on_event is None:
        return
    try:
        on_event(event)
    except Exception:  # noqa: BLE001
        pass


def _event(
    kind: str,
    status: RunStatus,
    *,
    account_id: str = "",
    account_name: str = "",
    stage: str = "",
    error_type: str = "",
    message: str = "",
    summary: Optional[RunSummary] = None,
) -> RunEvent:
    return RunEvent(
        kind=kind,
        status=status,
        stage=stage,
        error_type=error_type,
        message=message,
        summary=summary,
        account_id=account_id,
        account_name=account_name,
    )


# ---------------------------------------------------------------------------
# 关闭专用 Chrome（三道保险，严禁误杀用户日常 Chrome）
# ---------------------------------------------------------------------------


def _cmdline_matches_profile(profile: Path) -> list[int]:
    """按 user-data-dir 白名单找出命中该专用 profile 的 chrome 进程 PID。

    只匹配命令行包含 ``--user-data-dir=<profile>`` 的 chrome.exe；
    用户日常 Chrome 的 user-data-dir 是默认路径，不在白名单内，天然不受影响。
    """
    pids: list[int] = []
    try:
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                (
                    "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
                    "ForEach-Object { Write-Output ($_.ProcessId.ToString() + '|' + $_.CommandLine) }"
                ),
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return pids
    marker = f"--user-data-dir={profile}"
    for line in result.stdout.splitlines():
        if marker in line:
            pid_text = line.split("|", 1)[0].strip()
            if pid_text.isdigit():
                pids.append(int(pid_text))
    return pids


def _taskkill_by_profile(profile: Path) -> None:
    """白名单兜底：逐个 taskkill 命中的专用实例 PID，绝不使用 /im chrome.exe 全量清理。"""
    for pid in _cmdline_matches_profile(profile):
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                text=True,
                timeout=20,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue


async def _close_spawned_chrome(profile: Path, endpoint: str) -> None:
    """安全关闭批量自己启动的账号专用 Chrome（reused 实例绝不关闭）。

    三道保险：
      1) 优先经 CDP 会话向该端点广播 Browser.close（Chrome 自控的优雅退出）；
      2) 短暂等待端口释放；
      3) 仍有残留则按 user-data-dir 白名单 taskkill 兜底。
    """
    # 1) CDP Browser.close（广播级关闭；连接可能因关闭立即断开，异常均可接受）。
    try:
        pw, browser = await attach_browser(endpoint)
        try:
            for context in browser.contexts:
                for page in context.pages:
                    try:
                        session = await context.new_cdp_session(page)
                        await session.send("Browser.close")
                        break
                    except Exception:  # noqa: BLE001
                        continue
                    break
        finally:
            try:
                await pw.stop()
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass

    # 2) 等待端口释放（最多约 8 秒）。
    for _ in range(16):
        if probe_cdp(endpoint) is None:
            return
        await asyncio.sleep(0.5)

    # 3) profile 白名单 taskkill 兜底。
    _taskkill_by_profile(profile)


# ---------------------------------------------------------------------------
# 单账号执行
# ---------------------------------------------------------------------------


@dataclass
class AccountOutcome:
    """单个账号一次完整执行的结果。"""

    account: AccountConfig
    summary: RunSummary = field(default_factory=RunSummary)
    need_human: bool = False
    login_failed: bool = False
    slider_failed: bool = False
    crashed: bool = False
    skipped: bool = False
    failure_type: str = ""
    message: str = ""


def _resolve_profile(account: AccountConfig) -> Path:
    """解析账号专用 profile；未配置时使用默认目录下按账号 id 派生。"""
    raw = account.profile_dir or ""
    profile = Path(os.path.expandvars(raw)) if raw else launcher.profile_dir() / f"account-{account.id}"
    return profile


def _selected_categories(account: AccountConfig) -> frozenset[CategoryPath]:
    """账号类目未配置（空）时回退到全部可勾选类目。"""
    if not account.categories:
        return frozenset(SELECTABLE_CATEGORY_PATHS)
    selected: list[CategoryPath] = []
    for raw in account.categories:
        try:
            selected.append(CategoryPath.parse(raw))
        except ValueError:
            # 单个叶子文案无法构成三级路径时跳过（类目选择保持保守）。
            continue
    return frozenset(selected) or frozenset(SELECTABLE_CATEGORY_PATHS)


async def _pick_or_create_page(browser) -> Any:
    """优先复用在线的美团商家后台页；否则新建标签并直达商品列表。"""
    page = await optional_page_by_url_contains(browser, "product/list/single")
    if page is not None:
        return page
    try:
        return await find_merchant_page(browser)
    except RuntimeError:
        pass
    context = browser.contexts[0] if browser.contexts else await browser.new_context()
    page = await context.new_page()
    await page.goto(PRODUCT_LIST_URL, wait_until="domcontentloaded")
    return page


async def _ensure_authenticated(page, account: AccountConfig, on_event: EventCallback | None) -> None:
    """按账号登录方式分派：autofill / browser_saved / manual（profile 视为直接过）。

    - 已登录或明确可继续 → 返回；
    - 滑块验证码无法自动通过 → 抛 SliderRequiredError（批量层按 on_slider_failure 策略处理）；
    - 验证码 / 短信 / 控件无法唯一定位 → 抛 ManualAccessRequiredError（批量层标记待人工）。
    """
    mode = account.credential.mode
    if mode in ("manual", "profile"):
        # 不操作登录：依赖已登录 profile。让外层统一 assert 判定。
        return

    state = await product_list.detect_access_state(page)
    if state in ("authenticated", "business_ready"):
        return
    if state == "unknown":
        raise ManualAccessRequiredError("无法确认当前页面登录态，当前账号将跳过。")
    # 需要登录或验证码：按 mode 分派。
    if mode == "autofill":
        # 优先读 GUI 按账号保存的凭据（credentials-{id}.json），回退到全局凭据。
        cred_path = (
            Path.home() / "AppData" / "Local" / "MeituanAutoLister"
            / f"credentials-{account.id}.json"
        )
        try:
            credentials = load_credentials(path=cred_path)
        except CredentialError as exc:
            raise ManualAccessRequiredError(str(exc)) from exc
        if credentials is None:
            raise ManualAccessRequiredError(
                f"未找到账号 {account.id} 的 DPAPI 凭据，请先在账号编辑页保存该账号密码。"
            )
        account_text, password = credentials
        result = await login_dual(
            page, mode="autofill", account=account_text, password=password
        )
        if result != "ok":
            raise ManualAccessRequiredError("自动填表登录后仍未能确认登录态，需要人工处理。")
    elif mode == "browser_saved":
        try:
            result = await login_dual(
                page,
                mode="browser_saved",
                account=account.name,
                slider_retry=account.slider_retry,
                slider_wait_human=account.slider_wait_human,
            )
        except SliderRequiredError:
            raise  # 透传，让 _run_account_once 捕获
        if result != "ok":
            raise ManualAccessRequiredError(
                "浏览器保存的凭据未能自动选择填充，需要人工处理（验证码/短信/滑块）。"
            )
    else:
        raise ManualAccessRequiredError(f"未知登录方式：{mode}，需要人工处理。")

    # 登录后重新导航并确认业务上下文与已下架条件。
    await page.goto(PRODUCT_LIST_URL, wait_until="domcontentloaded")
    await page.bring_to_front()
    await product_list.assert_authenticated_down_list_ready(page)


async def _run_account_once(
    account: AccountConfig,
    *,
    dry_run: bool,
    on_event: EventCallback | None,
    stop_event: Any,
) -> AccountOutcome:
    """单账号一轮尝试：启动专用 Chrome → 登录/校验 → 已下架列表 → run_all_pages → 关闭。"""
    outcome = AccountOutcome(account=account)
    profile = _resolve_profile(account)
    endpoint = f"http://127.0.0.1:{account.cdp_port}"

    _emit(
        on_event,
        _event(
            "batch_account_start",
            RunStatus.LIST_READY,
            account_id=account.id,
            account_name=account.name,
            message=f"[{account.id}] 启动账号专用 Chrome（端口 {account.cdp_port}）",
        ),
    )

    if stop_event is not None and bool(stop_event.is_set()):
        outcome.skipped = True
        outcome.message = "收到停止请求，跳过该账号。"
        return outcome

    launch = ensure_chrome(endpoint=endpoint, timeout_seconds=15, profile=profile)
    if not launch.ok:
        outcome.login_failed = True
        outcome.failure_type = "BROWSER_LAUNCH_FAILED"
        outcome.message = f"启动 Chrome 失败：{launch.message}"
        return outcome
    own_chrome = not launch.reused
    # 端口自动切换生效时，后续 CDP 操作沿用实际端点（关闭也按同一端点收尾）。
    if launch.endpoint:
        endpoint = launch.endpoint

    pw = None
    page = None
    try:
        pw, browser = await attach_browser(endpoint)
        page = await _pick_or_create_page(browser)
        # 新建/复用标签可能停在 yiyao 首页；先进入固定业务入口，
        # 再判断登录页、验证页或已认证状态，避免未知首页被误判为无需登录。
        await page.goto(PRODUCT_LIST_URL, wait_until="domcontentloaded")
        await page.bring_to_front()
        await product_list.wait_for_access_state(page, timeout_seconds=15)
        try:
            await _ensure_authenticated(page, account, on_event)
        except SliderRequiredError as exc:
            # 滑块验证码无法自动通过：标记待人工，按 on_slider_failure 策略处理（外层）。
            outcome.slider_failed = True
            outcome.failure_type = "SLIDER_FAILED"
            outcome.need_human = False
            outcome.message = str(exc)
            outcome.summary.status = RunStatus.STOPPED
            outcome.summary.stop_reason = str(exc)
            _emit(
                on_event,
                _event(
                    "slider_failed",
                    RunStatus.STOPPED,
                    account_id=account.id,
                    error_type="SLIDER_FAILED",
                    account_name=account.name,
                    message=str(exc),
                ),
            )
            return outcome
        except ManualAccessRequiredError as exc:
            # 登录/验证/业务状态无法确认：当前账号失败，按 skip 策略继续下一个。
            outcome.need_human = False
            outcome.failure_type = "MANUAL_ACCESS_REQUIRED"
            outcome.message = str(exc)
            outcome.summary.status = RunStatus.STOPPED
            outcome.summary.stop_reason = str(exc)
            _emit(
                on_event,
                _event(
                    "account_skipped",
                    RunStatus.STOPPED,
                    account_id=account.id,
                    account_name=account.name,
                    error_type="MANUAL_ACCESS_REQUIRED",
                    message=str(exc),
                ),
            )
            return outcome

        selected = _selected_categories(account)
        llm_config = load_llm_config()
        rewriter = (
            TitleRewriter(LLMClient(llm_config), max_chars=llm_config.max_title_chars)
            if llm_config.configured
            else None
        )

        # 阶段 A：审核驳回独立列表，先扫描全部报错并改写堆砌/蹭词标题。
        audit_summary = await run_audit_rejected(
            page,
            rewriter=rewriter,
            stop_event=stop_event,
            on_event=on_event,
            dry_run=dry_run,
        )
        handled = {
            str(result.extra.get("row_key", "")).strip()
            for result in audit_summary.results
            if str(result.extra.get("row_key", "")).strip()
        }

        # 阶段 B：主动进入商品「已下架」列表（覆盖 manual/profile 模式：
        # 登录校验跳过后，仍要确保落在已下架 Tab 上，而不是依赖后续异常恢复绕路）。
        try:
            await product_list.ensure_down_list(page)
            _emit(
                on_event,
                _event(
                    "down_list_ready",
                    RunStatus.LIST_READY,
                    account_id=account.id,
                    account_name=account.name,
                    message=f"[{account.id}] 已进入商品「已下架」列表",
                ),
            )
        except Exception as exc:  # noqa: BLE001
            # 进入失败交由 run_all_pages 的恢复循环处理，不在此阻断。
            _emit(
                on_event,
                _event(
                    "down_list_enter_failed",
                    RunStatus.RECOVERING_PAGE,
                    account_id=account.id,
                    account_name=account.name,
                    message=f"[{account.id}] 进入已下架列表失败，将自动恢复：{exc}",
                ),
            )
        down_summary = await run_all_pages(
            page,
            selected_categories=selected,
            dry_run=dry_run,
            stop_event=stop_event,
            on_event=on_event,
            rewriter=rewriter,
            skip_row_keys=handled,
        )
        summary = _merge_stage_summaries(audit_summary, down_summary)
        outcome.summary = summary
        # 完成判据：COMPLETED 即可切号；STOP_REQUESTED 由外层处理整批停止。
        if summary.status == RunStatus.COMPLETED:
            outcome.message = f"[{account.id}] 跑完：处理 {summary.processed} 件"
        elif summary.status == RunStatus.STOPPED:
            outcome.message = f"[{account.id}] 任务被停止。"
        return outcome
    except ManualAccessRequiredError as exc:
        outcome.need_human = False
        outcome.failure_type = "MANUAL_ACCESS_REQUIRED"
        outcome.message = str(exc)
        outcome.summary.status = RunStatus.STOPPED
        outcome.summary.stop_reason = str(exc)
        _emit(
            on_event,
            _event(
                "account_skipped",
                RunStatus.STOPPED,
                account_id=account.id,
                account_name=account.name,
                error_type="MANUAL_ACCESS_REQUIRED",
                message=str(exc),
            ),
        )
        return outcome
    except Exception as exc:  # noqa: BLE001
        outcome.crashed = True
        outcome.failure_type = "RUNTIME_ERROR"
        outcome.message = f"[{account.id}] 运行异常：{type(exc).__name__}: {exc}"
        outcome.summary.status = RunStatus.STOPPED
        outcome.summary.stop_reason = outcome.message
        return outcome
    finally:
        if pw is not None:
            # 账号切换前先尝试安全登出（清理登录态；失败不阻断，由关闭 Chrome 兜底）。
            try:
                if page is not None and not outcome.skipped:
                    logged_out = await product_list.logout_account(page)
                    _emit(
                        on_event,
                        _event(
                            "account_logout",
                            RunStatus.LIST_READY if logged_out else RunStatus.STOPPED,
                            account_id=account.id,
                            error_type="" if logged_out else "LOGOUT_FAILED",
                            account_name=account.name,
                            message=(
                                f"[{account.id}] 已退出登录"
                                if logged_out
                                else f"[{account.id}] 未确认退出登录（将直接关闭 Chrome 切换）"
                            ),
                        ),
                    )
                    if not logged_out:
                        outcome.failure_type = outcome.failure_type or "LOGOUT_FAILED"
            except Exception:  # noqa: BLE001
                outcome.failure_type = outcome.failure_type or "LOGOUT_FAILED"
            try:
                await pw.stop()
            except Exception:  # noqa: BLE001
                pass
        if own_chrome:
            await _close_spawned_chrome(profile, endpoint)


async def _delay_or_cancel(seconds: int, stop_event: Any) -> bool:
    """账号间冷却：逐秒检查 stop_event，被中断返回 True（应停止整批）。"""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if stop_event is not None and bool(stop_event.is_set()):
            return True
        await asyncio.sleep(0.5)
    return False


def _merge_batch(batch: RunSummary, outcome: AccountOutcome) -> None:
    """把账号级 RunSummary 数字并入批次汇总。"""
    src = outcome.summary
    batch.processed += src.processed
    batch.done += src.done
    batch.skipped += src.skipped
    batch.blocked += src.blocked
    batch.failed += src.failed
    batch.need_human += src.need_human
    batch.audit_total += src.audit_total
    batch.audit_done += src.audit_done
    batch.audit_manual += src.audit_manual
    batch.uplist_success += src.uplist_success
    batch.uplist_failed += src.uplist_failed
    batch.llm_rewritten += src.llm_rewritten
    batch.llm_failed += src.llm_failed
    batch.pages_completed += src.pages_completed
    batch.actionable_total += src.actionable_total
    batch.results.extend(src.results)
    if outcome.need_human:
        batch.need_human += 1
    if outcome.failure_type:
        if outcome.failure_type in {"RUNTIME_ERROR", "ACCOUNT_TIMEOUT", "CLEANUP_UNCERTAIN"}:
            batch.failed += 1
        else:
            batch.skipped += 1


def _merge_stage_summaries(first: RunSummary, second: RunSummary) -> RunSummary:
    """合并审核驳回与已下架两阶段，并保留更严格的状态。"""
    first.processed += second.processed
    first.done += second.done
    first.skipped += second.skipped
    first.blocked += second.blocked
    first.failed += second.failed
    first.need_human += second.need_human
    first.audit_total += second.audit_total
    first.audit_done += second.audit_done
    first.audit_manual += second.audit_manual
    first.uplist_success += second.uplist_success
    first.uplist_failed += second.uplist_failed
    first.llm_rewritten += second.llm_rewritten
    first.llm_failed += second.llm_failed
    first.pages_completed += second.pages_completed
    first.actionable_total += second.actionable_total
    first.results.extend(second.results)
    if second.stop_reason:
        first.stop_reason = (
            f"{first.stop_reason}；{second.stop_reason}"
            if first.stop_reason
            else second.stop_reason
        )
    priority = {
        RunStatus.LIST_READY: 0,
        RunStatus.SCANNING_PAGE: 1,
        RunStatus.PROCESSING_ITEM: 2,
        RunStatus.COMPLETED: 3,
        RunStatus.STOPPED: 4,
        RunStatus.STOP_REQUESTED: 4,
        RunStatus.WAITING_HUMAN: 5,
        RunStatus.SLIDER_WAITING: 5,
    }
    if priority.get(second.status, 0) > priority.get(first.status, 0):
        first.status = second.status
    return first


def _warn_shared_profiles(config: AccountsConfig, on_event: EventCallback | None) -> None:
    """两个账号配置了相同的 profile_dir 时发警告事件（切换会串登录态）。"""
    seen: dict[str, str] = {}
    for account in config.enabled_accounts:
        profile = _resolve_profile(account)
        key = str(profile).casefold()
        if key in seen:
            _emit(
                on_event,
                _event(
                    "profile_conflict_warning",
                    RunStatus.LIST_READY,
                    message=(
                        f"账号「{seen[key]}」与「{account.name}」共用同一 profile：{profile}。"
                        "切换账号时会串登录态，建议为每个账号配置独立的 profile_dir。"
                    ),
                ),
            )
        else:
            seen[key] = account.name


async def _run_batch_async(
    config: AccountsConfig,
    *,
    dry_run: bool,
    on_event: EventCallback | None,
    stop_event: Any,
) -> RunSummary:
    """批量主循环：串行遍历启用账号，按策略处理失败，超时兜底。"""
    policy: PolicyConfig = config.policy
    batch = RunSummary(status=RunStatus.LIST_READY)
    accelerated_stop = False
    start_time = time.monotonic()
    timeout_seconds = policy.global_timeout_minutes * 60

    # profile 隔离校验：两个账号共用同一 profile 会串登录态，切换时互相覆盖。
    _warn_shared_profiles(config, on_event)

    for position, account in enumerate(config.enabled_accounts, start=1):
        if stop_event is not None and bool(stop_event.is_set()):
            batch.status = RunStatus.STOPPED
            batch.stop_reason = "收到停止请求，整批收尾。"
            break
        elapsed = time.monotonic() - start_time
        if timeout_seconds and elapsed >= timeout_seconds:
            batch.status = RunStatus.STOPPED
            batch.stop_reason = f"达到整批超时（{policy.global_timeout_minutes} 分钟）。"
            break

        # 仅在明确配置 retry 时重试；skip 策略必须失败一次后立即切换账号。
        crash_attempts = max(int(policy.on_account_crash_retry or 0), 0)
        retry_enabled = policy.on_login_failure == "retry" or policy.on_slider_failure == "retry"
        max_login_attempts = crash_attempts + 1 if retry_enabled else 1
        outcome: Optional[AccountOutcome] = None

        for attempt in range(1, max_login_attempts + 1):
            if stop_event is not None and bool(stop_event.is_set()):
                accelerated_stop = True
                break
            try:
                # F1/F2: 单账号全程挂账号级超时（默认 10min，受整批超时余量约束）；
                # 超时按失败处理，_run_account_once 的 finally 负责关闭专属 Chrome 收尾。
                account_timeout = ACCOUNT_DEFAULT_TIMEOUT
                if timeout_seconds:
                    remaining = timeout_seconds - (time.monotonic() - start_time)
                    if remaining <= 0:  # 整批超时已耗尽，直接收尾。
                        batch.status = RunStatus.STOPPED
                        batch.stop_reason = f"达到整批超时（{policy.global_timeout_minutes} 分钟）。"
                        break
                    account_timeout = min(account_timeout, remaining)
                outcome = await asyncio.wait_for(
                    _run_account_once(account, dry_run=dry_run, on_event=on_event, stop_event=stop_event),
                    timeout=account_timeout,
                )
            except asyncio.TimeoutError:
                _emit(
                    on_event,
                    _event(
                        "account_timeout",
                        RunStatus.STOPPED,
                        account_id=account.id,
                        account_name=account.name,
                        message=f"[{account.id}] 单账号执行超时（>{account_timeout:.0f}s），按失败跳过。",
                    ),
                )
                outcome = AccountOutcome(account=account, crashed=True, failure_type="ACCOUNT_TIMEOUT")
                outcome.message = f"[{account.id}] 单账号执行超时（>{account_timeout:.0f}s）。"
                outcome.summary.status = RunStatus.STOPPED
                outcome.summary.stop_reason = outcome.message
            if attempt < max_login_attempts and (outcome.login_failed or outcome.crashed or outcome.slider_failed):
                _emit(
                    on_event,
                    _event(
                        "batch_retry",
                        RunStatus.RECOVERING_PAGE,
                        account_id=account.id,
                        account_name=account.name,
                        message=f"[{account.id}] 第 {attempt} 次失败，准备重试。",
                    ),
                )
                await _delay_or_cancel(5, stop_event)
                continue
            break

        if outcome is None:
            batch.stop_reason = outcome_message_for(account)
        _merge_batch(batch, outcome)

        # 滑块失败策略：按 on_slider_failure 决定。
        if outcome.slider_failed:
            if policy.on_slider_failure == "stop_all":
                batch.stop_reason = f"[{account.id}] 滑块验证失败且策略为 stop_all，整批停止。"
                break
            elif policy.on_slider_failure == "skip":
                # 标记为跳过，继续下一账号（默认行为）。
                pass
            # retry: 由外层账号级重试循环处理（slider_failed 加入 retry 条件）

        # 人工阻塞策略：stop_all → 整批停止。
        if outcome.need_human and policy.on_manual_block == "stop_all":
            batch.stop_reason = f"[{account.id}] 遇到待人工事件且策略为 stop_all，整批停止。"
            break
        # 登录失败策略：stop_all → 整批停止。
        if (outcome.login_failed or outcome.crashed) and policy.on_login_failure == "stop_all":
            batch.stop_reason = f"[{account.id}] 失败且策略为 stop_all，整批停止。"
            break
        # 账号崩溃重试耗尽后仍失败且策略 stop_all？兜底同链路。
        if outcome.crashed and policy.on_login_failure == "stop_all":
            break

        if position < len(config.enabled_accounts) and not accelerated_stop:
            # 无论成功、登录失败还是滑块失败，都完成当前账号收尾后再切下一个。
            _emit(
                on_event,
                _event(
                    "account_switch",
                    RunStatus.LIST_READY if not outcome.failure_type else RunStatus.STOPPED,
                    account_id=account.id,
                    account_name=account.name,
                    error_type=outcome.failure_type,
                    message=(
                        f"[{account.id}] 处理完成，准备切换到下一个账号。"
                        if not outcome.failure_type
                        else f"[{account.id}] {outcome.failure_type}，准备切换到下一个账号。"
                    ),
                ),
            )
            delay = policy.between_accounts_delay_seconds
            if delay > 0:
                stopped = await _delay_or_cancel(delay, stop_event)
                if stopped:
                    break

    if accelerated_stop or (stop_event is not None and bool(stop_event.is_set())):
        batch.status = RunStatus.STOPPED
        if not batch.stop_reason:
            batch.stop_reason = "收到停止请求，整批收尾。"
    elif batch.status not in (RunStatus.STOPPED,):
        batch.status = RunStatus.COMPLETED
    return batch


def outcome_message_for(account: AccountConfig) -> str:
    return f"[{account.id}] 未能执行。"


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------

def _default_accounts_path() -> Path:
    """默认账号配置路径。

    便携 exe（PyInstaller onefile）下由系统临时目录解压运行，__file__ 不可靠，
    改为以 exe 所在目录的 config/accounts.json 为数据根；源码运行保持原行为，
    即相对当前工作目录的 config/accounts.json。
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "config" / "accounts.json"
    return Path("config") / "accounts.json"


DEFAULT_ACCOUNTS_PATH = _default_accounts_path()


def run_batch(
    *,
    accounts_file: Optional[Union[str, Path]] = None,
    dry_run: bool = False,
    on_event: EventCallback | None = None,
    stop_event: Any = None,
) -> RunSummary:
    """同步批量入口（app.py 批量控制台调用点，保持签名不变）。

    内部以 asyncio.run 驱动异步编排，返回批次汇总 RunSummary。
    """
    _ensure_default_progress_log()
    config = load_accounts(accounts_file)
    return asyncio.run(
        _run_batch_async(config, dry_run=dry_run, on_event=on_event, stop_event=stop_event)
    )


async def run_batch_async(
    config: AccountsConfig,
    *,
    on_event: EventCallback | None = None,
    stop_event: Any = None,
) -> RunSummary:
    """异步批量核心（供 CLI / 测试等 await 场景复用）。"""
    _ensure_default_progress_log()
    return await _run_batch_async(config, dry_run=False, on_event=on_event, stop_event=stop_event)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _print_plan(config: AccountsConfig) -> None:
    """dry-run：不启动 Chrome，只打印每账号执行计划。"""
    print("=" * 60)
    print("MeituanAutoLister 多账号批量 · dry-run 计划")
    print(f"配置文件: {config.source_path}")
    print(f"启用账号: {len(config.enabled_accounts)} 个")
    print("=" * 60)
    for idx, account in enumerate(config.enabled_accounts, start=1):
        categories = _selected_categories(account)
        print(
            f"{idx}. 账号[{account.id}] {account.name}\n"
            f"    端口: {account.cdp_port} | profile: {_resolve_profile(account)}\n"
            f"    登录方式: {account.credential.mode} | 类目数: {len(categories)}"
            f" | 滑块重试: {account.slider_retry}次 | 人工等待: {account.slider_wait_human}s"
        )
        # 说明: categories 为空数组时回退为「全部可勾选类目」（当前 %d 个），等于不限定范围。
        print("    说明: categories 为空数组时按「全部可勾选类目」计（当前 %d 个）。" % len(categories))
    policy = config.policy
    print("-" * 60)
    print(
        "策略: on_login_failure=%s | on_manual_block=%s | on_slider_failure=%s | "
        "崩溃重试=%s次 | 自动重试登录=%s | "
        "账号间延迟=%ss | 整批超时=%smin | 列表标签=%s"
        % (
            policy.on_login_failure,
            policy.on_manual_block,
            policy.on_slider_failure,
            policy.on_account_crash_retry,
            policy.auto_retry_login,
            policy.between_accounts_delay_seconds,
            policy.global_timeout_minutes,
            policy.list_tab,
        )
    )
    print("=" * 60)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m meituan_lister.batch",
        description="多美团账号串行轮换自动上架（无弹窗批量模式）",
    )
    parser.add_argument(
        "--config",
        default=str(DEFAULT_ACCOUNTS_PATH),
        help="多账号配置文件路径（默认 config/accounts.json）",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="只解析配置并打印计划，不启动 Chrome")
    mode.add_argument("--execute", action="store_true", help="正式执行批量任务")
    args = parser.parse_args(argv)

    dry_run = not args.execute  # 未显式指定时默认 dry-run（安全）
    if dry_run:
        config = load_accounts(args.config)
        _print_plan(config)
        return 0

    result = run_batch(accounts_file=args.config)
    print(f"批量结束：状态={result.status.value} 处理={result.processed} 成功={result.done} "
          f"跳过={result.skipped} 失败={result.failed} 待人工={result.need_human}")
    if result.stop_reason:
        print(f"说明：{result.stop_reason}")
    return 0 if result.status == RunStatus.COMPLETED else 2


if __name__ == "__main__":
    raise SystemExit(main())
