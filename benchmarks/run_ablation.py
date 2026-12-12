"""Ablation study harness comparing G0 (raw LLM), G1 (healing), and G2 (mutation-gated)."""

import argparse
import asyncio
import json
from dataclasses import asdict, dataclass
from pathlib import Path

from diffguard.config import DiffGuardConfig
from diffguard.models.pipeline import RunConfig
from diffguard.pipeline.orchestrator import PipelineOrchestrator


@dataclass
class AblationMetrics:
    """Single strategy run metrics for benchmark comparison."""

    group: str
    repo_name: str
    base_ref: str
    head_ref: str
    gate_status: str
    rts_selected: int
    rts_total: int
    rts_reduction_ratio: float
    incremental_line_coverage: float
    incremental_branch_coverage: float
    mutation_score: float
    flaky_rejected_count: int
    total_tokens: int
    total_cost_usd: float


async def run_single_experiment(
    repo_path: Path,
    base_ref: str,
    head_ref: str,
    group: str,
    budget_usd: float = 0.50,
) -> AblationMetrics:
    """Execute DiffGuard pipeline configured for G0/G1/G2 ablation groups."""
    if group == "G0":
        cfg = DiffGuardConfig(
            max_repair_rounds=0,
            max_mutation_rounds=0,
            flaky_rounds=1,
            max_cost_usd_per_pr=budget_usd,
        )
    elif group == "G1":
        cfg = DiffGuardConfig(
            max_repair_rounds=3,
            max_mutation_rounds=0,
            flaky_rounds=1,
            max_cost_usd_per_pr=budget_usd,
        )
    else:
        cfg = DiffGuardConfig(
            max_repair_rounds=3,
            max_mutation_rounds=2,
            flaky_rounds=3,
            max_cost_usd_per_pr=budget_usd,
        )

    orchestrator = PipelineOrchestrator(config=cfg)
    verdict = await orchestrator.run(
        RunConfig(
            repo_path=repo_path,
            base_ref=base_ref,
            head_ref=head_ref,
            budget_usd=budget_usd,
            no_ai=not bool(cfg.llm_api_key),
        )
    )
    mut_score = verdict.mutation_summary.mutation_score if verdict.mutation_summary else 1.0
    return AblationMetrics(
        group=group,
        repo_name=repo_path.name,
        base_ref=base_ref,
        head_ref=head_ref,
        gate_status=verdict.status.value,
        rts_selected=len(verdict.impact.selected_tests),
        rts_total=verdict.impact.total_tests_in_repo,
        rts_reduction_ratio=verdict.impact.reduction_ratio,
        incremental_line_coverage=verdict.incremental_line_coverage,
        incremental_branch_coverage=verdict.incremental_branch_coverage,
        mutation_score=mut_score,
        flaky_rejected_count=verdict.flaky_rejected_count,
        total_tokens=verdict.total_tokens,
        total_cost_usd=verdict.total_cost_usd,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="DiffGuard G0/G1/G2 Ablation Experiment Runner")
    parser.add_argument("--repo", type=Path, required=True, help="Local cloned target repo path")
    parser.add_argument("--base", type=str, default="HEAD~1", help="Base commit SHA")
    parser.add_argument("--head", type=str, default="HEAD", help="Head commit SHA")
    parser.add_argument("--budget-usd", type=float, default=0.50, help="Budget per PR in USD")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("ablation_results.json"),
        help="Output JSON report path",
    )
    args = parser.parse_args()

    async def _run_all() -> list[dict]:
        results = []
        for group in ("G0", "G1", "G2"):
            metrics = await run_single_experiment(
                repo_path=args.repo.resolve(),
                base_ref=args.base,
                head_ref=args.head,
                group=group,
                budget_usd=args.budget_usd,
            )
            results.append(asdict(metrics))
        return results

    records = asyncio.run(_run_all())
    args.output.write_text(json.dumps(records, indent=2), encoding="utf-8")
    print(f"Saved ablation results to {args.output}")


if __name__ == "__main__":
    main()
