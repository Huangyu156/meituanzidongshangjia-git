"""大模型接口配置与密钥读取。

接口按 OpenAI 兼容的 Chat Completions 设计，但 Base URL、模型和鉴权方式
均可配置，不把任何供应商写死。
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from meituan_lister.security.llm_credentials import load_llm_api_key


def _project_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def llm_config_path() -> Path:
    return _project_root() / "config" / "llm.json"


def llm_example_path() -> Path:
    return _project_root() / "config" / "llm.example.json"


@dataclass(frozen=True)
class LLMConfig:
    enabled: bool = False
    base_url: str = "https://api.openai.com/v1"
    model: str = "gpt-4.1-mini"
    auth_mode: str = "bearer"
    timeout_seconds: float = 30.0
    max_retries: int = 2
    temperature: float = 0.2
    max_title_chars: int = 45
    reasoning_effort: str = ""
    api_key: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.enabled and self.base_url.strip() and self.model.strip() and self.api_key.strip())

    def without_secret(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "base_url": self.base_url,
            "model": self.model,
            "auth_mode": self.auth_mode,
            "timeout_seconds": self.timeout_seconds,
            "max_retries": self.max_retries,
            "temperature": self.temperature,
            "max_title_chars": self.max_title_chars,
            "reasoning_effort": self.reasoning_effort,
        }


def _as_bool(value: Any, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def _as_float(value: Any, default: float, minimum: float, maximum: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return min(maximum, max(minimum, parsed))


def _as_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return min(maximum, max(minimum, parsed))


def load_llm_config(path: Path | None = None) -> LLMConfig:
    """读取非敏感配置，并从环境变量/DPAPI 补 API Key。"""
    target = path or llm_config_path()
    raw: dict[str, Any] = {}
    if target.is_file():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw = loaded
        except (OSError, json.JSONDecodeError):
            raw = {}

    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        try:
            api_key = load_llm_api_key() or ""
        except Exception:  # noqa: BLE001 - 缺少 DPAPI 不应阻塞启动
            api_key = ""

    auth_mode = str(raw.get("auth_mode", "bearer")).strip().lower()
    if auth_mode not in {"bearer", "api-key"}:
        auth_mode = "bearer"
    reasoning_effort = str(raw.get("reasoning_effort", "")).strip().lower()
    if reasoning_effort not in {"", "none", "low", "medium", "high"}:
        reasoning_effort = ""

    return LLMConfig(
        enabled=_as_bool(raw.get("enabled"), False),
        base_url=str(raw.get("base_url", "https://api.openai.com/v1")).strip()
        or "https://api.openai.com/v1",
        model=str(raw.get("model", "gpt-4.1-mini")).strip() or "gpt-4.1-mini",
        auth_mode=auth_mode,
        timeout_seconds=_as_float(raw.get("timeout_seconds"), 30.0, 5.0, 120.0),
        max_retries=_as_int(raw.get("max_retries"), 2, 0, 5),
        temperature=_as_float(raw.get("temperature"), 0.2, 0.0, 2.0),
        max_title_chars=_as_int(raw.get("max_title_chars"), 45, 10, 45),
        reasoning_effort=reasoning_effort,
        api_key=api_key,
    )


def save_llm_config(config: LLMConfig, path: Path | None = None) -> None:
    """只保存非敏感配置；API Key 由 DPAPI 单独保存。"""
    target = path or llm_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(config.without_secret(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def with_api_key(config: LLMConfig, api_key: str) -> LLMConfig:
    return replace(config, api_key=(api_key or "").strip())
