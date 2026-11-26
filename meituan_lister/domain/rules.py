"""业务规则：来自 zidongshangjia-skill，固化为代码常量。"""

from __future__ import annotations

from enum import Enum

from meituan_lister.domain.models import CategoryPath, SpecType


class ProductStatus(str, Enum):
    """列表中的商品状态。"""

    DOWN = "已下架"
    IN_REVIEW = "审核中"
    REJECTED = "审核驳回"
    SELLING = "售卖中"
    APPROVED = "审核通过"
    SOLD_OUT = "已售罄"
    UNKNOWN = "未知"


class Outcome(str, Enum):
    """单品处理结果。"""

    DONE = "done"  # 已上架且刷新验证消失
    SUBMITTED = "submitted"  # 已保存/重提审，通常变为审核中
    BLOCKED = "blocked"  # 缺 UPC 等硬阻断，跳过
    NEED_HUMAN = "need_human"  # 验证码/未知页，需人工
    SKIP = "skip"  # 本轮策略跳过
    FAIL = "fail"  # 可重试的技术失败


# 默认叶子类目（不确定时）
DEFAULT_LEAF = "生活日用"

# 完整默认类目路径（仅用于日志/断言说明）
DEFAULT_CATEGORY_PATH = "日用百货(药) > 日用品 > 生活日用"

# 类目搜索词：只搜这个，不要手输全路径
CATEGORY_SEARCH_KEYWORD = "日用百货"

# 一级/二级固定节点
CATEGORY_ROOT = "日用百货(药)"
CATEGORY_SECOND = "日用品"

# GUI 与 CLI 可供用户明确勾选的完整三级路径。
SELECTABLE_CATEGORY_PATHS: tuple[CategoryPath, ...] = tuple(
    CategoryPath(CATEGORY_ROOT, CATEGORY_SECOND, leaf)
    for leaf in ("生活日用", "五官用品", "卫生消杀", "保暖用品")
)

# 新一轮上架流程的固定类目映射（2026-11-26 用户确认）。
SPEC_SINGLE_CATEGORY = CategoryPath("医疗器械(药)", "康复理疗", "压力带")
SPEC_MULTI_CATEGORY = CategoryPath("日用百货(药)", "日用品", "生活日用")
SPEC_CATEGORY_BY_TYPE: dict[SpecType, CategoryPath] = {
    SpecType.SINGLE: SPEC_SINGLE_CATEGORY,
    SpecType.MULTI: SPEC_MULTI_CATEGORY,
}

# 商品标题输入框的页面限制。
TITLE_MAX_CHARS = 45

# 审核报错中“堆砌/蹭词”的识别词。
STACKING_KEYWORD_HINTS = ("堆砌", "蹭词")

# 标题改写后禁止新增/保留的风险表达。命中即拒绝回填。
FORBIDDEN_TITLE_TOKENS = (
    "根治",
    "治愈",
    "治疗",
    "药到病除",
    "百分之百",
    "100%",
    "第一",
    "顶级",
    "国家级",
    "全网最低",
    "销量第一",
    "官方认证",
    " guaranteed",
)

# 商品标题关键词 -> 叶子类目
CATEGORY_MAP: dict[str, list[str]] = {
    "五官用品": ["耳", "鼻", "口腔", "听力", "眼贴", "耳棉签"],
    "卫生消杀": ["消毒", "碘伏", "酒精棉", "一次性手套", "鞋套", "冲洗"],
    "保暖用品": ["冰袋", "退热贴", "暖贴", "体贴", "刮痧板", "坐垫", "足贴"],
}

# 空必填文本默认值
DEFAULT_FIELD_VALUE = "详见包装"

# 产地类型
ORIGIN_TYPE = "国产"

# 配送二选一默认
DELIVERY_DEFAULT = "否"

# 阻断类关键词（出现在校验/弹窗中时标记 blocked，不编造）
BLOCKED_HINTS = ("UPC", "条形码", "条码", "69码", "品牌")

# 已下架列表中的业务原因。只有经营范围原因允许进入自动处理流程。
CATEGORY_SCOPE_REASON = "超出类目经营范围，禁止售卖"
REVIEW_REJECTED_REASON = "该商品审核不通过已被强制下架，通过审核后方可售"


def is_category_scope_target(reasons: tuple[str, ...]) -> bool:
    """仅接受单纯的经营范围原因；审核驳回或未知原因一律排除。"""
    normalized = tuple(" ".join(reason.split()) for reason in reasons if reason.strip())
    return (
        CATEGORY_SCOPE_REASON in normalized
        and REVIEW_REJECTED_REASON not in normalized
        and all(reason == CATEGORY_SCOPE_REASON for reason in normalized)
    )


def match_leaf(title: str) -> str:
    """按商品标题关键词匹配叶子类目，未命中用默认。"""
    for leaf, keywords in CATEGORY_MAP.items():
        if any(k in title for k in keywords):
            return leaf
    return DEFAULT_LEAF


def target_category_for_title(title: str) -> CategoryPath:
    """根据标题推荐目标完整三级类目。"""
    return CategoryPath(CATEGORY_ROOT, CATEGORY_SECOND, match_leaf(title))
