"""审核驳回报错扫描、归一化与分类。"""

from __future__ import annotations

import re
import unicodedata
from typing import Iterable

from meituan_lister.domain.models import AuditIssue, AuditIssueCode, DetailScan
from meituan_lister.domain.rules import STACKING_KEYWORD_HINTS
from meituan_lister.pages import selectors as S


_NUMBERED_ITEM_RE = re.compile(r"^\s*(?:\d+[.、)]|[（(]\d+[)）])\s*(.+)$")
_ERROR_SELECTOR = (
    "[class*='_error-message_'], [class*='-error-message_'], "
    ".error-message, .roo-form-item-explain-error, .yyfe-error"
)
_ISSUE_LINE_MARKERS = (
    "触发{",
    "堆砌",
    "蹭词",
    "审核不通过",
    "不符合",
    "不合规",
    "请修改",
    "违规",
    "超出类目经营范围",
    "必填",
    "请填写",
    "不能为空",
    "请选择",
    "失败",
)


def normalize_text(text: str) -> str:
    value = unicodedata.normalize("NFKC", text or "")
    value = value.replace("，", ",").replace("：", ":").replace("；", ";")
    value = re.sub(r"\s+", "", value)
    return value.strip()


def classify_issue_text(text: str) -> AuditIssueCode:
    normalized = normalize_text(text)
    if "商品信息存在堆砌或蹭词" in normalized:
        return AuditIssueCode.STACKING_KEYWORD
    if all(hint in normalized for hint in STACKING_KEYWORD_HINTS):
        return AuditIssueCode.STACKING_KEYWORD
    if "堆砌" in normalized and any(
        token in normalized for token in ("蹭词", "词藻", "关键词", "热搜词")
    ):
        return AuditIssueCode.STACKING_KEYWORD
    if "超出类目经营范围" in normalized:
        return AuditIssueCode.CATEGORY_SCOPE
    if "审核不通过" in normalized:
        return AuditIssueCode.REVIEW_REJECTED
    if any(token in normalized for token in ("必填", "请填写", "不能为空", "请选择")):
        return AuditIssueCode.MISSING_REQUIRED_ATTR
    return AuditIssueCode.UNKNOWN


def parse_audit_text(text: str, *, source: str = "") -> tuple[AuditIssue, ...]:
    """把列表行/编辑页报错文本拆成多条 AuditIssue。"""
    raw_lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    items: list[str] = []
    for line in raw_lines:
        # 一行里可能塞了多个编号报错；先按编号切开再逐条判断。
        segments = re.split(r"\s+(?=(?:\d+[.、)]|[（(]\d+[)）]))", line)
        for segment in segments:
            segment = segment.strip()
            if not segment:
                continue
            match = _NUMBERED_ITEM_RE.match(segment)
            if match:
                items.append(match.group(1).strip())
                continue
            if any(marker in segment for marker in _ISSUE_LINE_MARKERS):
                items.append(segment)

    if not items:
        # 兜底只接受明显像报错的整段文本，绝不把 SPUID/标题/按钮当成报错。
        compact = " ".join((text or "").split())
        if compact and any(marker in compact for marker in _ISSUE_LINE_MARKERS):
            items.append(compact)

    issues: list[AuditIssue] = []
    seen: set[str] = set()
    for item in items:
        normalized = normalize_text(item)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        issues.append(
            AuditIssue(
                code=classify_issue_text(item),
                raw_text=item,
                normalized_text=normalized,
                source=source,
            )
        )
    return tuple(issues)


def dedupe_issues(issues: Iterable[AuditIssue]) -> tuple[AuditIssue, ...]:
    seen: set[str] = set()
    result: list[AuditIssue] = []
    for issue in issues:
        key = issue.normalized_text or normalize_text(issue.raw_text)
        if not key or key in seen:
            continue
        seen.add(key)
        result.append(issue)
    return tuple(result)


def has_stacking_issue(issues: Iterable[AuditIssue]) -> bool:
    return any(issue.code == AuditIssueCode.STACKING_KEYWORD for issue in issues)


def blocking_issues(issues: Iterable[AuditIssue]) -> tuple[AuditIssue, ...]:
    return tuple(issue for issue in issues if issue.blocking)


def issues_summary(issues: Iterable[AuditIssue]) -> str:
    return "；".join(issue.raw_text for issue in issues if issue.raw_text)


async def _scan_visible_error_texts(scope) -> list[str]:
    texts: list[str] = []
    try:
        locator = scope.locator(_ERROR_SELECTOR)
        count = await locator.count()
        for index in range(min(count, 80)):
            item = locator.nth(index)
            try:
                if not await item.is_visible():
                    continue
                text = (await item.inner_text()).strip()
            except Exception:  # noqa: BLE001
                continue
            if text:
                texts.append(text)
    except Exception:  # noqa: BLE001
        pass
    return texts


async def _scan_stacking_text(scope) -> list[str]:
    texts: list[str] = []
    try:
        getter = getattr(scope, "get_by_text", None)
        if getter is None:
            return texts
        locator = getter("商品信息存在堆砌或蹭词", exact=False)
        count = await locator.count()
        for index in range(min(count, 20)):
            item = locator.nth(index)
            try:
                if not await item.is_visible():
                    continue
                text = (await item.inner_text()).strip()
            except Exception:  # noqa: BLE001
                continue
            if text:
                texts.append(text)
    except Exception:  # noqa: BLE001
        pass
    return texts


async def _scan_marker_text(scope, marker: str) -> list[str]:
    """扫描顶部审核意见/修改建议等非标准错误容器。"""
    texts: list[str] = []
    try:
        getter = getattr(scope, "get_by_text", None)
        if getter is None:
            return texts
        locator = getter(marker, exact=False)
        count = await locator.count()
        for index in range(min(count, 12)):
            item = locator.nth(index)
            try:
                if not await item.is_visible():
                    continue
                text = " ".join((await item.inner_text()).split())
            except Exception:  # noqa: BLE001
                continue
            if text and len(text) <= 600:
                texts.append(text)
    except Exception:  # noqa: BLE001
        pass
    return texts


async def scan_edit_audit_issues(
    page,
    frame,
    *,
    row_text: str = "",
    field_scan: DetailScan | None = None,
) -> tuple[AuditIssue, ...]:
    """扫描编辑页全部可见报错，并合并列表行上的审核结果。"""
    issues: list[AuditIssue] = []
    if row_text:
        issues.extend(parse_audit_text(row_text, source="list_row"))

    for scope, source in ((frame, "edit_banner"), (page, "edit_page")):
        for text in await _scan_visible_error_texts(scope):
            issues.extend(parse_audit_text(text, source=source))
        for text in await _scan_stacking_text(scope):
            issues.extend(parse_audit_text(text, source=source))
        for marker in ("审核不通过", "超出类目经营范围", "修改建议", "驳回原因"):
            for text in await _scan_marker_text(scope, marker):
                issues.extend(parse_audit_text(text, source=source))

    if field_scan is not None:
        for field in field_scan.fields:
            for text in field.error_texts:
                issues.extend(parse_audit_text(text, source="field_error"))
            if field.is_red and not field.error_texts:
                issues.append(
                    AuditIssue(
                        code=AuditIssueCode.MISSING_REQUIRED_ATTR,
                        raw_text=f"{field.label or '未命名字段'} 未填写或校验未通过",
                        normalized_text=normalize_text(field.label),
                        field_label=field.label,
                        source="field_error",
                    )
                )

    # 同一文本可能同时出现在顶部和字段级，保留最先出现、来源更具体的一条。
    return dedupe_issues(issues)


__all__ = [
    "normalize_text",
    "classify_issue_text",
    "parse_audit_text",
    "dedupe_issues",
    "has_stacking_issue",
    "blocking_issues",
    "issues_summary",
    "scan_edit_audit_issues",
]
