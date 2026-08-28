"""使用 Windows DPAPI（CURRENT_USER）保护本地登录凭据。"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path


class CredentialError(RuntimeError):
    """凭据读写或解密失败；异常信息不包含明文。"""


def credentials_path(local_app_data: str | None = None) -> Path:
    """返回凭据文件路径，不创建或读取文件。"""
    root = (
        local_app_data
        if local_app_data is not None
        else os.environ.get("LOCALAPPDATA", "")
    )
    return Path(root) / "MeituanAutoLister" / "credentials.json"


def _win32crypt():
    try:
        import win32crypt
    except ImportError as exc:
        raise CredentialError(
            "当前环境缺少 Windows DPAPI 支持，无法保存凭据。"
        ) from exc
    return win32crypt


def save_credentials(account: str, password: str, *, path: Path | None = None) -> None:
    """加密保存账号密码；磁盘文件中不含明文。"""
    if not account or not password:
        raise CredentialError("账号和密码不能为空。")
    target = path or credentials_path()
    try:
        protected = _win32crypt().CryptProtectData(
            json.dumps({"account": account, "password": password}).encode("utf-8"),
            "MeituanAutoLister credentials",
            None,
            None,
            None,
            0,
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(
                {"version": 1, "data": base64.b64encode(protected).decode("ascii")}
            ),
            encoding="utf-8",
        )
    except CredentialError:
        raise
    except OSError as exc:
        raise CredentialError("保存凭据失败。") from exc


def load_credentials(*, path: Path | None = None) -> tuple[str, str] | None:
    """读取并解密凭据；不存在时返回 None，绝不记录明文。"""
    target = path or credentials_path()
    if not target.is_file():
        return None
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
        encrypted = base64.b64decode(payload["data"], validate=True)
        _, raw = _win32crypt().CryptUnprotectData(encrypted, None, None, None, 0)
        decoded = json.loads(raw.decode("utf-8"))
        account, password = decoded.get("account", ""), decoded.get("password", "")
        if not account or not password:
            raise ValueError("incomplete")
        return str(account), str(password)
    except CredentialError:
        raise
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise CredentialError("读取或解密凭据失败。") from exc


def clear_credentials(*, path: Path | None = None) -> bool:
    """删除本地密文文件，返回是否实际删除。"""
    target = path or credentials_path()
    try:
        if not target.is_file():
            return False
        target.unlink()
        return True
    except OSError as exc:
        raise CredentialError("清除凭据失败。") from exc
