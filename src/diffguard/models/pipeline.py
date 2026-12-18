"""Pipeline execution trace and gate verdict domain models."""

from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, Field

from diffguard.models.execution import FailureDiagnosis
from diffguard.models.graph import ImpactResult
from diffguard.models.mutation import MutationSummary


class AgentStepTrace(BaseModel):
    """单步 Agent 执行可观测轨迹。"""

    step_index: int
    state: str  # e.g. "GENERATE_DRAFT", "REPAIR", "MUTATION_GUIDED_GEN"
    model_used: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    estimated_cost_usd: float = 0.0
    sandbox_exit_code: int | None = None
    note: str = ""


class GateStatus(StrEnum):
    """PR 质量门禁最终状态。"""

    PASS = "PASS"
    WARN = "WARN"
    FAIL = "FAIL"


class RunConfig(BaseModel):
    """单次流水线运行参数契约。"""

    repo_path: Path
    base_ref: str = "HEAD~1"
    head_ref: str = "HEAD"
    working_tree: bool = False
    staged: bool = False
    fast_static_only: bool = False
    apply_changes: bool = False
    budget_usd: float = Field(default=0.50, ge=0.0)
    no_ai: bool = False
    export_patch_path: Path | None = None
    report_out_path: Path | None = None


class GateVerdict(BaseModel):
    """单次 PR 质量门禁最终判决。"""

    run_id: str
    status: GateStatus
    impact: ImpactResult
    incremental_line_coverage: float | None = Field(default=None, ge=0.0, le=1.0)
    incremental_branch_coverage: float | None = Field(default=None, ge=0.0, le=1.0)
    uncovered_lines_by_file: dict[str, list[int]] = Field(default_factory=dict)
    untracked_non_py_files: list[str] = Field(default_factory=list)
    hook_fallback_count: int = 0
    mutation_summary: MutationSummary | None = None
    accepted_test_patches: list[Path] = Field(default_factory=list)
    applied_test_files: list[str] = Field(default_factory=list)
    generated_patch_content: str | None = None
    flaky_rejected_count: int = 0
    suspected_bugs: list[FailureDiagnosis] = Field(default_factory=list)
    total_tokens: int = 0
    total_cost_usd: float = 0.0
    traces: list[AgentStepTrace] = Field(default_factory=list)
    summary_reasons: list[str] = Field(default_factory=list)
