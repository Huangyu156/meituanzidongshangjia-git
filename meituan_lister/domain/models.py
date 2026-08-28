"""领域模型：列表行与处理结果。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Literal, Optional

if TYPE_CHECKING:
    from meituan_lister.domain.rules import Outcome, ProductStatus

ControlType = Literal[
    "text",
    "textarea",
    "select",
    "cascader",
    "radio",
    "checkbox",
    "upload",
    "readonly",
    "unknown",
]


@dataclass(frozen=True)
class CategoryPath:
    """可选择的完整三级类目路径。"""

    level1: str
    level2: str
    level3: str

    @property
    def display(self) -> str:
        return " > ".join((self.level1, self.level2, self.level3))

    @classmethod
    def parse(cls, value: str) -> "CategoryPath":
        parts = tuple(part.strip() for part in value.split(">"))
        if len(parts) != 3 or not all(parts):
            raise ValueError(f"无效的三级类目路径: {value}")
        return cls(*parts)


@dataclass(frozen=True)
class FieldProbe:
    """详情页单个字段的只读探测结果。"""

    label: str
    control_type: ControlType
    value: str = ""
    placeholder: str = ""
    is_red: bool = False
    error_texts: tuple[str, ...] = ()
    selector_hint: str = ""

    def to_dict(self) -> dict:
        return {
            "label": self.label,
            "control_type": self.control_type,
            "value": self.value,
            "placeholder": self.placeholder,
            "is_red": self.is_red,
            "error_texts": list(self.error_texts),
            "selector_hint": self.selector_hint,
        }


@dataclass(frozen=True)
class DetailScan:
    """一次详情页只读结构化扫描。"""

    product_key: str = ""
    title: str = ""
    current_category: Optional[CategoryPath] = None
    target_category: Optional[CategoryPath] = None
    fields: tuple[FieldProbe, ...] = ()

    @property
    def red_fields(self) -> tuple[FieldProbe, ...]:
        return tuple(field for field in self.fields if field.is_red)


@dataclass(frozen=True)
class ProcessingDecision:
    """字段处理动作及原因。"""

    field: str
    action: str
    reason: str = ""


@dataclass
class ListRow:
    """当前页扫描到的一行商品。"""

    title: str
    status: "ProductStatus"
    has_row_uplist: bool
    index: int = 0
    raw_status_text: str = ""
    # 行级稳定主键；禁止仅用标题区分同名商品。
    row_key: str = ""
    # 商品信息列中的下架原因；保留多条以识别原因冲突。
    down_reasons: tuple[str, ...] = ()


@dataclass
class ProcessResult:
    """单品处理结果。"""

    title: str
    outcome: "Outcome"
    leaf: Optional[str] = None
    message: str = ""
    extra: dict = field(default_factory=dict)


@dataclass(frozen=True)
class PageInfo:
    """一次列表页扫描的分页状态。"""

    current: int
    total: Optional[int]
    has_next: bool
    first_row_key: str = ""
    row_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class PageScanStats:
    """单个列表分页的结构化清单扫描统计。"""

    visible_rows: int = 0
    down_rows: int = 0
    down_missing_row_key: int = 0
    with_row_uplist: int = 0
    without_row_uplist: int = 0
    reasons_readable: int = 0
    reasons_missing: int = 0
    category_scope_reasons: int = 0
    review_reasons: int = 0
    candidates_before_dedup: int = 0
    added: int = 0
    duplicates: int = 0
    hard_excluded: int = 0

    def exclusion_summary(self) -> str:
        """返回适合 GUI 与日志展示的候选排除摘要。"""
        return (
            f"硬排除 {self.hard_excluded}（DOWN 无 row_key {self.down_missing_row_key}），"
            f"重复 {self.duplicates}，原因缺失 {self.reasons_missing}，"
            f"审核类 {self.review_reasons}"
        )


class RunStatus(str, Enum):
    """全页任务运行状态。"""

    LIST_READY = "list_ready"
    SCANNING_PAGE = "scanning_page"
    PROCESSING_ITEM = "processing_item"
    RECOVERING_PAGE = "recovering_page"
    WAITING_HUMAN = "waiting_human"
    STOP_REQUESTED = "stop_requested"
    COMPLETED = "completed"
    STOPPED = "stopped"
    SLIDER_WAITING = "slider_waiting"


@dataclass(frozen=True)
class RunEvent:
    """全页任务向调用方报告的结构化事件。"""

    kind: str
    status: RunStatus
    page: int = 0
    total_pages: Optional[int] = None
    row_key: str = ""
    title: str = ""
    stage: str = ""
    error_type: str = ""
    message: str = ""
    page_scan_stats: Optional[PageScanStats] = None
    summary: Optional["RunSummary"] = None
    # 批量编排使用的账号归属字段（单账号运行不设置，保持默认空串）。
    account_id: str = ""
    account_name: str = ""


@dataclass
class RunSummary:
    """跨分页运行的处理汇总。"""

    processed: int = 0
    done: int = 0
    skipped: int = 0
    blocked: int = 0
    failed: int = 0
    need_human: int = 0
    pages_completed: int = 0
    actionable_total: int = 0
    stop_reason: str = ""
    status: RunStatus = RunStatus.LIST_READY
    results: list[ProcessResult] = field(default_factory=list)

    def add(self, result: ProcessResult) -> None:
        """记录单品结果并更新对应统计。"""
        from meituan_lister.domain.rules import Outcome

        self.processed += 1
        self.results.append(result)
        if result.outcome in (Outcome.DONE, Outcome.SUBMITTED):
            self.done += 1
        elif result.outcome == Outcome.SKIP:
            self.skipped += 1
        elif result.outcome == Outcome.BLOCKED:
            self.blocked += 1
        elif result.outcome == Outcome.FAIL:
            self.failed += 1
        elif result.outcome == Outcome.NEED_HUMAN:
            self.need_human += 1
