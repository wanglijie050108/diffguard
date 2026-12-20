"""Call graph and RTS impact selection domain models."""

from typing import Literal

from pydantic import BaseModel, Field


class SymbolDef(BaseModel):
    """静态解析提取出的函数/方法/类符号定义。"""

    node_id: str  # e.g. "src/pkg/mod.py::ClassName.method" or "tests/test_a.py::test_fn"
    file_path: str
    symbol_name: str
    qualified_name: str
    symbol_type: str  # "function" | "method" | "class"
    start_line: int
    end_line: int
    is_test: bool = False


class CallEdge(BaseModel):
    """静态调用边：caller_id -> callee_name。"""

    caller_id: str
    callee_name: str
    file_path: str
    line_no: int


class SelectionReason(BaseModel):
    """解释为什么选中某条测试（可审计、可展示）。"""

    test_node_id: str  # 例如 "tests/test_order.py::test_vip_discount"
    source: str  # "dynamic_coverage" | "static_call_graph" | "direct_test_diff"
    matched_symbol: str | None = None
    hop_distance: int = 0  # 静态调用图跳数（动态映射为 0）


class ImpactResult(BaseModel):
    """模块一输出的精准回归影响分析结果。"""

    selected_tests: list[str]
    selection_reasons: list[SelectionReason]
    total_tests_in_repo: int
    fallback_full_run: bool = False
    fallback_reason: str | None = None
    recall_confidence: Literal[
        "HIGH_DYNAMIC", "FALLBACK_FULL", "LOW_STATIC_ONLY", "ON_DEMAND_LOCAL", "NO_COVERAGE"
    ] = "HIGH_DYNAMIC"
    reduction_ratio: float = Field(ge=0.0, le=1.0, description="测试集缩减比例")
