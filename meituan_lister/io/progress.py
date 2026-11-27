"""进度与日志：只作输出，不是商品输入源。"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

import config
from meituan_lister.domain.models import ProcessResult


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def log_line(message: str) -> None:
    line = f"{_now_iso()} {message}"
    print(line)
    try:
        with open(config.RUN_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def _load_progress() -> dict[str, Any]:
    path = config.PROGRESS_FILE
    if not os.path.exists(path):
        return {"results": []}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {"results": []}
        data.setdefault("results", [])
        return data
    except (OSError, json.JSONDecodeError):
        return {"results": []}


def _json_safe(value: Any) -> Any:
    """递归转换进度数据，避免调试对象阻断商品处理。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Enum):
        return _json_safe(value.value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return repr(value)


def append_result(result: ProcessResult) -> None:
    data = _load_progress()
    data["results"].append(
        {
            "time": _now_iso(),
            "title": result.title,
            "outcome": result.outcome.value,
            "leaf": result.leaf,
            "message": result.message,
            "extra": _json_safe(result.extra),
        }
    )
    data["updated_at"] = _now_iso()
    with open(config.PROGRESS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


_TERMINAL_OUTCOMES = frozenset({"done", "submitted", "need_human", "blocked", "skip"})


def handled_row_keys(phase: str) -> set[str]:
    """读取历史中已有结论的 row_key；失败项保留，允许下一轮重试。"""
    data = _load_progress()
    keys: set[str] = set()
    for item in data.get("results", []):
        if not isinstance(item, dict):
            continue
        if str(item.get("outcome", "")) not in _TERMINAL_OUTCOMES:
            continue
        extra = item.get("extra")
        if not isinstance(extra, dict):
            continue
        if str(extra.get("phase", "")) != phase:
            continue
        key = str(extra.get("row_key", "")).strip()
        if key:
            keys.add(key)
    return keys
