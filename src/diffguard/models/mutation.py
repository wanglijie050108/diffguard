"""Incremental AST mutation testing domain models."""

from enum import StrEnum

from pydantic import BaseModel, Field


class MutantStatus(StrEnum):
    """单个变异体的执行状态。"""

    KILLED = "killed"  # exit_code == 1 测试真实失败 -> 变异体被杀死（有效拦截）
    SURVIVED = "survived"  # exit_code == 0 且 hook 命中 -> 断言盲区
    NO_COVERAGE = "no_coverage"  # 未覆盖行 0ms 短路 -> 缺少到达路径的测试
    NO_TESTS = "no_tests"  # pytest exit_code == 5（未收集到任何测试）
    UNSAFE_LOCAL = "unsafe_local"  # audit_violation.jsonl 非空（触发写保护/越权拦截）
    UNSAFE_SKIPPED = "unsafe_skipped"  # 本地模式显式跳过的高危副作用变异（兼容保留）
    TIMEOUT = "timeout"  # 超过单变异体超时阈值（不计入得分分母）
    INVALID = "invalid"  # pytest exit_code in (2, 3, 4) 或非预期非零（绝不计入 KILLED）
    HOOK_MISSED = "hook_missed"  # hook_hit.flag 缺失（绝不判 SURVIVED）
    EQUIVALENT_SKIPPED = "skipped"  # 等价/无副作用变异（如日志、docstring）
    SKIPPED_SYNTAX = "skipped_syntax"  # compile() 语法预检丢弃
    COMPILE_ERROR = "compile_error"  # 兼容保留


class Mutant(BaseModel):
    """单个 Diff 级增量变异体。"""

    mutant_id: str
    file_path: str
    line_no: int
    end_line: int | None = None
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
    no_tests: int = 0
    unsafe_local: int = 0
    unsafe_skipped: int = 0
    invalid: int = 0
    hook_missed: int = 0
    timeout_count: int = 0
    timeout_killed: int = Field(
        default=0,
        description="Deprecated in v2.0; always 0 because TIMEOUT is excluded from KILLED.",
    )
    skipped: int
    cached_killed_total: int = 0
    hook_fallback_count: int = 0
    truncated: bool = False
    mutation_score: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="killed / (killed + survived + no_coverage)",
    )
    covered_mutation_score: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="killed / (killed + survived)",
    )
    survived_mutants: list[Mutant] = Field(default_factory=list)
    no_coverage_mutants: list[Mutant] = Field(default_factory=list)
    unsafe_warnings: list[str] = Field(default_factory=list)
