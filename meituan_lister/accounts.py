"""多账号配置文件读取与校验（accounts.json）。

读取 config/accounts.json（可显式指定其它路径），按字段契约（团队共识
N12）校验后返回结构化的 AccountsConfig：

- 账号：id / name / enabled / profile_dir / cdp_port / categories /
  credential.mode / after_account_delay_seconds
- 策略：on_login_failure / on_manual_block / on_account_crash_retry /
  between_accounts_delay_seconds / global_timeout_minutes / list_tab

约定：
- profile_dir 支持 %LOCALAPPDATA% 等环境变量展开（os.path.expandvars，
  不做 shell 求值）；相对路径原样保留，交由 launcher 按工作目录解析。
- 明文口令一律不进 JSON：凭据只声明来源模式（profile / autofill /
  browser_saved / manual），密码本体走 Windows DPAPI。
- 校验严格：未知字段、缺失必填、取值越界都抛 ValueError（中文说明），
  调用方按「失败不阻塞整批」策略决定跳过或中止。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Optional, Union, cast

CredentialMode = Literal["profile", "autofill", "browser_saved", "manual"]
LoginFailureAction = Literal["skip", "stop_all", "retry"]
ManualBlockAction = Literal["skip", "stop_all"]
SliderFailureAction = Literal["skip", "stop_all", "retry"]

# 默认账号配置文件位置（相对当前工作目录）。
DEFAULT_ACCOUNTS_PATH = Path("config") / "accounts.json"

_CREDENTIAL_MODES: tuple[str, ...] = ("profile", "autofill", "browser_saved", "manual")
_LOGIN_FAILURE_ACTIONS: tuple[str, ...] = ("skip", "stop_all", "retry")
_MANUAL_BLOCK_ACTIONS: tuple[str, ...] = ("skip", "stop_all")
_DEFAULT_LIST_TAB = "已下架"

_ACCOUNT_FIELDS: set[str] = {
    "id",
    "name",
    "enabled",
    "profile_dir",
    "cdp_port",
    "categories",
    "credential",
    "after_account_delay_seconds",
    "slider_retry",
    "slider_wait_human",
}
_POLICY_FIELDS: set[str] = {
    "on_login_failure",
    "on_manual_block",
    "on_account_crash_retry",
    "between_accounts_delay_seconds",
    "global_timeout_minutes",
    "list_tab",
    "on_slider_failure",
    "auto_retry_login",
    # 旧版本定时字段：仅保留读取兼容，v1.4.0 起不再执行。
    "schedule_enabled",
    "schedule_cron",
}
_CREDENTIAL_FIELDS: set[str] = {"mode"}


@dataclass(frozen=True)
class CredentialSettings:
    """凭据来源声明（密码本体不入 JSON，走 DPAPI / 浏览器保存）。"""

    mode: CredentialMode = "profile"


@dataclass(frozen=True)
class PolicyConfig:
    """整批运行策略（批次级）。"""

    on_login_failure: LoginFailureAction = "skip"
    on_manual_block: ManualBlockAction = "skip"
    on_account_crash_retry: int = 2
    between_accounts_delay_seconds: int = 60
    global_timeout_minutes: int = 240
    list_tab: str = _DEFAULT_LIST_TAB
    on_slider_failure: SliderFailureAction = "skip"
    auto_retry_login: bool = True
    # deprecated：兼容旧 accounts.json，程序不再读取执行。
    schedule_enabled: bool = False
    schedule_cron: str = ""


@dataclass(frozen=True)
class AccountConfig:
    """单个账号配置（profile_dir 已做 %LOCALAPPDATA% 展开）。"""

    id: str
    name: str
    enabled: bool = True
    profile_dir: str = ""
    cdp_port: int = 9222
    categories: tuple[str, ...] = ()
    credential: CredentialSettings = field(default_factory=CredentialSettings)
    after_account_delay_seconds: int = 0
    slider_retry: int = 3
    slider_wait_human: int = 30


@dataclass(frozen=True)
class AccountsConfig:
    """完整配置：账号队列 + 整批策略。"""

    accounts: tuple[AccountConfig, ...]
    policy: PolicyConfig = field(default_factory=PolicyConfig)
    source_path: Path = field(default_factory=lambda: DEFAULT_ACCOUNTS_PATH)

    @property
    def enabled_accounts(self) -> tuple[AccountConfig, ...]:
        return tuple(account for account in self.accounts if account.enabled)


# ---------------------------------------------------------------- 校验辅助


def _as_mapping(value: Any, where: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{where} 必须是 JSON 对象，实际是 {type(value).__name__}")
    return value


def _check_unknown_fields(node: dict, known: set[str], where: str) -> None:
    unknown = sorted(set(node) - known)
    if unknown:
        raise ValueError(
            f"{where} 存在未知字段: {', '.join(unknown)}"
            f"（支持: {', '.join(sorted(known))}）"
        )


def _non_blank_str(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{where} 必须是非空字符串")
    return value.strip()


def _non_negative_int(
    value: Any, where: str, minimum: int = 0, maximum: Optional[int] = None
) -> int:
    # 宽容纯数字字符串（历史 GUI 曾把 cdp_port 存成 str），转回 int。
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{where} 必须是整数，实际是 {type(value).__name__}（{value!r}）")
    if value < minimum or (maximum is not None and value > maximum):
        limit = f"{minimum}~{maximum}" if maximum is not None else f">={minimum}"
        raise ValueError(f"{where} 超出范围 {limit}: {value}")
    return value


# ---------------------------------------------------------------- 解析函数


def _parse_credential(value: Any, where: str) -> CredentialSettings:
    node = _as_mapping(value, where)
    _check_unknown_fields(node, _CREDENTIAL_FIELDS, where)
    mode = _non_blank_str(node.get("mode", "profile"), f"{where}.mode")
    if mode not in _CREDENTIAL_MODES:
        raise ValueError(
            f"{where}.mode 取值不合法: {mode!r}"
            f"（支持: {' / '.join(_CREDENTIAL_MODES)}）"
        )
    return CredentialSettings(mode=cast(CredentialMode, mode))


def _parse_account(node: Any, index: int) -> AccountConfig:
    where = f"accounts[{index}]"
    item = _as_mapping(node, where)
    _check_unknown_fields(item, _ACCOUNT_FIELDS, where)

    account_id = _non_blank_str(item.get("id"), f"{where}.id")
    name = (
        _non_blank_str(item["name"], f"{where}.name")
        if "name" in item and item["name"] is not None
        else account_id
    )

    enabled = item.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError(f"{where}.enabled 必须是布尔值，实际是 {type(enabled).__name__}")

    # profile_dir 留空=自动派生目录；非空时允许环境变量展开。
    raw_profile = item.get("profile_dir", "")
    if isinstance(raw_profile, str):
        profile_dir = os.path.expandvars(raw_profile)
    else:
        raise ValueError(f"{where}.profile_dir 必须是字符串")
    # 空字符串合法：不会抛 _non_blank_str

    cdp_port = _non_negative_int(
        item.get("cdp_port", 9222),
        f"{where}.cdp_port",
        minimum=1,
        maximum=65535,
    )

    categories_raw = item.get("categories", [])
    if not isinstance(categories_raw, list):
        raise ValueError(f"{where}.categories 必须是数组")
    categories = tuple(
        _non_blank_str(category, f"{where}.categories[{pos}]")
        for pos, category in enumerate(categories_raw)
    )

    credential = _parse_credential(
        item.get("credential") or {"mode": "profile"}, f"{where}.credential"
    )

    after_delay = _non_negative_int(
        item.get("after_account_delay_seconds", 0),
        f"{where}.after_account_delay_seconds",
    )

    slider_retry = _non_negative_int(
        item.get("slider_retry", 3),
        f"{where}.slider_retry",
        minimum=0,
        maximum=10,
    )
    slider_wait_human = _non_negative_int(
        item.get("slider_wait_human", 30),
        f"{where}.slider_wait_human",
        minimum=0,
        maximum=300,
    )

    return AccountConfig(
        id=account_id,
        name=name,
        enabled=enabled,
        profile_dir=profile_dir,
        cdp_port=cdp_port,
        categories=categories,
        credential=credential,
        after_account_delay_seconds=after_delay,
        slider_retry=slider_retry,
        slider_wait_human=slider_wait_human,
    )


def _parse_policy(value: Any) -> PolicyConfig:
    if value is None:
        return PolicyConfig()
    node = _as_mapping(value, "policy")
    _check_unknown_fields(node, _POLICY_FIELDS, "policy")

    on_login_failure = node.get("on_login_failure", "skip")
    if on_login_failure not in _LOGIN_FAILURE_ACTIONS:
        raise ValueError(
            f"policy.on_login_failure 取值不合法: {on_login_failure!r}"
            f"（支持: {' / '.join(_LOGIN_FAILURE_ACTIONS)}）"
        )
    on_manual_block = node.get("on_manual_block", "skip")
    if on_manual_block not in _MANUAL_BLOCK_ACTIONS:
        raise ValueError(
            f"policy.on_manual_block 取值不合法: {on_manual_block!r}"
            f"（支持: {' / '.join(_MANUAL_BLOCK_ACTIONS)}）"
        )

    on_slider_failure = node.get("on_slider_failure", "skip")
    if on_slider_failure not in ("skip", "stop_all", "retry"):
        raise ValueError(
            f"policy.on_slider_failure 取值不合法: {on_slider_failure!r}"
            f"（支持: skip / stop_all / retry）"
        )

    auto_retry_login = node.get("auto_retry_login", True)
    if not isinstance(auto_retry_login, bool):
        raise ValueError(
            f"policy.auto_retry_login 必须是布尔值，实际是 {type(auto_retry_login).__name__}"
        )

    schedule_enabled = node.get("schedule_enabled", False)
    if not isinstance(schedule_enabled, bool):
        raise ValueError(
            f"policy.schedule_enabled 必须是布尔值，实际是 {type(schedule_enabled).__name__}"
        )

    schedule_cron = node.get("schedule_cron", "")
    if not isinstance(schedule_cron, str):
        raise ValueError(
            f"policy.schedule_cron 必须是字符串，实际是 {type(schedule_cron).__name__}"
        )

    return PolicyConfig(
        on_login_failure=cast(LoginFailureAction, on_login_failure),
        on_manual_block=cast(ManualBlockAction, on_manual_block),
        on_account_crash_retry=_non_negative_int(
            node.get("on_account_crash_retry", 2), "policy.on_account_crash_retry"
        ),
        between_accounts_delay_seconds=_non_negative_int(
            node.get("between_accounts_delay_seconds", 60),
            "policy.between_accounts_delay_seconds",
        ),
        global_timeout_minutes=_non_negative_int(
            node.get("global_timeout_minutes", 240),
            "policy.global_timeout_minutes",
            minimum=1,
        ),
        list_tab=_non_blank_str(
            node.get("list_tab", _DEFAULT_LIST_TAB), "policy.list_tab"
        ),
        on_slider_failure=cast(SliderFailureAction, on_slider_failure),
        auto_retry_login=auto_retry_login,
        schedule_enabled=schedule_enabled,
        schedule_cron=schedule_cron,
    )


# ---------------------------------------------------------------- 入口


def load_accounts(path: Optional[Union[str, Path]] = None) -> AccountsConfig:
    """读取并校验账号配置。

    参数:
        path: 配置文件路径；缺省使用 config/accounts.json（相对当前工作目录）。

    返回:
        AccountsConfig（账号队列 + 整批策略）。

    异常:
        ValueError: 文件缺失、JSON 损坏、结构不合法或字段取值非法，
            消息均为中文说明；由调用方按策略决定跳过或中止。
    """
    cfg_path = Path(path) if path is not None else DEFAULT_ACCOUNTS_PATH
    if not cfg_path.exists():
        raise ValueError(
            f"账号配置文件不存在: {cfg_path}；"
            f"可参照 {DEFAULT_ACCOUNTS_PATH.parent / 'accounts.example.json'} 创建"
        )
    try:
        text = cfg_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"账号配置文件读取失败: {cfg_path}: {exc}") from exc
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"账号配置 JSON 解析失败: {cfg_path}"
            f"（第 {exc.lineno} 行第 {exc.colno} 列: {exc.msg}）"
        ) from exc

    root = _as_mapping(raw, "配置文件顶层")
    _check_unknown_fields(root, {"accounts", "policy"}, "配置文件顶层")

    accounts_raw = root.get("accounts")
    if not isinstance(accounts_raw, list):
        raise ValueError("配置文件顶层 accounts 必须是数组")
    if not accounts_raw:
        raise ValueError("accounts 不能为空数组：至少需要一个账号")

    accounts: list[AccountConfig] = []
    seen_ids: set[str] = set()
    for index, node in enumerate(accounts_raw):
        account = _parse_account(node, index)
        if account.id in seen_ids:
            raise ValueError(f"账号 id 重复: {account.id!r}（必须唯一）")
        seen_ids.add(account.id)
        accounts.append(account)

    policy = _parse_policy(root.get("policy"))
    return AccountsConfig(accounts=tuple(accounts), policy=policy, source_path=cfg_path)
