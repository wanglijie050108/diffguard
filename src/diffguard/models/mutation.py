"""Incremental AST mutation testing domain models."""

from enum import StrEnum

from pydantic import BaseModel, Field


class MutantStatus(StrEnum):
    """单个变异体的执行状态。"""

    KILLED = "killed"  # 测试失败 -> 变异体被杀死（有效拦截）
    SURVIVED = "survived"  # 已覆盖行测试仍全过 -> 断言盲区
    NO_COVERAGE = "no_coverage"  # 未覆盖行 -> 缺少到达路径的测试
    UNSAFE_SKIPPED = "unsafe_skipped"  # 本地模式显式跳过的高危副作用变异
    TIMEOUT = "timeout"  # 变异引发死循环 -> 等效杀死
    EQUIVALENT_SKIPPED = "skipped"  # 等价/无副作用变异（如日志、docstring）
    COMPILE_ERROR = "compile_error"


class Mutant(BaseModel):
    """单个 Diff 级增量 AST 变异体。"""

    mutant_id: str
    file_path: str
    line_no: int
    operator_name: str  # 例如 "BoundaryCompareSwap_GtToGtE"
    original_code: str
    mutated_code: str
    status: MutantStatus
    killing_test: str | None = None
    duration_ms: int = 0
    suspected_equivalent_reason: str | None = None
    kill_hint: str = ""
    unsafe_side_effect_reasons: list[str] = Field(default_factory=list)


class MutationSummary(BaseModel):
    """增量变异测试汇总指标。"""

    total_generated: int
    total_candidates: int = 0
    sampled: bool = False
    killed: int
    survived: int
    no_coverage: int = 0
    unsafe_skipped: int = 0
    timeout_killed: int
    skipped: int
    hook_fallback_count: int = 0
    mutation_score: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="(killed + timeout) / (killed + timeout + survived + no_coverage)",
    )
    covered_mutation_score: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="(killed + timeout) / (killed + timeout + survived)",
    )
    survived_mutants: list[Mutant] = Field(default_factory=list)
    no_coverage_mutants: list[Mutant] = Field(default_factory=list)
    unsafe_warnings: list[str] = Field(default_factory=list)
