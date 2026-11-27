"""编辑页：先保存暴露必填 → 按校验填充 → 再保存。"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time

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
_BRAND_BRACKET_RE = re.compile(r"[\[【［]([^\]】］]{2,20})[\]】］]")
_BRAND_LATIN_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9&.\-]{1,20})")
_BRAND_GENERIC_PRODUCT_TOKENS = (
    "医用",
    "耳背式",
    "助听器",
    "妇科",
    "护垫",
    "手术室",
    "拖鞋",
    "透明",
    "无菌",
    "敷贴",
    "鸡眼",
    "护理盒",
    "发膜",
    "面膜",
    "防晒",
    "洗面奶",
    "护理床",
    "血压计",
    "雾化器",
    "拐杖",
    "助行靴",
    "眼罩",
    "收腹带",
    "矫正器",
    "弹力袜",
    "艾灸盒",
    "注射器",
    "冲洗器",
    "胶带",
    "敷料",
    "创口贴",
    "红糖",
    "姜枣茶",
    "红糖块",
)
_SAVE_VALIDATION_SELECTOR = (
    "[class*='_error-info_'], [class*='error-info']"
)
_SAVE_VALIDATION_HINTS = (
    "必改错误",
    "错误",
    "不能为空",
    "请上传",
    "请选择",
    "请填写",
    "不合规",
    "不符合",
    "超出",
    "失败",
)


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
          const styleVisible = (node) => {
            if (!node) return false;
            const style = window.getComputedStyle(node);
            return style.display !== 'none' && style.visibility !== 'hidden'
              && style.opacity !== '0';
          };
          const boxVisible = (node) => {
            if (!styleVisible(node)) return false;
            const rect = node.getBoundingClientRect();
            return rect.width > 0 && rect.height > 0;
          };
          const groupStyle = window.getComputedStyle(group);
          const groupRect = group.getBoundingClientRect();
          if (groupStyle.display === 'none' || groupStyle.visibility === 'hidden'
              || groupRect.height <= 0) {
            return null;
          }
          const labelNode = group.querySelector('label.control-label')
            || group.querySelector('[class*="requiredLabel"]')
            || group.querySelector('label');
          const candidates = [...group.querySelectorAll(
            'input:not([type="hidden"]), textarea, [role="radio"], [role="checkbox"], '
            + 'label.roo-radio, label.roo-checkbox, [class*="cascader"], '
            + '[class*="selector"], [class*="select"], [class*="upload"]'
          )];
          const control = candidates.find(boxVisible) || candidates[0] || null;
          // 真实属性组常见 width=0、height>0；只要组有高度且正文/控件可见，就不能丢弃。
          if (!control && !boxVisible(labelNode)) return null;
          const errors = [...group.querySelectorAll(
            '[class*="_error-message_"], [class*="-error-message_"], '
            + '.error-message, .roo-form-item-explain-error, .yyfe-error'
          )].filter(boxVisible);
          const labelText = (labelNode && (labelNode.innerText || labelNode.textContent) || '')
            .replace(/\\s+/g, ' ')
            .trim()
            .replace(/^[*＊\\s]+/, '')
            .replace(/[*＊\\s]+$/, '');
          const required = group.classList.contains('has-required')
            || !!group.querySelector('.required, [class*="required"], .roo-form-item-required')
            || !!(control && control.getAttribute && control.getAttribute('aria-required') === 'true')
            || /[*＊]/.test(labelText);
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
            label: labelText,
            metadata,
            value: String(value || '').trim(),
            placeholder: metadata.placeholder || '',
            required: !!required,
            is_red: group.classList.contains('has-error')
              || !!group.querySelector('.form-group-content.has-error, .has-error') || errors.length > 0,
            error_texts: errors.map((node) => (node.innerText || node.textContent || '').trim()).filter(Boolean),
            selector_hint: `detail-field:${index}`,
          };
        }).filter(Boolean)"""
    )
    fields = tuple(
        FieldProbe(
            label=str(item.get("label", "")),
            control_type=classify_control(item.get("metadata") or {}),
            value=str(item.get("value", "")),
            placeholder=str(item.get("placeholder", "")),
            required=bool(item.get("required")),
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
) -> ProcessingDecision | None:
    """按详情扫描结果定位产地类型，并选择“国产”；已有值只保留。"""
    field_index: int | None = None
    current_value = ""
    if scan is not None:
        for field in scan.fields:
            if "产地类型" in field.label:
                current_value = field.value.strip()
                try:
                    field_index = int(field.selector_hint.rsplit(":", 1)[1])
                except (TypeError, ValueError):
                    field_index = None
                break

    # 已有值（含禁用控件）一律保留，避免把真实产地改成默认值。
    if current_value:
        return ProcessingDecision("产地类型", "keep_existing", current_value)

    target_group = frame.locator(
        "div[class*='_category-attr-list_'] div.form-group"
        ":has(label.control-label:has-text('产地类型'))"
    ).first
    if await target_group.count() == 0:
        if field_index is None:
            raise ManualRequiredError(
                "详情页字段扫描未发现‘产地类型’字段；未执行保存。"
            )
        target_group = frame.locator(S.DETAIL_FIELD_GROUP).nth(field_index)
    # 某些品类把已选“国产”渲染在文本节点里，input.value 仍为空；
    # 先看字段组文本，已选值就直接保留，避免重复点开空下拉。
    try:
        group_text = " ".join((await target_group.inner_text(timeout=2000)).split())
        if ORIGIN_TYPE in group_text:
            return ProcessingDecision("产地类型", "keep_existing", ORIGIN_TYPE)
    except Exception:  # noqa: BLE001
        pass
    # 已选值时 placeholder 会变成空格；不能再依赖“请选择”。
    input_box = target_group.locator("input:not([type='hidden'])").first
    if await input_box.count() == 0:
        raise ManualRequiredError(
            f"详情页已扫描到‘产地类型’，但字段组 {field_index} 没有下拉输入框；未执行保存。"
        )
    await input_box.wait_for(state="visible", timeout=5000)
    current = (await input_box.input_value()).strip()
    if current:
        return ProcessingDecision("产地类型", "keep_existing", current)

    # 真实组件把展开事件绑在输入组容器上，直接点 input 不会弹出选项。
    trigger = target_group.locator(".roo-input-group").first
    if await trigger.count() > 0:
        await trigger.click(timeout=3000, force=True)
    else:
        await input_box.click(timeout=3000, force=True)
    clicked = False
    popup = frame.locator("div.roo-popup:visible").first
    if await popup.count() > 0:
        options = popup.get_by_text(ORIGIN_TYPE, exact=True)
        for index in range(await options.count()):
            option = options.nth(index)
            try:
                if await option.is_visible():
                    await option.click(timeout=3000, force=True)
                    clicked = True
                    break
            except Exception:  # noqa: BLE001
                continue
    if not clicked:
        option = frame.locator(S.ORIGIN_OPTION).filter(has_text=ORIGIN_TYPE).first
        await option.wait_for(state="visible", timeout=5000)
        await option.click(timeout=3000, force=True)
    await asyncio.sleep(0.2)

    if (await input_box.input_value()).strip() != ORIGIN_TYPE:
        raise ManualRequiredError("产地类型下拉已操作，但当前值不是‘国产’；未执行保存。")
    return ProcessingDecision("产地类型", "select", ORIGIN_TYPE)


async def fill_required_attributes(
    frame: FrameLocator,
    scan: DetailScan,
) -> tuple[ProcessingDecision, ...]:
    """按新规则填写带星号/标红的必填属性。

    文本/文本域为空填“详见包装”；已有值保留；品牌不编造；规格、UPC、
    价格、库存、重量等 SKU 字段不在 DETAIL_FIELD_GROUP 内，不会被写入。
    """
    decisions: list[ProcessingDecision] = []
    for field in scan.fields:
        if not (field.required or field.is_red):
            continue
        if field.value.strip():
            decisions.append(ProcessingDecision(field.label, "keep_existing"))
            continue
        classification = classify_required_field(field.label)
        if classification == "ignored":
            action = (
                "skip_brand_selection"
                if "品牌" in field.label or "brand" in field.label.lower()
                else "skip_spec_field"
            )
            decisions.append(ProcessingDecision(field.label, action))
            continue
        if field.control_type not in {"text", "textarea", "unknown"}:
            decisions.append(
                ProcessingDecision(field.label, "skip_non_text_control", field.control_type)
            )
            continue
        try:
            index = int(field.selector_hint.rsplit(":", 1)[1])
            group = frame.locator(S.DETAIL_FIELD_GROUP).nth(index)
            control = group.locator("input:not([type='hidden']), textarea").first
            await control.fill(DEFAULT_FIELD_VALUE)
            decisions.append(ProcessingDecision(field.label, "fill", DEFAULT_FIELD_VALUE))
        except Exception as exc:  # noqa: BLE001
            decisions.append(ProcessingDecision(field.label, "fill_failed", str(exc)))
    return tuple(decisions)


def brand_candidates(title: str) -> tuple[str, ...]:
    """从标题中提取可用于品牌下拉匹配的品牌词，不猜测无来源品牌。"""
    tokens: list[str] = []
    bracket_count = 0
    for match in _BRAND_BRACKET_RE.finditer(title or ""):
        token = " ".join(match.group(1).split()).strip()
        if token and token not in tokens:
            tokens.append(token)
            bracket_count += 1
    match = _BRAND_LATIN_RE.match(title or "")
    if match:
        token = match.group(1).strip()
        if token and token not in tokens:
            tokens.append(token)
    if bracket_count:
        return tuple(tokens)
    # 无括号品牌：去掉营销括号后，取通用品名前的短前缀作为候选。
    # 只在品牌下拉里精确命中才选择，候选本身不会写回页面。
    cleaned = _BRAND_BRACKET_RE.sub("", title or "").strip()
    positions = [
        cleaned.find(marker)
        for marker in _BRAND_GENERIC_PRODUCT_TOKENS
        if cleaned.find(marker) > 1
    ]
    if positions:
        index = min(positions)
        token = cleaned[:index].strip(" -|｜:：,，、/")
        if (
            2 <= len(token) <= 8
            and token not in tokens
            and not any(
                token.lower().startswith(existing.lower())
                or existing.lower().startswith(token.lower())
                for existing in tokens
            )
        ):
            tokens.append(token)
    return tuple(tokens)


def brand_search_candidates(title: str, llm_brand: str = "") -> tuple[str, ...]:
    """品牌下拉搜索词：大模型识别值优先，本地候选仅作兜底。"""
    local = brand_candidates(title)
    token = " ".join((llm_brand or "").split()).strip()
    if token:
        return (token, *[candidate for candidate in local if candidate != token])
    return local


def brand_option_matches(token: str, label: str, *, option_count: int) -> bool:
    """判断品牌搜索结果是否可安全采用；英文别名只接受唯一映射。"""
    value = (token or "").strip()
    option = (label or "").strip()
    if not value or not option:
        return False
    if value.lower() in option.lower():
        return True
    return bool(
        option_count == 1
        and re.match(r"^[A-Za-z]", value)
    )


def brand_field_is_empty(scan: DetailScan) -> bool:
    """详情页存在品牌字段且当前为空。"""
    field = next((item for item in scan.fields if "品牌" in item.label), None)
    return bool(field is not None and not field.value.strip())


async def _try_select_brand_token(
    frame: FrameLocator,
    input_box,
    token: str,
) -> ProcessingDecision | None:
    """在品牌下拉中搜索并选择与 token 匹配的选项。"""
    await input_box.click(force=True)
    await input_box.fill(token)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if await frame.locator(
            "div.roo-popup:visible a.roo-selector-option-item"
        ).count():
            break
        await asyncio.sleep(0.2)
    await asyncio.sleep(0.2)
    options = frame.locator(
        "div.roo-popup:visible a.roo-selector-option-item"
    )
    count = await options.count()
    for index in range(min(count, 30)):
        option = options.nth(index)
        try:
            label = " ".join((await option.inner_text()).split())
        except Exception:  # noqa: BLE001
            continue
        if brand_option_matches(token, label, option_count=count):
            await option.click(timeout=3000)
            for _ in range(10):
                value = (await input_box.input_value()).strip()
                if value and value != token:
                    return ProcessingDecision("品牌", "select", value)
                await asyncio.sleep(0.15)
    await input_box.fill("")
    await asyncio.sleep(0.2)
    return None


async def select_brand_from_title(
    frame: FrameLocator,
    scan: DetailScan,
    title: str,
    *,
    rewriter=None,
) -> ProcessingDecision | None:
    """品牌为空时先用大模型从标题识别品牌并搜索，本地候选兜底。"""
    field = next((item for item in scan.fields if "品牌" in item.label), None)
    if field is None:
        return None
    if field.value.strip():
        return ProcessingDecision("品牌", "keep_existing", field.value.strip())
    try:
        field_index = int(field.selector_hint.rsplit(":", 1)[1])
    except (TypeError, ValueError):
        return None

    group = frame.locator(S.DETAIL_FIELD_GROUP).nth(field_index)
    input_box = group.locator("input:not([type='hidden'])").first
    if await input_box.count() == 0:
        return None

    llm_brand = ""
    if rewriter is not None:
        try:
            # 品牌为空时先用大模型只从标题中摘取品牌；模型返回的品牌
            # 已在 suggest_brand 内校验必须逐字出现在标题中。
            suggestion = await rewriter.suggest_brand(title)
            llm_brand = suggestion.brand
        except Exception:  # noqa: BLE001
            pass
    candidates = list(brand_search_candidates(title, llm_brand))
    try:
        for token in candidates:
            decision = await _try_select_brand_token(frame, input_box, token)
            if decision is not None:
                return decision
    except Exception:  # noqa: BLE001
        pass
    with contextlib.suppress(Exception):
        await input_box.press("Escape")
    return None


async def select_required_type_placeholder(
    frame: FrameLocator,
    scan: DetailScan,
) -> ProcessingDecision | None:
    """空必填“类型”仅在存在精确“详见包装”选项时选择，不猜具体型号。"""
    field = next(
        (
            item
            for item in scan.fields
            if item.label.strip() == "类型" and item.required and not item.value.strip()
        ),
        None,
    )
    if field is None:
        return None
    try:
        field_index = int(field.selector_hint.rsplit(":", 1)[1])
    except (TypeError, ValueError):
        raise ManualRequiredError("‘类型’字段无稳定定位；未执行保存。") from None

    group = frame.locator(S.DETAIL_FIELD_GROUP).nth(field_index)
    input_box = group.locator("input:not([type='hidden'])").first
    if await input_box.count() == 0:
        raise ManualRequiredError("‘类型’字段没有下拉输入框；未执行保存。")
    try:
        trigger = group.locator(".roo-input-group").first
        if await trigger.count() > 0:
            await trigger.click(timeout=3000, force=True)
        else:
            await input_box.click(timeout=3000, force=True)
        await asyncio.sleep(0.2)
        popup = frame.locator("div.roo-popup:visible").first
        option = popup.get_by_text("详见包装", exact=True).first
        if await option.count() == 0:
            option = popup.locator("a.roo-selector-option-item").filter(
                has_text="详见包装"
            ).first
        if await option.count() == 0:
            raise ManualRequiredError("‘类型’下拉没有‘详见包装’选项；未执行保存。")
        await option.click(timeout=3000, force=True)
        await asyncio.sleep(0.2)
        actual = (await input_box.input_value()).strip()
        if actual != "详见包装":
            raise ManualRequiredError("‘类型’已操作，但当前值不是‘详见包装’；未执行保存。")
        return ProcessingDecision("类型", "select", actual)
    except ManualRequiredError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ManualRequiredError(f"‘类型’无法选择‘详见包装’：{exc}") from exc


async def select_medical_device_classification(
    frame: FrameLocator,
    scan: DetailScan,
) -> ProcessingDecision | None:
    """字段“医疗器械分类”选择“无”；字段不存在则跳过。"""
    field_index: int | None = None
    current_value = ""
    for field in scan.fields:
        if "医疗器械分类" in field.label:
            current_value = field.value.strip()
            try:
                field_index = int(field.selector_hint.rsplit(":", 1)[1])
            except (TypeError, ValueError):
                field_index = None
            break
    if field_index is None:
        return None
    if current_value:
        return ProcessingDecision("医疗器械分类", "keep_existing", current_value)

    group = frame.locator(S.DETAIL_FIELD_GROUP).nth(field_index)
    current = ""
    try:
        input_box = group.locator("input:not([type='hidden'])").first
        if await input_box.count() > 0:
            current = (await input_box.input_value()).strip()
            if current:
                return ProcessingDecision("医疗器械分类", "keep_existing", current)
            await input_box.click(timeout=3000, force=True)
            option = frame.locator(
                "div.roo-popup:visible a.roo-selector-option-item, "
                "div.roo-popup:visible li, div.roo-popup:visible a"
            ).filter(has_text="无").first
            if await option.count() == 0:
                raise ManualRequiredError("‘医疗器械分类’没有找到‘无’选项；未执行保存。")
            await option.click(timeout=3000, force=True)
            await asyncio.sleep(0.2)
            if (await input_box.input_value()).strip() != "无":
                raise ManualRequiredError("‘医疗器械分类’已操作，但当前值不是‘无’；未执行保存。")
            return ProcessingDecision("医疗器械分类", "select", "无")
    except ManualRequiredError:
        raise
    except Exception:
        pass

    # 单选/单选卡片回退
    try:
        option = group.locator("label:has-text('无'), [role='radio']:has-text('无')").first
        if await option.count() > 0:
            await option.click(timeout=3000)
            return ProcessingDecision("医疗器械分类", "select", "无")
    except Exception as exc:  # noqa: BLE001
        raise ManualRequiredError(f"‘医疗器械分类’无法选择‘无’：{exc}") from exc
    raise ManualRequiredError("‘医疗器械分类’无法识别为下拉或单选；未执行保存。")


async def _group_has_validation_error(group) -> bool:
    """判断字段组是否显示保存校验错误。"""
    return bool(
        await group.evaluate(
            """(row) => {
              if (row.classList.contains('has-error')) return true;
              const content = row.querySelector('.form-group-content');
              if (content && content.classList.contains('has-error')) return true;
              const errors = row.querySelectorAll(
                '[class*="_error-message_"], [class*="-error-message_"], '
                + '.error-message, .roo-form-item-explain-error, .yyfe-error'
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


async def dismiss_field_update_modal(frame: FrameLocator) -> bool:
    """关闭“字段更新提示”，选择暂不更新，避免覆盖商品既有字段。"""
    try:
        modal = frame.locator(
            "div.roo-modal:visible, div[class*='modal']:visible"
        ).filter(has_text="字段更新提示").first
        if await modal.count() == 0 or not await modal.is_visible():
            return False
        button = modal.locator("button:has-text('暂不更新')").first
        if await button.count() == 0 or not await button.is_visible():
            return False
        await button.click(timeout=5000)
        await asyncio.sleep(0.4)
        return True
    except Exception:  # noqa: BLE001
        return False


async def collect_save_validation_errors(frame: FrameLocator) -> tuple[str, ...]:
    """读取保存校验后页面上的必改项，避免把硬阻断误判为等待超时。"""
    try:
        texts = await frame.locator(_SAVE_VALIDATION_SELECTOR).evaluate_all(
            """(nodes) => {
              const visible = (node) => {
                if (!node) return false;
                const style = window.getComputedStyle(node);
                const rect = node.getBoundingClientRect();
                return style.display !== 'none'
                  && style.visibility !== 'hidden'
                  && style.opacity !== '0'
                  && rect.width > 0 && rect.height > 0;
              };
              const normalize = (value) => (value || '')
                .replace(/\\s+/g, ' ')
                .trim();
              return nodes.filter(visible).map((node) => normalize(
                node.innerText || node.textContent || ''
              )).filter(Boolean);
            }"""
        )
    except Exception:  # noqa: BLE001
        return ()

    errors: list[str] = []
    for text in texts:
        value = " ".join(str(text).split())
        if not value:
            continue
        if not any(hint in value for hint in _SAVE_VALIDATION_HINTS):
            continue
        value = re.sub(r"^必改错误\s*", "", value).strip()
        if value and value not in errors:
            errors.append(value)
    return tuple(errors)


async def save_and_wait_list(page: Page, frame: FrameLocator) -> None:
    """保存并等待回到商品列表；页面必改项或未跳转都抛人工错误。"""
    await dismiss_field_update_modal(frame)
    btn = frame.locator(S.SAVE_BUTTON).first
    await btn.wait_for(state="visible", timeout=15000)
    await btn.click()
    # 点击后让前端完成一次校验渲染，再区分“校验阻断”和“路由跳转中”。
    await page.wait_for_timeout(800)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        current_url = getattr(page, "url", "") or ""
        if isinstance(current_url, str) and "/page/product/list/" in current_url:
            await page.wait_for_timeout(500)
            return

        # 页面必改项包括主图 UPC、品牌、价格等字段组之外的校验；必须立即报出。
        page_errors = await collect_save_validation_errors(frame)
        if page_errors:
            raise ManualRequiredError(
                "点击确认保存后被页面必改项阻断：" + "；".join(page_errors[:8])
            )

        # 仍停留在详情页时，再读取类目属性字段级错误作为兜底。
        try:
            scan = await scan_detail_fields(frame)
        except Exception:  # noqa: BLE001
            scan = None
        if scan is not None:
            errors: list[str] = []
            for field in scan.fields:
                errors.extend(text.strip() for text in field.error_texts if text.strip())
            if errors:
                raise ManualRequiredError(
                    "点击确认保存后被字段校验阻断：" + "；".join(errors[:8])
                )
        await page.wait_for_timeout(300)

    raise ManualRequiredError(
        "点击确认保存后 20 秒内未返回商品列表，已停止自动写入。"
    )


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
