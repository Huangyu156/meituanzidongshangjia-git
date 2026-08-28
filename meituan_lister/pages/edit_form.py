"""编辑页：先保存暴露必填 → 按校验填充 → 再保存。"""

from __future__ import annotations

import asyncio
import re

from playwright.async_api import FrameLocator, Page

from meituan_lister.domain.models import CategoryPath, DetailScan, FieldProbe, ProcessingDecision
from meituan_lister.domain.rules import (
    DEFAULT_FIELD_VALUE,
    DELIVERY_DEFAULT,
    ORIGIN_TYPE,
    target_category_for_title,
)
from meituan_lister.pages import selectors as S

# 明确允许自动填“详见包装”的安全字段。
_SAFE_AUTOFILL_TOKENS = (
    "包装说明",
    "详见包装",
    "产品名称",
    "批准文号",
    "生产企业",
    "生产厂家",
    "生产厂商",
    "使用方法",
    "使用说明",
    "用法用量",
    "有效期",
    "贮藏",
    "储藏",
    "储存",
    "产品储存条件",
    "储存条件",
    "温馨提示",
    "package_note",
    "package-note",
    "packagenote",
)

# UPC/条形码由商品规格维护：既不自动填写，也不作为当前流程的阻断条件。
_IGNORED_SPEC_FIELD_TOKENS = (
    "upc",
    "条码",
    "条形码",
    "69码",
    "barcode",
)

# 品牌是选择型属性，不向文本框编造品牌名；空值时选择“国产”。
_BRAND_FALLBACK = "国产"


class BlockedError(RuntimeError):
    """存在当前流程不能安全处理的硬阻断。"""


class ManualRequiredError(RuntimeError):
    """遇到未知必填，需人工处理。"""


def classify_control(metadata: dict) -> str:
    """按不可写优先级对详情控件分类。"""
    tag = str(metadata.get("tag", "")).lower()
    input_type = str(metadata.get("type", "")).lower()
    classes = str(metadata.get("classes", "")).lower()
    placeholder = str(metadata.get("placeholder", ""))
    role = str(metadata.get("role", "")).lower()
    if metadata.get("readonly") or metadata.get("disabled"):
        return "readonly"
    if input_type == "file" or "upload" in classes:
        return "upload"
    if input_type == "radio" or role == "radio":
        return "radio"
    if input_type == "checkbox" or role == "checkbox":
        return "checkbox"
    if "cascader" in classes:
        return "cascader"
    if placeholder == "请选择" or role in {"combobox", "listbox"} or any(
        token in classes for token in ("selector", "select", "dropdown")
    ):
        return "select"
    if tag == "textarea":
        return "textarea"
    if tag == "input" and input_type in {"", "text", "search", "number"}:
        return "text"
    return "unknown"


def _is_ignored_spec_field(label: str) -> bool:
    blob = re.sub(r"[\s_\-]+", "", (label or "").lower())
    return any(re.sub(r"[\s_\-]+", "", token.lower()) in blob for token in _IGNORED_SPEC_FIELD_TOKENS)


async def scan_detail_fields(
    frame: FrameLocator,
    product_key: str = "",
    title: str = "",
) -> DetailScan:
    """只读扫描详情属性控件，不触发点击、填写或保存。"""
    raw_fields = await frame.locator(S.DETAIL_FIELD_GROUP).evaluate_all(
        """(groups) => groups.map((group, index) => {
          const visible = (node) => {
            if (!node) return false;
            const style = window.getComputedStyle(node);
            const rect = node.getBoundingClientRect();
            return style.display !== 'none' && style.visibility !== 'hidden'
              && rect.width > 0 && rect.height > 0;
          };
          const labelNode = group.querySelector('label.control-label, label, [class*="requiredLabel"]');
          const control = group.querySelector(
            'input:not([type="hidden"]), textarea, [role="radio"], [role="checkbox"], '
            + '[class*="cascader"], [class*="selector"], [class*="select"], [class*="upload"]'
          );
          const errors = [...group.querySelectorAll(
            '[class*="error-message"], [class*="_error-message"], '
            + '.roo-form-item-explain-error, .roo-form-item-explain, .yyfe-error'
          )].filter(visible);
          const metadata = control ? {
            tag: control.tagName.toLowerCase(),
            type: control.getAttribute('type') || '',
            classes: control.className || '',
            placeholder: control.getAttribute('placeholder') || '',
            role: control.getAttribute('role') || '',
            readonly: control.readOnly || control.hasAttribute('readonly'),
            disabled: control.disabled || control.hasAttribute('disabled'),
          } : {};
          const value = control
            ? ('value' in control ? control.value : (control.innerText || control.textContent || ''))
            : '';
          return {
            label: (labelNode && (labelNode.innerText || labelNode.textContent) || '').replace(/\\s+/g, ' ').trim(),
            metadata,
            value: String(value || '').trim(),
            placeholder: metadata.placeholder || '',
            is_red: group.classList.contains('has-error')
              || !!group.querySelector('.form-group-content.has-error') || errors.length > 0,
            error_texts: errors.map((node) => (node.innerText || node.textContent || '').trim()).filter(Boolean),
            selector_hint: `detail-field:${index}`,
          };
        })"""
    )
    fields = tuple(
        FieldProbe(
            label=str(item.get("label", "")),
            control_type=classify_control(item.get("metadata") or {}),
            value=str(item.get("value", "")),
            placeholder=str(item.get("placeholder", "")),
            is_red=bool(item.get("is_red")),
            error_texts=tuple(str(text) for text in item.get("error_texts", ())),
            selector_hint=str(item.get("selector_hint", "")),
        )
        for item in raw_fields
    )
    current_category = None
    try:
        category_value = await frame.locator(S.CATEGORY_INPUT).first.input_value()
        current_category = CategoryPath.parse(category_value)
    except Exception:  # noqa: BLE001
        pass
    return DetailScan(
        product_key=product_key,
        title=title,
        current_category=current_category,
        target_category=target_category_for_title(title) if title else None,
        fields=fields,
    )


def resolve_required_field_label(
    aria_label: str = "",
    placeholder: str = "",
    row_label: str = "",
) -> str:
    """优先使用同一表单行标签，避免把通用输入提示误当字段名。"""
    row_label = " ".join((row_label or "").split())
    if row_label:
        return row_label

    aria_label = " ".join((aria_label or "").split())
    if aria_label:
        return aria_label

    placeholder = " ".join((placeholder or "").split())
    generic_hints = (
        "仅支持输入",
        "请输入",
        "最多输入",
        "请填写",
    )
    if placeholder and not any(hint in placeholder for hint in generic_hints):
        return placeholder
    return ""


def classify_required_field(label: str, name: str = "") -> str:
    """对必填字段做安全分级。

    返回值：
    - ignored: UPC/条形码/品牌由规格或单独的选择逻辑处理
    - safe_autofill: 其他文本必填统一允许填入“详见包装”
    """
    blob = f"{label or ''} {name or ''}".strip().lower()
    compact = re.sub(r"[\s_\-]+", "", blob)

    for token in _IGNORED_SPEC_FIELD_TOKENS:
        token_l = token.lower()
        if token_l in blob or re.sub(r"[\s_\-]+", "", token_l) in compact:
            return "ignored"

    for token in ("品牌", "brand"):
        token_l = token.lower()
        if token_l in blob or re.sub(r"[\s_\-]+", "", token_l) in compact:
            return "ignored"

    for token in _SAFE_AUTOFILL_TOKENS:
        token_l = token.lower()
        if token_l in blob or re.sub(r"[\s_\-]+", "", token_l) in compact:
            return "safe_autofill"

    return "safe_autofill"


async def trigger_validation(frame: FrameLocator) -> None:
    """点一次保存，让表单报出空必填项。"""
    btn = frame.locator(S.SAVE_BUTTON).first
    await btn.wait_for(state="visible", timeout=15000)
    await btn.click()
    await _short_wait(frame)


async def fill_required(
    frame: FrameLocator,
    scan: DetailScan | None = None,
) -> tuple[ProcessingDecision, ...]:
    """只处理结构化扫描中实际标红且安全可写的字段。"""
    if scan is None:
        scan = await scan_detail_fields(frame)
    decisions: list[ProcessingDecision] = []

    for field in scan.fields:
        if not field.is_red:
            continue
        if _is_ignored_spec_field(field.label):
            decisions.append(ProcessingDecision(field.label, "skip_spec_field"))
            continue
        if "品牌" in field.label and field.is_red and not field.value.strip():
            try:
                index = int(field.selector_hint.rsplit(":", 1)[1])
                group = frame.locator(S.DETAIL_FIELD_GROUP).nth(index)
                control = group.locator(
                    "input:not([type='hidden']), textarea"
                ).first
                await control.fill(_BRAND_FALLBACK)
                decisions.append(ProcessingDecision(field.label, "fill", _BRAND_FALLBACK))
            except Exception as exc:  # noqa: BLE001
                decisions.append(ProcessingDecision(field.label, "fill_failed", str(exc)))
            continue
        if field.value.strip():
            decisions.append(ProcessingDecision(field.label, "keep_existing"))
            continue
        if field.control_type not in {"text", "textarea", "unknown"}:
            decisions.append(
                ProcessingDecision(field.label, "skip_non_text_control", field.control_type)
            )
            continue
        if field.control_type == "unknown" and not any(
            token in field.placeholder for token in ("请输入", "请填写", "输入")
        ):
            decisions.append(
                ProcessingDecision(field.label, "skip_unknown_control", field.control_type)
            )
            continue
        try:
            index = int(field.selector_hint.rsplit(":", 1)[1])
            group = frame.locator(S.DETAIL_FIELD_GROUP).nth(index)
            control = group.locator("input:not([type='hidden']), textarea").first
            value = _BRAND_FALLBACK if "品牌" in field.label else DEFAULT_FIELD_VALUE
            await control.fill(value)
            decisions.append(ProcessingDecision(field.label, "fill", value))
        except Exception as exc:  # noqa: BLE001
            decisions.append(ProcessingDecision(field.label, "fill_failed", str(exc)))

    return tuple(decisions)


async def select_origin_domestic(
    frame: FrameLocator,
    scan: DetailScan | None = None,
) -> None:
    """按详情扫描结果定位产地类型，并选择“国产”。"""
    field_index: int | None = None
    if scan is not None:
        for field in scan.fields:
            if field.label == "产地类型":
                try:
                    field_index = int(field.selector_hint.rsplit(":", 1)[1])
                except (TypeError, ValueError):
                    field_index = None
                break

    if field_index is None:
        raise ManualRequiredError(
            "详情页字段扫描未发现‘产地类型’字段；未执行保存。"
        )

    target_group = frame.locator(S.DETAIL_FIELD_GROUP).nth(field_index)
    input_box = target_group.locator("input[placeholder='请选择']").first
    if await input_box.count() == 0:
        raise ManualRequiredError(
            f"详情页已扫描到‘产地类型’，但字段组 {field_index} 没有下拉输入框；未执行保存。"
        )
    await input_box.wait_for(state="visible", timeout=5000)
    current = (await input_box.input_value()).strip()
    if current == ORIGIN_TYPE:
        return

    await input_box.click(timeout=3000, force=True)
    option = frame.locator(S.ORIGIN_OPTION).filter(has_text=ORIGIN_TYPE).first
    await option.wait_for(state="visible", timeout=5000)
    await option.click(timeout=3000, force=True)
    await asyncio.sleep(0.2)

    if (await input_box.input_value()).strip() != ORIGIN_TYPE:
        raise ManualRequiredError("产地类型下拉已操作，但当前值不是‘国产’；未执行保存。")


async def _group_has_validation_error(group) -> bool:
    """判断字段组是否显示保存校验错误。"""
    return bool(
        await group.evaluate(
            """(row) => {
              if (row.classList.contains('has-error')) return true;
              const content = row.querySelector('.form-group-content');
              if (content && content.classList.contains('has-error')) return true;
              const errors = row.querySelectorAll(
                '[class*="error-message"], [class*="_error-message"], '
                + '.roo-form-item-explain-error, .roo-form-item-explain, .yyfe-error'
              );
              return [...errors].some((node) => {
                const style = window.getComputedStyle(node);
                const text = (node.innerText || node.textContent || '').trim();
                return style.display !== 'none' && style.visibility !== 'hidden'
                  && (text.length > 0 || node.classList.contains('yyfe-error'));
              });
            }"""
        )
    )


async def _ensure_brand(frame: FrameLocator) -> None:
    """品牌仅在实际校验报错且为空时填写“国产”。"""
    groups = frame.locator(
        "div[class*='_category-attr-list_'] div.form-group:has(label:text-is('品牌'))"
    )
    count = await groups.count()
    if count == 0:
        return

    group = groups.first
    if not await _group_has_validation_error(group):
        return

    controls = group.locator("input:not([type='hidden']), textarea")
    control_count = await controls.count()
    if control_count == 0:
        raise ManualRequiredError("品牌为空，但未找到品牌文本框")

    for i in range(control_count):
        control = controls.nth(i)
        try:
            if not await control.is_visible() or not await control.is_enabled():
                continue
            value = (await control.input_value()).strip()
            if value:
                return
            await control.fill(_BRAND_FALLBACK)
            return
        except Exception:  # noqa: BLE001
            continue

    raise ManualRequiredError("品牌为空，但品牌文本框不可填写")


async def select_sell_status_up(frame: FrameLocator) -> None:
    """在保存前将详情页底部售卖状态明确切换为“上架”。"""
    option = frame.locator(S.SELL_STATUS_UP_OPTION).first
    await option.wait_for(state="visible", timeout=10000)
    await option.click(timeout=5000)
    await asyncio.sleep(0.3)
    checked = frame.locator("div#row_id_sellStatus input[value='0']:checked").first
    if await checked.count() == 0:
        raise ManualRequiredError("详情页售卖状态未能切换为“上架”")


async def save_and_wait_list(page: Page, frame: FrameLocator) -> None:
    """再保存，并尽量等到回到列表。"""
    btn = frame.locator(S.SAVE_BUTTON).first
    await btn.click()
    # 等待列表特征出现或 URL/iframe 稳定；占位用超时+reload 前的短暂等待
    try:
        await page.wait_for_timeout(1200)
        # 若仍在编辑页，调用方后续会用列表扫描兜底
        list_rows = frame.locator("table tbody tr")
        await list_rows.first.wait_for(state="visible", timeout=15000)
    except Exception:  # noqa: BLE001
        # 有些后台是整页跳转，交给外层 reload
        await page.wait_for_timeout(800)


async def is_category_editable(frame: FrameLocator) -> bool:
    """审核驳回页：类目是否可编辑。"""
    loc = frame.locator(S.CATEGORY_INPUT).first
    try:
        if await loc.count() == 0:
            return False
        return await loc.is_enabled()
    except Exception:  # noqa: BLE001
        return False


async def locked_reject_resubmit(frame: FrameLocator) -> None:
    """锁定审核页：同意但不更新图片 → 重新提交审核。"""
    await frame.locator(S.AGREE_NO_IMAGE_UPDATE).first.click(timeout=10000)
    await frame.locator(S.RESUBMIT_REVIEW).first.click(timeout=10000)


async def _short_wait(frame: FrameLocator) -> None:
    """等待表单校验信息完成渲染。"""
    await asyncio.sleep(0.5)
