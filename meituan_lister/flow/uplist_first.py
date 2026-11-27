"""已下架列表：先点上架，再按弹窗结果决定是否进编辑。"""

from __future__ import annotations

from typing import Any

from meituan_lister.domain.models import ListRow, ProcessResult, UplistOutcome
from meituan_lister.domain.rules import Outcome, ProductStatus
from meituan_lister.flow.repair import repair_in_edit
from meituan_lister.llm.rewriter import TitleRewriter
from meituan_lister.pages import product_list


_QUALIFICATION_BLOCK_TOKENS = ("资质", "许可证", "经营许可", "经营范围", "备案表")


def _is_qualification_block(reason: str) -> bool:
    """资质类失败不能靠改类目解决，直接转人工。"""
    return any(token in (reason or "") for token in _QUALIFICATION_BLOCK_TOKENS)


async def _verify_uplist(page, row: ListRow) -> ProcessResult:
    try:
        current = await product_list.confirm_row_after_save(page, row.row_key)
    except Exception as exc:  # noqa: BLE001
        return ProcessResult(
            title=row.title,
            outcome=Outcome.FAIL,
            message=f"行级上架后校验失败: {exc}",
            extra={"row_key": row.row_key, "stage": "uplist_verify_failed"},
        )
    if current is None:
        return ProcessResult(
            title=row.title,
            outcome=Outcome.DONE,
            message="行级上架成功，商品已离开已下架列表",
        )
    if current.status in (
        ProductStatus.IN_REVIEW,
        ProductStatus.SELLING,
        ProductStatus.APPROVED,
        ProductStatus.SOLD_OUT,
    ):
        return ProcessResult(
            title=row.title,
            outcome=Outcome.SUBMITTED,
            message=f"行级上架后状态={current.status.value}",
        )
    return ProcessResult(
        title=row.title,
        outcome=Outcome.FAIL,
        message=f"行级上架后商品仍在列表，状态={current.status.value}",
    )


async def process_downlist_row(
    page,
    row: ListRow,
    *,
    rewriter: TitleRewriter | None = None,
) -> ProcessResult:
    extra: dict[str, Any] = {"row_key": row.row_key, "phase": "downlist"}

    if row.has_row_uplist:
        try:
            result = await product_list.click_row_uplist_and_read(
                page, title=row.title, row_key=row.row_key
            )
            extra["uplist"] = result.to_dict()
        except Exception as exc:  # noqa: BLE001
            return ProcessResult(
                title=row.title,
                outcome=Outcome.FAIL,
                message=f"行级上架点击失败: {exc}",
                extra={**extra, "stage": "uplist_click_failed"},
            )

        if result.outcome == UplistOutcome.SUCCESS:
            verified = await _verify_uplist(page, row)
            verified.extra.update(extra)
            return verified
        if result.outcome == UplistOutcome.FAILED:
            # 某些弹窗按钮文案是“确 定”，首次关闭可能未命中；进入编辑前再兜底。
            await product_list.close_uplist_modal(page)
            extra["actions"] = [{"field": "行级上架", "action": "failed", "reason": result.reason}]
            if _is_qualification_block(result.reason):
                return ProcessResult(
                    title=row.title,
                    outcome=Outcome.NEED_HUMAN,
                    message=f"行级上架失败（资质阻断），未进入编辑: {result.reason}",
                    extra={**extra, "stage": "uplist_qualification_blocked"},
                )
        else:
            return ProcessResult(
                title=row.title,
                outcome=Outcome.NEED_HUMAN,
                message=f"无法解析上架弹窗: {result.raw_text or '空'}",
                extra={**extra, "stage": "uplist_unknown"},
            )

    try:
        await product_list.click_row_edit(page, title=row.title, row_key=row.row_key)
    except Exception as exc:  # noqa: BLE001
        return ProcessResult(
            title=row.title,
            outcome=Outcome.FAIL,
            message=f"打开编辑页失败: {exc}",
            extra={**extra, "stage": "open_edit_failed"},
        )

    repaired = await repair_in_edit(
        page,
        row,
        phase="downlist",
        rewriter=rewriter,
    )
    repaired.extra.update(extra)
    return repaired


__all__ = ["process_downlist_row"]
