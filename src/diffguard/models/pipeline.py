"""Pipeline run configuration and deterministic gate verdict domain models."""

from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, Field

from diffguard.models.execution import FailureDiagnosis
from diffguard.models.graph import ImpactResult
from diffguard.models.mutation import MutationSummary


class GateStatus(StrEnum):
    """PR 质量门禁最终状态。"""

    PASS = "PASS"
    WARN = "WARN"
    PARTIAL = "PARTIAL"
    FAIL = "FAIL"


class RunConfig(BaseModel):
    """单次确定性验证流水线参数契约。"""

    repo_path: Path
    base_ref: str = "HEAD~1"
    head_ref: str = "HEAD"
    working_tree: bool = False
    staged: bool = False
    static_only: bool = Field(
        default=False,
        validation_alias=AliasChoices("static_only", "fast_static_only"),
    )
    on_demand_coverage: bool = False
    time_budget_sec: float | None = Field(default=None, gt=0.0)
    report_out_path: Path | None = None


class GateVerdict(BaseModel):
    """单次 PR 质量门禁最终判决。"""

    run_id: str
    status: GateStatus
    impact: ImpactResult
    baseline_passed: bool = True
    recall_confidence: str = "HIGH_DYNAMIC"
    execution_scope: Literal["FAST_ADDED_NODEIDS", "ON_DEMAND_LOCAL", "FULL"] = "FULL"
    unrun_scope_note: str | None = None
    truncated: bool = False
    incremental_line_coverage: float | None = Field(default=None, ge=0.0, le=1.0)
    incremental_branch_coverage: float | None = Field(default=None, ge=0.0, le=1.0)
    uncovered_lines_by_file: dict[str, list[int]] = Field(default_factory=dict)
    untracked_non_py_files: list[str] = Field(default_factory=list)
    deletion_audit_warnings: list[str] = Field(default_factory=list)
    deleted_logic_alerts: list[dict[str, Any]] = Field(default_factory=list)
    cov_context_used: bool | None = None
    cached_killed_total: int = 0
    hook_fallback_count: int = 0
    mutation_summary: MutationSummary | None = None
    suspected_bugs: list[FailureDiagnosis] = Field(default_factory=list)
    summary_reasons: list[str] = Field(default_factory=list)
    repair_context: str | None = None
