"""大模型 API Key 的 Windows DPAPI 本地加密存储。"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path


class LLMCredentialError(RuntimeError):
    """大模型密钥读写失败；异常信息不包含明文。"""


def llm_credentials_path(local_app_data: str | None = None) -> Path:
    root = (
        local_app_data
        if local_app_data is not None
        else os.environ.get("LOCALAPPDATA", "")
    )
    return Path(root) / "MeituanAutoLister" / "llm-credentials.json"


def _win32crypt():
    try:
        import win32crypt
    except ImportError as exc:
        raise LLMCredentialError("当前环境缺少 Windows DPAPI 支持，无法保存大模型 Key。") from exc
    return win32crypt


def save_llm_api_key(api_key: str, *, path: Path | None = None) -> None:
    value = (api_key or "").strip()
    if not value:
        raise LLMCredentialError("API Key 不能为空。")
    target = path or llm_credentials_path()
    try:
        protected = _win32crypt().CryptProtectData(
            value.encode("utf-8"),
            "MeituanAutoLister LLM API Key",
            None,
            None,
            None,
            0,
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps({"version": 1, "data": base64.b64encode(protected).decode("ascii")}),
            encoding="utf-8",
        )
    except LLMCredentialError:
        raise
    except OSError as exc:
        raise LLMCredentialError("保存大模型 Key 失败。") from exc


def load_llm_api_key(*, path: Path | None = None) -> str | None:
    target = path or llm_credentials_path()
    if not target.is_file():
        return None
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
        encrypted = base64.b64decode(payload["data"], validate=True)
        _, raw = _win32crypt().CryptUnprotectData(encrypted, None, None, None, 0)
        value = raw.decode("utf-8").strip()
        return value or None
    except LLMCredentialError:
        raise
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise LLMCredentialError("读取大模型 Key 失败。") from exc


def clear_llm_api_key(*, path: Path | None = None) -> bool:
    target = path or llm_credentials_path()
    try:
        if not target.is_file():
            return False
        target.unlink()
        return True
    except OSError as exc:
        raise LLMCredentialError("清除大模型 Key 失败。") from exc
