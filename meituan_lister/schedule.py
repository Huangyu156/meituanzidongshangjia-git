"""内置定时任务模块。

依据 accounts.json 中的 policy.schedule_enabled + policy.schedule_cron，
在应用内按 cron 表达式触发批量执行，无需依赖 Windows 任务计划程序。

设计要点：
- 使用 croniter 解析 cron 表达式（pip install croniter），纯 Python 实现，无系统依赖。
- 单线程 asyncio 定时器，不与 batch.py 的 asyncio.run 冲突。
- 通过 on_event 回调向 GUI 报告定时状态。
- 支持停止/暂停：stop_event 置位后退出等待循环。
- 与 batch.py 共享同一套 AccountsConfig 和 run_batch 入口。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional, Union

from meituan_lister.accounts import AccountsConfig, load_accounts
from meituan_lister.batch import run_batch
from meituan_lister.domain.models import RunEvent, RunStatus

EventCallback = Callable[[RunEvent], Any]

# 定时轮询间隔（秒）：每 N 秒检查一次是否需要触发。
_POLL_INTERVAL = 30

# 定时任务最小间隔（秒）：距上次触发不足此间隔时跳过（防重复触发）。
_MIN_TRIGGER_INTERVAL = 120


class ScheduleState:
    """定时任务状态跟踪。"""

    def __init__(self) -> None:
        self.enabled: bool = False
        self.cron_expr: str = ""
        self.last_trigger: float = 0.0  # time.monotonic()
        self.next_trigger: float = 0.0
        self.running: bool = False
        self._stop_event: Optional[asyncio.Event] = None
        self._task: Optional[asyncio.Task[None]] = None

    def is_active(self) -> bool:
        return self.enabled and self._task is not None and not self._task.done()


_schedule_state = ScheduleState()


def _emit_event(
    on_event: EventCallback | None,
    kind: str,
    message: str,
    *,
    status: RunStatus = RunStatus.LIST_READY,
) -> None:
    if on_event is None:
        return
    try:
        on_event(RunEvent(kind=kind, status=status, message=message))
    except Exception:  # noqa: BLE001
        pass


def _parse_cron(cron_expr: str) -> Any:
    """解析 cron 表达式，返回 croniter 对象；失败返回 None。"""
    try:
        from croniter import croniter  # noqa: F811
    except ImportError:
        raise ImportError(
            "定时任务需要 croniter 库，请执行: pip install croniter"
        ) from None
    try:
        return croniter(cron_expr, time.localtime(time.time()))
    except (ValueError, KeyError) as exc:
        raise ValueError(f"cron 表达式不合法: {cron_expr!r}（{exc}）") from exc


async def _schedule_loop(
    config: AccountsConfig,
    *,
    dry_run: bool = False,
    on_event: EventCallback | None = None,
    stop_event: Any = None,
) -> None:
    """定时任务主循环：持续检查 cron 触发时机，触发时执行 run_batch。"""
    cron_expr = config.policy.schedule_cron
    if not cron_expr:
        _emit_event(on_event, "schedule_error", "未配置 schedule_cron，定时任务已停止。")
        return

    try:
        cron = _parse_cron(cron_expr)
    except (ImportError, ValueError) as exc:
        _emit_event(on_event, "schedule_error", str(exc))
        return

    _schedule_state.enabled = True
    _schedule_state.cron_expr = cron_expr
    _schedule_state.next_trigger = cron.get_next(ret_type=float)
    _emit_event(
        on_event,
        "schedule_started",
        f"定时任务已启动，cron={cron_expr}，下次触发={time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(_schedule_state.next_trigger))}",
    )

    while True:
        # 停止信号检查。
        if stop_event is not None and bool(stop_event.is_set()):
            _emit_event(on_event, "schedule_stopped", "定时任务收到停止信号。")
            break
        if not _schedule_state.enabled:
            _emit_event(on_event, "schedule_paused", "定时任务已暂停。")
            break

        now = time.time()
        if now >= _schedule_state.next_trigger:
            elapsed = time.monotonic() - _schedule_state.last_trigger
            if elapsed >= _MIN_TRIGGER_INTERVAL:
                _schedule_state.last_trigger = time.monotonic()
                _schedule_state.running = True
                _emit_event(
                    on_event,
                    "schedule_trigger",
                    f"定时触发：{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now))}",
                )

                try:
                    summary = run_batch(
                        accounts_file=str(config.source_path),
                        dry_run=dry_run,
                        on_event=on_event,
                        stop_event=stop_event,
                    )
                    _emit_event(
                        on_event,
                        "schedule_completed",
                        f"定时任务完成：处理={summary.processed} 成功={summary.done} "
                        f"失败={summary.failed} 状态={summary.status.value}",
                    )
                except Exception as exc:  # noqa: BLE001
                    _emit_event(
                        on_event,
                        "schedule_error",
                        f"定时任务执行异常：{type(exc).__name__}: {exc}",
                    )
                finally:
                    _schedule_state.running = False

            # 计算下一次触发。
            try:
                cron = _parse_cron(cron_expr)
                _schedule_state.next_trigger = cron.get_next(ret_type=float)
            except Exception:  # noqa: BLE001
                _emit_event(on_event, "schedule_error", "计算下次触发时间失败，定时任务已停止。")
                break

        await asyncio.sleep(_POLL_INTERVAL)

    _schedule_state.enabled = False
    _schedule_state._task = None


def start_schedule(
    config: AccountsConfig,
    *,
    dry_run: bool = False,
    on_event: EventCallback | None = None,
    stop_event: Any = None,
) -> None:
    """启动定时任务（非阻塞，在后台事件循环中运行）。

    参数:
        config: 账号配置（含 policy.schedule_cron）。
        dry_run: 仅打印计划，不启动 Chrome。
        on_event: 事件回调（供 GUI 更新状态）。
        stop_event: 停止信号（threading.Event 或 asyncio.Event）。
    """
    if _schedule_state.is_active():
        _emit_event(on_event, "schedule_warn", "定时任务已在运行中，忽略重复启动。")
        return

    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

    _schedule_state._task = loop.create_task(
        _schedule_loop(
            config,
            dry_run=dry_run,
            on_event=on_event,
            stop_event=stop_event,
        )
    )


def stop_schedule() -> None:
    """停止定时任务。"""
    _schedule_state.enabled = False
    _emit_event(None, "schedule_stop", "定时任务停止请求已发出。")


def schedule_status() -> dict:
    """返回定时任务当前状态（供 GUI 轮询）。"""
    return {
        "enabled": _schedule_state.enabled,
        "running": _schedule_state.running,
        "cron": _schedule_state.cron_expr,
        "next_trigger": (
            time.strftime(
                "%Y-%m-%d %H:%M:%S",
                time.localtime(_schedule_state.next_trigger),
            )
            if _schedule_state.next_trigger
            else ""
        ),
    }


__all__ = [
    "start_schedule",
    "stop_schedule",
    "schedule_status",
    "ScheduleState",
]