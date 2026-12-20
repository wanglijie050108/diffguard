"""Global configuration and budget thresholds via Pydantic Settings."""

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

    # --- LLM 与分级路由配置 ---
    llm_api_key: str = Field(default="", description="OpenAI-compatible API key")
    llm_base_url: str = Field(
        default="https://api.openai.com/v1",
        description="OpenAI-compatible base URL",
    )
    tier1_model: str = Field(
        default="gpt-4o-mini",
        description="Tier-1 lightweight model for drafts and simple syntax repair",
    )
    tier2_model: str = Field(
        default="gpt-4o",
        description="Tier-2 strong reasoning model for hard repairs, oracle review, and mutants",
    )
    tier1_input_cost_per_1m: float = 0.15
    tier1_output_cost_per_1m: float = 0.60
    tier2_input_cost_per_1m: float = 2.50
    tier2_output_cost_per_1m: float = 10.00
    max_cost_usd_per_pr: float = Field(default=0.50, ge=0.0)
    enable_prompt_cache: bool = True

    # --- 上下文与受控自愈状态机配置 ---
    context_token_budget: int = Field(default=6000, ge=500)
    max_repair_rounds: int = Field(default=3, ge=0)
    max_mutation_rounds: int = Field(default=2, ge=0)
    max_regen_after_dismiss: int = Field(default=1, ge=0)
    max_oracle_reviews_per_pr: int = Field(default=2, ge=0)
    oracle_fail_confidence: float = Field(default=0.85, ge=0.0, le=1.0)
    oracle_warn_confidence: float = Field(default=0.55, ge=0.0, le=1.0)

    # --- 模块一：精准选测 (RTS) 配置 ---
    max_bfs_depth: int = Field(default=4, ge=1)
    max_index_commit_lag: int = Field(default=50, ge=1)
    src_dir: str = "src"

    # --- 安全沙箱配置 ---
    sandbox_mode: Literal["auto", "docker", "local"] = "auto"
    sandbox_policy: Literal["audit-ro", "worktree", "off"] = "audit-ro"
    fallback_worktree: bool = Field(
        default=False,
        description="Retry UNSAFE_LOCAL or HOOK_MISSED mutants in an isolated git worktree.",
    )
    target_python: str = Field(
        default="",
        description="Optional target repo Python executable (auto-detected from .venv if empty)",
    )
    sandbox_image: str = "diffguard-sandbox:latest"
    sandbox_auto_build_deps: bool = True
    sandbox_timeout_sec: int = Field(default=30, ge=1)
    sandbox_mem_limit: str = "512m"
    sandbox_nano_cpus: int = 1_000_000_000
    sandbox_pids_limit: int = 128
    sandbox_pytest_args: list[str] = Field(default_factory=list)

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
