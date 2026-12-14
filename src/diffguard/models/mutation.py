"""Incremental AST mutation testing domain models."""

from enum import StrEnum

from pydantic import BaseModel, Field


class MutantStatus(StrEnum):
    """单个变异体的执行状态。"""

    KILLED = "killed"  # 测试失败 -> 变异体被杀死（有效拦截）
    SURVIVED = "survived"  # 测试全过 -> 变异体幸存（断言盲区）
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


class MutationSummary(BaseModel):
    """增量变异测试汇总指标。"""

    total_generated: int
    total_candidates: int = 0
    sampled: bool = False
    killed: int
    survived: int
    timeout_killed: int
    skipped: int
    mutation_score: float = Field(ge=0.0, le=1.0, description="(killed + timeout) / valid_total")
    survived_mutants: list[Mutant] = Field(default_factory=list)
