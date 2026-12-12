"""Turnkey verification script for live OpenAI-compatible LLM integration & healing."""

import asyncio
import subprocess
import sys
import tempfile
from pathlib import Path

from diffguard.config import DiffGuardConfig
from diffguard.impact import CallGraphEngine, CoverageMapIndex
from diffguard.models.pipeline import GateStatus, RunConfig
from diffguard.pipeline import PipelineOrchestrator


async def _verify_live_pipeline() -> None:
    cfg = DiffGuardConfig()
    if not cfg.llm_api_key:
        print(
            "[BLOCKED] DIFFGUARD_LLM_API_KEY is not set.\n"
            "Copy .env.example to .env and fill in "
            "DIFFGUARD_LLM_API_KEY / DIFFGUARD_LLM_BASE_URL,\n"
            "then re-run: uv run python scripts/verify_llm_live.py"
        )
        raise SystemExit(1)

    print(
        f"[INFO] Testing live LLM pipeline with tier1={cfg.tier1_model}, "
        f"tier2={cfg.tier2_model}, base_url={cfg.llm_base_url}"
    )

    with tempfile.TemporaryDirectory(prefix="diffguard_llm_live_") as tmp:
        repo = Path(tmp)
        subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "verify@diffguard.dev"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "DiffGuard Verify"],
            cwd=repo,
            check=True,
            capture_output=True,
        )

        (repo / "src").mkdir()
        (repo / "tests").mkdir()
        (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
        pricing = repo / "src" / "pricing.py"
        pricing.write_text(
            "def ping() -> str:\n    return 'pong'\n",
            encoding="utf-8",
        )
        (repo / "tests" / "test_pricing.py").write_text(
            "from src.pricing import ping\n\n"
            "def test_ping() -> None:\n"
            "    assert ping() == 'pong'\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)

        CallGraphEngine().build(repo)
        CoverageMapIndex.run_and_build(repo, src_dir="src")

        pricing.write_text(
            "def ping() -> str:\n"
            "    return 'pong'\n\n"
            "def apply_vip_discount(amount: int, is_vip: bool) -> int:\n"
            '    """Give 20% off when is_vip and amount > 100."""\n'
            "    if is_vip and amount > 100:\n"
            "        return int(amount * 0.8)\n"
            "    return amount\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "feat: add apply_vip_discount"],
            cwd=repo,
            check=True,
            capture_output=True,
        )

        patch_path = repo / "live_ai.patch"
        report_path = repo / "live_report.md"
        verdict = await PipelineOrchestrator(config=cfg).run(
            RunConfig(
                repo_path=repo,
                base_ref="HEAD~1",
                head_ref="HEAD",
                budget_usd=cfg.max_cost_usd_per_pr,
                export_patch_path=patch_path,
                report_out_path=report_path,
            )
        )

        print(f"[RESULT] Gate Status   : {verdict.status.value}")
        print(f"[RESULT] Line Cov      : {verdict.incremental_line_coverage:.1%}")
        print(f"[RESULT] Branch Cov    : {verdict.incremental_branch_coverage:.1%}")
        if verdict.mutation_summary:
            print(
                f"[RESULT] Mutation Score: {verdict.mutation_summary.mutation_score:.1%} "
                f"({verdict.mutation_summary.killed}/{verdict.mutation_summary.total_generated})"
            )
        print(
            f"[RESULT] LLM Usage     : {verdict.total_tokens} tokens "
            f"(${verdict.total_cost_usd:.4f})"
        )
        print(f"[RESULT] Traces        : {[t.state for t in verdict.traces]}")

        if verdict.status == GateStatus.FAIL:
            raise SystemExit(1)


def main() -> None:
    asyncio.run(_verify_live_pipeline())


if __name__ == "__main__":
    sys.exit(main())
