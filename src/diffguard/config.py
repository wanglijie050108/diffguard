"""Global configuration and gate thresholds via Pydantic Settings."""

from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class DiffGuardConfig(BaseSettings):
    """DiffGuard 全局配置（支持环境变量 `DIFFGUARD_*` 与 `.env` 自动加载）。"""

    model_config = SettingsConfigDict(
        env_prefix="DIFFGUARD_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- 模块一：精准选测 (RTS) 配置 ---
    max_bfs_depth: int = Field(default=4, ge=1)
    max_index_commit_lag: int = Field(default=50, ge=1)
    src_dir: str = "src"

    # --- 本地隔离沙箱配置 ---
    sandbox_policy: Literal["audit-ro", "worktree", "off"] = "audit-ro"
    fallback_worktree: bool = Field(
        default=False,
        description="Retry UNSAFE_LOCAL or HOOK_MISSED mutants in an isolated git worktree.",
    )
    target_python: str = Field(
        default="",
        description="Optional target repo Python executable (auto-detected from .venv if empty)",
    )
    sandbox_timeout_sec: int = Field(default=30, ge=1)
    sandbox_pytest_args: list[str] = Field(default_factory=list)
    mcp_time_budget_sec: int = Field(default=20, ge=1)

    # --- 增量变异与反 Flaky 配置 ---
    mutation_workers: int = Field(default=4, ge=1)
    mutation_include_v15: bool = True
    max_mutants_per_run: int = Field(default=20, ge=0)
    skip_unsafe_local: bool = Field(
        default=True,
        description=(
            "In local sandbox mode, skip mutating functions with high-risk destructive calls"
        ),
    )
    flaky_rounds: int = Field(default=3, ge=1)
    flaky_seeds: list[int] = Field(default_factory=lambda: [101, 202, 303])

    # --- 门禁阈值配置 ---
    critical_file_globs: list[str] = Field(
        default_factory=list,
        description=(
            "Non-.py file globs forcing full-suite RTS fallback "
            "(e.g., ['**/*.sql', 'templates/**'])"
        ),
    )
    min_line_coverage_pass: float = Field(default=0.80, ge=0.0, le=1.0)
    min_line_coverage_fail: float = Field(default=0.50, ge=0.0, le=1.0)
    min_mutation_score_pass: float = Field(default=0.75, ge=0.0, le=1.0)
    min_mutation_score_fail: float = Field(default=0.50, ge=0.0, le=1.0)
    critical_path_patterns: list[str] = Field(
        default_factory=list,
        description=(
            "Glob patterns for high-risk modules requiring stricter gate thresholds "
            "(e.g., ['src/pay/*', 'src/auth/*'])"
        ),
    )
    critical_min_line_coverage_pass: float = Field(default=0.90, ge=0.0, le=1.0)
    critical_min_line_coverage_fail: float = Field(default=0.70, ge=0.0, le=1.0)
    critical_min_mutation_score_pass: float = Field(default=0.85, ge=0.0, le=1.0)
    critical_min_mutation_score_fail: float = Field(default=0.65, ge=0.0, le=1.0)
