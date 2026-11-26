"""页面选择器集中管理。

已根据 2026-07-20 美团买药商家中心真实 DOM 回填。
入口：https://yiyao.meituan.com/main/frame#/page/product/list/single
内容区：iframe#hashframe
"""

# 正式点击总门禁。已完成真实页面录制。
SELECTORS_READY = True
SELECTOR_PROFILE = "yiyao.meituan.com/product-list-2026-07-20"

# ---- 页面与列表上下文 ----
# 商品列表/编辑内容所在 iframe（外层还有菜单壳）。
PRODUCT_IFRAME = "iframe#hashframe"
# 商品列表稳定容器。
LIST_CONTAINER = "div[class*='_content-product-list_'], div[class*='_tableList_']"
# 「已下架」Tab 与其选中态。
DOWN_FILTER = "ul.roo-tabs-nav > li.tab-item:has-text('已下架')"
DOWN_FILTER_SELECTED = "ul.roo-tabs-nav > li.tab-item.active:has-text('已下架')"
# 审核驳回是独立入口：外菜单「商品审核」+ 内容区「审核驳回」Tab。
AUDIT_MENU_PARENT = "商品管理"
AUDIT_MENU_TEXT = "商品审核"
AUDIT_REJECTED_TAB = "审核驳回"
AUDIT_REJECTED_TAB_SELECTED = (
    "ul.roo-tabs-nav > li.tab-item.active:has-text('审核驳回'), "
    "div[class*='tabs'] li[class*='active']:has-text('审核驳回'), "
    "li.active:has-text('审核驳回'), a.active:has-text('审核驳回'), "
    "[aria-selected='true']:has-text('审核驳回')"
)
AUDIT_ROW_RESULT_CELL = "td.roo-tableNew-cell >> nth=1"
# 列表加载指示器；当前页无明显独立指示器，留空。
LIST_LOADING = ""

# ---- 列表行 ----
LIST_ROW = "tbody.roo-tableNew-tbody > tr.roo-tableNew-row"
# 标题在第 3 列（nth=2）的商品名称节点，不要扫到左侧状态角标。
LIST_ROW_TITLE = (
    "td.roo-tableNew-cell >> nth=2 >> span[class*='_name-text-click_'], "
    "td.roo-tableNew-cell >> nth=2 >> div[class*='_name_'][class*='nameShow'], "
    "td.roo-tableNew-cell >> nth=2 >> div[class*='_title_']"
)
# 商品信息列中的下架原因，每条原因是一个独立节点。
LIST_ROW_DOWN_REASON = "td.roo-tableNew-cell >> nth=2 >> div[class*='_desc-item_']"
# 状态角标在第 2 列（nth=1）图片区底部。
LIST_ROW_STATUS = "td.roo-tableNew-cell >> nth=1"
# 行主键：表格行 data-row-key（即 spuId）。
ROW_KEY_ATTRIBUTES = (
    "data-row-key",
    "data-product-id",
    "data-spu-id",
    "data-sku-id",
    "data-id",
)
# 行内操作：必须落在操作列，禁止匹配批量工具栏。
ROW_UPLIST_BUTTON = "div[class*='_opreation_'] div[class*='_item_']:text-is('上架')"
ROW_EDIT_BUTTON = "div[class*='_opreation_'] div[class*='_item_']:text-is('编辑')"
ROW_AUDIT_EDIT_BUTTON = (
    "div[class*='_opreation_'] div[class*='_item_']:text-is('立即修改'), "
    "div[class*='_opreation_'] div[class*='_item_']:text-is('编辑'), "
    "button:has-text('立即修改'), a:has-text('立即修改')"
)

# ---- 行级上架结果弹窗 ----
UPLIST_MODAL = (
    "div.roo-modal:visible, div[class*='modal']:visible, "
    "div.roo-popup:visible, div[class*='dialog']:visible"
)
UPLIST_MODAL_OK = (
    "div.roo-modal:visible button:has-text('确定'), "
    "div[class*='modal']:visible button:has-text('确定'), "
    "div.roo-modal:visible button:has-text('知道了'), "
    "div[class*='modal']:visible button:has-text('关闭'), "
    "div.roo-popup:visible button:has-text('确定')"
)
UPLIST_TOAST = (
    "[class*='toast']:visible, [class*='message']:visible, "
    "[class*='notice']:visible"
)

# ---- 分页 ----
# 分页控件独立于批量操作工具栏，所有分页动作必须限定在此容器内。
# 2026-07-22 真实 DOM：div.pagination-wrapper > ul.roo-pagination + 共N条 + 每页条数下拉
PAGINATION_WRAPPER = "div.pagination-wrapper"
PAGINATION_CONTAINER = "ul.roo-pagination, div.pagination-wrapper"
# 当前页码按钮，用于读取当前页状态。
PAGINATION_CURRENT_PAGE = (
    "ul.roo-pagination li.roo-pagination-item-active, ul.roo-pagination li.active"
)
# 页码跳转输入框。
PAGINATION_JUMP_INPUT = "ul.roo-pagination input[placeholder='请输入']"
# 每页条数选择控件（现位于 pagination-wrapper 内，不一定在 ul 内）。
PAGINATION_PAGE_SIZE_INPUT = (
    "div.pagination-wrapper input[placeholder='请选择'], "
    "div.page-select-wrapper input[placeholder='请选择'], "
    "ul.roo-pagination input[placeholder='请选择']"
)
# 每页条数下拉选项（portal 可能挂在 page body 或 iframe 内；文案可能是 100 或 100条/页）
PAGINATION_PAGE_SIZE_OPTION_TEMPLATE = (
    "div.roo-popup:visible a.roo-selector-option-item[title='{size}'], "
    "div.roo-popup:visible a.roo-selector-option-item[title='{size}条/页'], "
    "div.roo-popup:visible a.roo-selector-option-item:text-is('{size}'), "
    "div.roo-popup:visible a.roo-selector-option-item:text-is('{size}条/页'), "
    "div.roo-popup:visible a:text-is('{size}'), "
    "div.roo-popup:visible a:text-is('{size}条/页'), "
    "div.roo-popup:visible li:text-is('{size}'), "
    "div.roo-popup:visible li:text-is('{size}条/页'), "
    "a.roo-selector-option-item[title='{size}'], "
    "a.roo-selector-option-item[title='{size}条/页'], "
    "a.roo-selector-option-item:text-is('{size}'), "
    "a.roo-selector-option-item:text-is('{size}条/页')"
)
# 下一页：旧版 roo-pagination-next；新版 li.arrow + a[aria-label=Next]
PAGINATION_NEXT_BUTTON = (
    "ul.roo-pagination li.roo-pagination-next, "
    "ul.roo-pagination li[class*='pagination-next'], "
    "ul.roo-pagination li.arrow:has(a[aria-label='Next']), "
    "ul.roo-pagination li:has(> a[aria-label='Next']), "
    "ul.roo-pagination a[aria-label='Next'], "
    "ul.roo-pagination button:has-text('下一页'), "
    "div.roo-pagination li.roo-pagination-next"
)
# 下一页不可用状态（旧版 class；新版 li.disabled / li.arrow.disabled）。
PAGINATION_NEXT_DISABLED = (
    "ul.roo-pagination li.roo-pagination-next.roo-pagination-disabled, "
    "ul.roo-pagination li.arrow.disabled, "
    "ul.roo-pagination li.disabled:has(a[aria-label='Next'])"
)

# ---- 类目 ----
# 注意：已有类目时 placeholder 会变成“一级 > 二级 > 叶子”，不能写死占位文案。
CATEGORY_INPUT = (
    "div#row_id_category input.roo-input, "
    "div[class*='_product-category_'] input.roo-input, "
    "div[class*='_pure-cascader_'] input.roo-input"
)
# 打开级联后，搜索仍落在同一输入框。
CATEGORY_SEARCH = CATEGORY_INPUT
# 类目结果项（下拉 portal 可能挂在 page body，不只在 iframe 内）。
CATEGORY_RESULT_ITEM = (
    "div[class*='_category-cascader-dropdown-container_'] a.roo-cascader-option-item, "
    "div.roo-dropdown-menu-cascader a.roo-cascader-option-item, "
    "div.cascader-text"
)

# ---- 编辑页 ----
SAVE_BUTTON = "div[class*='_footer_'] button.roo-btn-primary:has-text('确认保存')"
SELL_STATUS_UP_OPTION = "div#row_id_sellStatus label.roo-radio:has-text('上架')"
TITLE_INPUT = (
    "div[class*='_sp-title-container_'] input.roo-input, "
    "input[placeholder*='品牌+品名+售卖规格品牌'], "
    "input[placeholder*='最多45字']"
)
TITLE_SUPPLEMENT_INPUT = (
    "div[class*='_marketing-name_'] input.roo-input, "
    "input[placeholder*='商品名称补充语']"
)
SKU_CONTAINER = "div#row_id_skuList"
SKU_DATA_ROW = (
    "div#row_id_skuList tbody.roo-tableNew-tbody > tr.roo-tableNew-row, "
    "div#row_id_skuList tbody tr"
)
MEDICAL_DEVICE_LABEL = "医疗器械分类"
# 产地类型真实 DOM：字段组内的 label + placeholder=请选择 的下拉输入框。
ORIGIN_GROUP = (
    "div[class*='_category-attr-list_'] div.form-group:has(label.control-label)"
)
ORIGIN_LABEL = "label.control-label"
ORIGIN_INPUT = "input:not([type='hidden'])"
ORIGIN_OPTION = (
    "div.roo-popup:visible a.roo-selector-option-item[title='国产'], "
    "div.roo-popup:visible a:has-text('国产'), "
    "a.roo-selector-option-item[title='国产']"
)
DELIVERY_LABEL = ""
DELIVERY_OPTION = ""
VALIDATION_ERROR = (
    "[class*='_error-message_'], [class*='-error-message_'], "
    ".error-message, .roo-form-item-explain-error, .yyfe-error"
)
# 商品类目属性的字段组，用于只读结构化扫描和后续稳定回定位。
DETAIL_FIELD_GROUP = "div[class*='_category-attr-list_'] div.form-group"
DETAIL_ERROR_TEXT = (
    "[class*='_error-message_'], [class*='-error-message_'], "
    ".error-message, .roo-form-item-explain-error, .yyfe-error"
)
# 安全可自动填“详见包装”的商品类目属性文本框。
# 真正写入前仍会按字段标签走 classify_required_field 白名单。
SAFE_REQUIRED_INPUT = (
    "div[class*='_category-attr-list_'] input.roo-input:not([placeholder='请选择']), "
    "div[class*='_category-attr-list_'] textarea.roo-input-textarea, "
    "div[class*='_category-attr-list_'] input[type='text']:not([placeholder='请选择']), "
    "div[class*='_category-attr-list_'] textarea"
)
# 敏感字段：品牌/条码/UPC 等，禁止自动编造。
SENSITIVE_INPUT = (
    "input[placeholder*='品牌'], input[placeholder*='条形码'], "
    "input[placeholder*='条码'], input[placeholder*='UPC'], "
    "input[placeholder*='upc']"
)
# 审核驳回锁定页相关动作（V0 自动路径不使用，保留给后续版本）。
AGREE_NO_IMAGE_UPDATE = ""
RESUBMIT_REVIEW = ""

# ---- 加载/页面状态 ----
# 登录页仅使用常见且明确的账号密码输入控件；无法唯一定位时必须人工处理。
# 2026-08-29 实测登录页：waimaie.meituan.com/new_fe/login_gw，
# 账号框 input#login、密码框 input#password（class=ep-input）。
LOGIN_ACCOUNT_INPUT = (
    "input[name='account'], input[name='username'], input[type='tel'], "
    "input[autocomplete='username'], input[id='login'], "
    "input[placeholder*='账号'], input[placeholder*='手机号']"
)
LOGIN_PASSWORD_INPUT = (
    "input[type='password'], input[autocomplete='current-password'], "
    "input[id='password'], input[placeholder*='密码']"
)
LOGIN_PRIVACY_AGREEMENT_CHECKBOX = (
    "label:has-text('我已阅读并同意') input[type='checkbox'], "
    "input#checkbox.selectChecked, "
    "input[class*='selectChecked'], "
    "input#checkbox[value='second_checkbox']"
)
# 隐私协议勾选框实际可见的 UI 元素（checkbox 本身被隐藏，由 label 渲染样式）
LOGIN_PRIVACY_AGREEMENT_LABEL = "label[for='checkbox'], div.ep-protocol label"
LOGIN_SUBMIT_BUTTON = (
    "button[type='submit'], button:has-text('登录'), "
    "div[role='button']:has-text('登录'), button[class*='btn']:has-text('登录')"
)

# ---- 滑块验证 ----
# 2026-09-01 实测美团登录滑块：yoda 体系（纯拖拽，非拼图缺口）。
# 结构：yoda-slider-wrapper > box-wrapper#yodaBoxWrapper（轨道 232px）
#      > #yodaMoveingBar（拖拽按钮 12px）+ #yodaBox（滑块图标）
SLIDER_CONTAINER = (
    ".yoda-slider-wrapper, "
    "div[class*='slide-verify'], "
    "div[class*='nc_scale'], "
    "div[class*='_slide_']"
)
SLIDER_TRACK = (
    "#yodaBoxWrapper, "
    ".yoda-slider-wrapper .box-wrapper, "
    "div[class*='slide-verify'] div[class*='track'], "
    "div[class*='nc_scale'] span[class*='scale'], "
    "div[class*='slider'] div[class*='track'], "
    "div[class*='_slide_'] div[class*='track']"
)
SLIDER_BUTTON = (
    "#yodaBox, "
    "#yodaMoveingBar, "
    "div[class*='slide-verify'] div[class*='slider'], "
    "span[class*='nc_iconfont'], "
    "div[class*='slider'] div[class*='handle'], "
    "a[class*='nc_btn'], "
    "div[class*='_slide_'] div[class*='btn']"
)
SLIDER_SUCCESS = (
    "#yodaSliderTip[style*='display: block'], "
    ".yoda-slider-wrapper[class*='success'], "
    "div[class*='slide-verify'] div[class*='success'], "
    "span[class*='nc_ok'], "
    "div[class*='slider'] div[class*='success'], "
    "div[class*='_slide_'] div[class*='success']"
)

# 需要正式运行的选择器。可选控件（配送等）不放在这里。
REQUIRED_FOR_EXECUTION = (
    "PRODUCT_IFRAME",
    "PRODUCT_IFRAME",
    "LIST_CONTAINER",
    "DOWN_FILTER",
    "DOWN_FILTER_SELECTED",
    "LIST_ROW",
    "LIST_ROW_TITLE",
    "LIST_ROW_STATUS",
    "ROW_UPLIST_BUTTON",
    "ROW_EDIT_BUTTON",
    "CATEGORY_INPUT",
    "CATEGORY_SEARCH",
    "CATEGORY_RESULT_ITEM",
    "SAVE_BUTTON",
    "VALIDATION_ERROR",
    "SAFE_REQUIRED_INPUT",
    "SENSITIVE_INPUT",
)


def validate_ready() -> None:
    """正式点击前验证选择器配置，任何缺项都直接阻止执行。"""
    if not SELECTORS_READY:
        raise RuntimeError(
            "真实选择器尚未确认，当前只能使用 --dry-run。"
            "请先在 meituan_lister/pages/selectors.py 回填真实 DOM 选择器，"
            "确认无误后将 SELECTORS_READY 改为 True。"
        )

    missing = []
    for name in REQUIRED_FOR_EXECUTION:
        value = globals().get(name)
        if not value or (isinstance(value, str) and "占位" in value):
            missing.append(name)
    if missing:
        raise RuntimeError(
            "选择器配置不完整，已阻止正式执行。缺少: " + ", ".join(missing)
        )

    if not ROW_KEY_ATTRIBUTES:
        raise RuntimeError("未配置商品行唯一标识属性，已阻止正式执行。")
