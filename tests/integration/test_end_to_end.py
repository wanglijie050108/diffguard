"""End-to-end integration tests for the complete DiffGuard pipeline."""

import json
import subprocess
from pathlib import Path

import pytest

from diffguard.agent import BaseLLMClient, LLMResponse
from diffguard.config import DiffGuardConfig
from diffguard.impact import CallGraphEngine, CoverageMapIndex
from diffguard.models.execution import FailureCategory
from diffguard.models.pipeline import GateStatus, RunConfig
from diffguard.pipeline import PipelineOrchestrator


class EndToEndScriptedLLM(BaseLLMClient):
    """Deterministic LLM double simulating draft -> repair -> mutation reinforcement."""

    def __init__(self, script: list[tuple[str, float]]) -> None:
        self.script = list(script)
        self.prompts_seen: list[tuple[str, str]] = []

    async def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        model: str,
        temperature: float = 0.0,
    ) -> LLMResponse:
        self.prompts_seen.append((model, user_prompt))
        payload, cost = self.script.pop(0)
        return LLMResponse(
            content=payload,
            model=model,
            prompt_tokens=200,
            completion_tokens=100,
            estimated_cost_usd=cost,
        )


def _init_git_repo(repo: Path) -> None:
    def _git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

    _git("init")
    _git("config", "user.email", "ci@diffguard.dev")
    _git("config", "user.name", "DiffGuard CI")


@pytest.mark.asyncio
async def test_e2e_healing_mutation_reinforcement_flaky_guard_pass(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "__init__.py").write_text("", encoding="utf-8")

    pricing = tmp_path / "src" / "pricing.py"
    pricing.write_text(
        "def helper_tax(x: int) -> int:\n"
        "    return x + 1\n\n"
        "def unrelated_calc(x: int) -> int:\n"
        "    return x * 2\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_pricing.py").write_text(
        "from src.pricing import helper_tax, unrelated_calc\n\n"
        "def test_helper_tax():\n"
        "    assert helper_tax(5) == 6\n\n"
        "def test_unrelated_calc():\n"
        "    assert unrelated_calc(4) == 8\n",
        encoding="utf-8",
    )

    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=tmp_path, check=True, capture_output=True)

    # Index base commit
    cg = CallGraphEngine()
    cg.build(tmp_path)
    CoverageMapIndex.run_and_build(tmp_path, src_dir="src")

    # PR commit: add discount function with boundary condition `amount > 100`
    pricing.write_text(
        "def helper_tax(x: int) -> int:\n"
        "    return x + 1\n\n"
        "def unrelated_calc(x: int) -> int:\n"
        "    return x * 2\n\n"
        "def calculate_discount(amount: int) -> int:\n"
        "    if amount > 100:\n"
        "        return amount - 20\n"
        "    return amount\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "feat: add calculate_discount"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )

    # Scripted AI progression:
    # 1. Draft has wrong import path -> fails with ModuleNotFoundError
    # 2. Repair fixes import and covers >100 and <100, leaving `amount > 100` vs `>=` SURVIVED
    # 3. Mutation reinforcement adds exact boundary `amount == 100` assertion, killing mutant!
    draft_broken = json.dumps(
        {
            "test_code": (
                "from src.pricing_typo import calculate_discount\n"
                "def test_discount():\n"
                "    assert calculate_discount(150) == 130\n"
            ),
            "explanation": "initial draft",
        }
    )
    repaired_weak = json.dumps(
        {
            "test_code": (
                "from src.pricing import calculate_discount\n"
                "def test_discount_high():\n"
                "    assert calculate_discount(150) == 130\n"
                "def test_discount_low():\n"
                "    assert calculate_discount(50) == 50\n"
            ),
            "explanation": "repaired import",
        }
    )
    reinforced_strong = json.dumps(
        {
            "test_code": (
                "from src.pricing import calculate_discount\n"
                "def test_discount_high():\n"
                "    assert calculate_discount(150) == 130\n"
                "def test_discount_low():\n"
                "    assert calculate_discount(50) == 50\n"
                "def test_discount_exact_boundary():\n"
                "    assert calculate_discount(100) == 100\n"
            ),
            "explanation": "added boundary assertion for amount == 100",
        }
    )

    llm = EndToEndScriptedLLM(
        [
            (draft_broken, 0.01),
            (repaired_weak, 0.01),
            (reinforced_strong, 0.02),
        ]
    )
    cfg = DiffGuardConfig(
        sandbox_mode="local",
        mutation_include_v15=False,
        mutation_workers=2,
        flaky_rounds=3,
    )
    orchestrator = PipelineOrchestrator(config=cfg, llm_client=llm)

    patch_out = tmp_path / "ai_tests.patch"
    report_out = tmp_path / "diffguard_report.md"

    verdict = await orchestrator.run(
        RunConfig(
            repo_path=tmp_path,
            base_ref="HEAD~1",
            head_ref="HEAD",
            budget_usd=0.50,
            export_patch_path=patch_out,
            report_out_path=report_out,
        )
    )

    assert verdict.status == GateStatus.PASS
    assert verdict.incremental_line_coverage == 1.0
    assert verdict.flaky_rejected_count == 0
    assert verdict.suspected_bugs == []
    assert verdict.mutation_summary is not None
    assert verdict.mutation_summary.survived == 0
    assert verdict.mutation_summary.mutation_score == 1.0
    assert len(verdict.accepted_test_patches) == 1
    assert patch_out.is_file()
    assert report_out.is_file()

    # Verify trace includes DRAFT -> REPAIR -> ACCEPTED -> MUTATION_GUIDED_GEN
    states = [t.state for t in verdict.traces]
    assert "GENERATE_DRAFT" in states
    assert "REPAIR" in states
    assert "MUTATION_GUIDED_GEN" in states

    # Verify patch applies cleanly to the git repository
    apply_res = subprocess.run(
        ["git", "apply", "--check", str(patch_out)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert apply_res.returncode == 0, apply_res.stderr


@pytest.mark.asyncio
async def test_e2e_test_oracle_lock_on_suspected_source_bug(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "__init__.py").write_text("", encoding="utf-8")

    mod = tmp_path / "src" / "wallet.py"
    mod.write_text("def ping() -> str:\n    return 'ok'\n", encoding="utf-8")
    (tmp_path / "tests" / "test_wallet.py").write_text(
        "from src.wallet import ping\ndef test_ping():\n    assert ping() == 'ok'\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=tmp_path, check=True, capture_output=True)

    cg = CallGraphEngine()
    cg.build(tmp_path)
    CoverageMapIndex.run_and_build(tmp_path, src_dir="src")

    # Buggy PR: returns wrong discounted amount
    mod.write_text(
        "def ping() -> str:\n"
        "    return 'ok'\n\n"
        "def discount(price: int) -> int:\n"
        "    return int(price * 0.2)  # Bug: should be 0.8\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "buggy discount"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )

    draft = json.dumps(
        {
            "test_code": (
                "from src.wallet import discount\n"
                "def test_discount():\n"
                "    assert discount(100) == 80\n"
            ),
            "explanation": "20% off 100 should be 80",
        }
    )
    oracle_review = json.dumps(
        {
            "likely_source_bug": True,
            "confidence": 0.95,
            "analysis": "discount(100) returned 20 instead of 80.",
        }
    )

    llm = EndToEndScriptedLLM([(draft, 0.01), (oracle_review, 0.02)])
    cfg = DiffGuardConfig(sandbox_mode="local", mutation_include_v15=False)
    orchestrator = PipelineOrchestrator(config=cfg, llm_client=llm)

    verdict = await orchestrator.run(
        RunConfig(repo_path=tmp_path, base_ref="HEAD~1", head_ref="HEAD")
    )

    assert verdict.status == GateStatus.FAIL
    assert len(verdict.suspected_bugs) == 1
    assert verdict.suspected_bugs[0].category == FailureCategory.ASSERTION_MISMATCH
    assert not any(t.state == "REPAIR" for t in verdict.traces)
    assert any(t.state == "SUSPECTED_BUG_FOUND" for t in verdict.traces)
