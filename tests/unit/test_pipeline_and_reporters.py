"""Unit tests for GateEvaluator, Markdown reporter, git patch exporter, and CLI."""

import json
import re
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from diffguard.agent import BaseLLMClient, LLMResponse
from diffguard.cli.main import app
from diffguard.config import DiffGuardConfig
from diffguard.models import (
    FailureCategory,
    FailureDiagnosis,
    GateStatus,
    GateVerdict,
    ImpactResult,
    Mutant,
    MutantStatus,
    MutationSummary,
    RunConfig,
)
from diffguard.pipeline import GateEvaluator, PipelineOrchestrator
from diffguard.reporters import export_test_patch, render_markdown_report


def test_gate_evaluator_pass_warn_fail() -> None:
    ev = GateEvaluator(DiffGuardConfig())
    high_mut = MutationSummary(
        total_generated=4, killed=4, survived=0, timeout_killed=0, skipped=0, mutation_score=1.0
    )
    mid_mut = MutationSummary(
        total_generated=4, killed=2, survived=2, timeout_killed=0, skipped=0, mutation_score=0.50
    )

    s1, _ = ev.evaluate(True, 0.90, 0.85, high_mut, [])
    assert s1 == GateStatus.PASS

    s2, _ = ev.evaluate(True, 0.70, 0.70, mid_mut, [])
    assert s2 == GateStatus.WARN

    s3, _ = ev.evaluate(
        True,
        0.95,
        0.90,
        high_mut,
        [
            FailureDiagnosis(
                category=FailureCategory.ASSERTION_MISMATCH,
                failed_test_name="t",
                error_summary="assert",
                traceback_tail="",
                repairable=False,
                suspected_source_bug=True,
                reason="bug",
            )
        ],
    )
    assert s3 == GateStatus.FAIL


def test_markdown_report_and_git_apply_patch_exporter(tmp_path: Path) -> None:
    verdict = GateVerdict(
        run_id="run_01",
        status=GateStatus.WARN,
        impact=ImpactResult(
            selected_tests=["tests/test_a.py::test_1"],
            selection_reasons=[],
            total_tests_in_repo=5,
            reduction_ratio=0.8,
        ),
        incremental_line_coverage=0.75,
        incremental_branch_coverage=0.70,
        mutation_summary=MutationSummary(
            total_generated=1,
            killed=0,
            survived=1,
            timeout_killed=0,
            skipped=0,
            mutation_score=0.0,
            survived_mutants=[
                Mutant(
                    mutant_id="m1",
                    file_path="src/a.py",
                    line_no=10,
                    operator_name="BoundaryCompareSwap_GtToGtE",
                    original_code="x > 1",
                    mutated_code="x >= 1",
                    status=MutantStatus.SURVIVED,
                )
            ],
        ),
    )
    md = render_markdown_report(verdict)
    assert "WARN" in md
    assert "80.0%" in md
    assert "BoundaryCompareSwap_GtToGtE" in md

    # Init temp git repo to validate exported patch with `git apply --check`
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    patch_file = export_test_patch(
        {"tests/test_diffguard_a.py": "def test_boundary():\n    assert True\n"},
        tmp_path / "ai_tests.patch",
    )
    apply_check = subprocess.run(
        ["git", "apply", "--check", str(patch_file)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert apply_check.returncode == 0, apply_check.stderr


def test_cli_help_and_check_init_and_select(tmp_path: Path) -> None:
    runner = CliRunner()
    help_res = runner.invoke(app, ["--help"])
    assert help_res.exit_code == 0
    assert "check" in help_res.stdout
    assert "fix" in help_res.stdout
    assert "init" in help_res.stdout
    assert "select" in help_res.stdout
    assert "mcp" in help_res.stdout

    check_res = runner.invoke(app, ["check", "--help"])
    assert check_res.exit_code == 0
    plain_check_help = re.sub(r"\x1b\[[0-9;]*m", "", check_res.stdout)
    assert "--fast" in plain_check_help
    assert "--format" in plain_check_help

    # Run `diffguard index` and `diffguard select` on a real tmp git repo
    def _git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    _git("init")
    _git("config", "user.email", "t@e.com")
    _git("config", "user.name", "T")
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "m.py").write_text("def f(x):\n    return x + 1\n", encoding="utf-8")
    (tmp_path / "tests" / "test_m.py").write_text(
        "from src.m import f\ndef test_f():\n    assert f(1) == 2\n", encoding="utf-8"
    )
    _git("add", ".")
    _git("commit", "-m", "init")

    idx_res = runner.invoke(app, ["index", "--repo", str(tmp_path)])
    assert idx_res.exit_code == 0

    (tmp_path / "src" / "m.py").write_text("def f(x):\n    return x + 2\n", encoding="utf-8")
    _git("add", ".")
    _git("commit", "-m", "change")

    out_json = tmp_path / "sel.json"
    sel_res = runner.invoke(
        app,
        [
            "select",
            "--repo",
            str(tmp_path),
            "--base",
            "HEAD~1",
            "--head",
            "HEAD",
            "--output",
            str(out_json),
        ],
    )
    assert sel_res.exit_code == 0
    assert out_json.is_file()


class _FixedLLM(BaseLLMClient):
    def __init__(self, payloads: list[str]) -> None:
        self._payloads = list(payloads)

    async def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        model: str,
        temperature: float = 0.0,
    ) -> LLMResponse:
        content = self._payloads.pop(0) if self._payloads else '{"test_code":"","explanation":""}'
        return LLMResponse(
            content=content,
            model=model,
            prompt_tokens=10,
            completion_tokens=10,
            estimated_cost_usd=0.0,
        )


@pytest.mark.asyncio
async def test_orchestrator_caps_mutants_and_preserves_full_discovery_on_fallback(
    tmp_path: Path,
) -> None:
    def _git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    _git("init")
    _git("config", "user.email", "t@e.com")
    _git("config", "user.name", "T")
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "src" / "calc.py").write_text(
        "def base_fn(x: int) -> int:\n    return x + 1\n", encoding="utf-8"
    )
    (tmp_path / "tests" / "test_calc.py").write_text(
        "from src.calc import base_fn\n"
        "def test_base():\n"
        "    assert base_fn(1) == 2\n"
        "    assert base_fn(0) == -1\n",
        encoding="utf-8",
    )
    _git("add", ".")
    _git("commit", "-m", "base")

    # Touch src/__init__.py (forces fallback_full_run=True) and add multi-branch function
    (tmp_path / "src" / "__init__.py").write_text("FLAG = 1\n", encoding="utf-8")
    (tmp_path / "src" / "calc.py").write_text(
        "def base_fn(x: int) -> int:\n"
        "    if x > 0 and x < 10:\n"
        "        return x + 1\n"
        "    return x - 1\n\n"
        "def new_fn(y: int) -> int:\n"
        "    if y >= 5:\n"
        "        return y * 2\n"
        "    return 0\n",
        encoding="utf-8",
    )
    _git("add", ".")
    _git("commit", "-m", "pr")

    # AI only tests new_fn; base_fn is covered ONLY by existing test_calc.py during full discovery
    ai_payload = json.dumps(
        {
            "test_code": (
                "from src.calc import new_fn\n\n"
                "def test_new_fn():\n"
                "    assert new_fn(5) == 10\n"
                "    assert new_fn(4) == 0\n"
            ),
            "explanation": "covers new_fn",
        }
    )
    cfg = DiffGuardConfig(
        sandbox_mode="local",
        max_mutants_per_run=2,
        max_mutation_rounds=0,
        flaky_rounds=1,
        mutation_include_v15=False,
        mutation_workers=1,
    )
    verdict = await PipelineOrchestrator(
        config=cfg,
        llm_client=_FixedLLM([ai_payload, ai_payload]),
    ).run(RunConfig(repo_path=tmp_path, base_ref="HEAD~1", head_ref="HEAD"))

    assert verdict.impact.fallback_full_run is True
    assert verdict.mutation_summary is not None
    assert verdict.mutation_summary.total_generated == 2
    # Full discovery in step 8 includes test_calc.py covering base_fn + AI test covering new_fn
    assert verdict.incremental_line_coverage == 1.0


def test_gate_evaluator_medium_oracle_confidence_emits_warn() -> None:
    ev = GateEvaluator(DiffGuardConfig())
    high_mut = MutationSummary(
        total_generated=4, killed=4, survived=0, timeout_killed=0, skipped=0, mutation_score=1.0
    )
    med_bug = FailureDiagnosis(
        category=FailureCategory.ASSERTION_MISMATCH,
        failed_test_name="test_internal",
        error_summary="assert 1 == 2",
        traceback_tail="",
        repairable=False,
        suspected_source_bug=True,
        reason="Uncertain internal contract mismatch",
        oracle_confidence=0.65,
        differential_verified=False,
    )
    status, reasons = ev.evaluate(True, 0.95, 0.90, high_mut, [med_bug])
    assert status == GateStatus.WARN
    assert any("medium-confidence" in r for r in reasons)


def test_gate_evaluator_critical_path_tiered_thresholds() -> None:
    cfg = DiffGuardConfig(
        critical_path_patterns=["src/pay/*", "src/auth/*.py"],
        critical_min_line_coverage_pass=0.90,
        critical_min_line_coverage_fail=0.70,
        critical_min_mutation_score_pass=0.85,
        critical_min_mutation_score_fail=0.65,
    )
    ev = GateEvaluator(cfg)
    mut = MutationSummary(
        total_generated=10, killed=8, survived=2, timeout_killed=0, skipped=0, mutation_score=0.80
    )

    # Normal module: 82% line cov (>=80%) & 80% mut (>=75%) -> PASS
    normal_status, _ = ev.evaluate(True, 0.82, 0.80, mut, [], changed_files=["src/utils.py"])
    assert normal_status == GateStatus.PASS

    # Critical module: 82% < 90% and 80% < 85% -> WARN with critical module tag
    crit_warn, warn_reasons = ev.evaluate(
        True, 0.82, 0.80, mut, [], changed_files=["src/pay/checkout.py"]
    )
    assert crit_warn == GateStatus.WARN
    assert any("[critical module: src/pay/checkout.py]" in r for r in warn_reasons)

    # Critical module below critical fail threshold (68% < 70%) -> FAIL
    crit_fail, fail_reasons = ev.evaluate(
        True, 0.68, 0.80, mut, [], changed_files=["src/auth/token.py"]
    )
    assert crit_fail == GateStatus.FAIL
    assert any("below fail threshold 70.0%" in r for r in fail_reasons)


class _MutantEchoLLM(BaseLLMClient):
    """Test double that injects a failing assertion + claims the survived mutant as equivalent."""

    def __init__(self, draft_payload: str, oracle_review_payload: str) -> None:
        self._draft_payload = draft_payload
        self._oracle_review_payload = oracle_review_payload
        self._calls = 0

    async def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        model: str,
        temperature: float = 0.0,
    ) -> LLMResponse:
        import re

        self._calls += 1
        if self._calls == 1:
            content = self._draft_payload
        elif "### Survived Mutants" in user_prompt:
            m = re.search(r"Mutant `([^`]+)`", user_prompt)
            mid = m.group(1) if m else "unknown"
            content = json.dumps(
                {
                    "test_code": (
                        "from src.calc import discount\n\n"
                        "def test_bad_guess():\n"
                        "    assert discount(100, True, False) == 999\n"
                    ),
                    "explanation": "attempted reinforcement + equivalent claim",
                    "equivalent_mutants": [
                        {
                            "mutant_id": mid,
                            "reason": "Provably identical under documented domain assumptions.",
                        }
                    ],
                }
            )
        else:
            content = self._oracle_review_payload
        return LLMResponse(
            content=content,
            model=model,
            prompt_tokens=10,
            completion_tokens=10,
            estimated_cost_usd=0.0,
        )


@pytest.mark.asyncio
async def test_orchestrator_safe_reinforcement_preserves_pass_and_surfaces_equivalent_claims(
    tmp_path: Path,
) -> None:
    def _git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    _git("init")
    _git("config", "user.email", "t@e.com")
    _git("config", "user.name", "T")
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "src" / "calc.py").write_text(
        "def base() -> int:\n    return 1\n", encoding="utf-8"
    )
    (tmp_path / "tests" / "test_calc.py").write_text(
        "from src.calc import base\ndef test_base():\n    assert base() == 1\n",
        encoding="utf-8",
    )
    _git("add", ".")
    _git("commit", "-m", "base")

    # 5 changed lines: 4 covered (80% >= PASS) and 1 uncovered (triggers Step 4 draft generation)
    (tmp_path / "src" / "calc.py").write_text(
        "def base() -> int:\n"
        "    return 1\n\n"
        "def discount(price: int, vip: bool, coupon: bool) -> int:\n"
        "    if vip and coupon:\n"
        "        return price - 20\n"
        "    return price\n\n"
        "def extra_note() -> str:\n"
        "    return 'ok'\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_calc.py").write_text(
        "from src.calc import base, discount\n\n"
        "def test_base():\n"
        "    assert base() == 1\n\n"
        "def test_discount_both():\n"
        "    assert discount(100, True, True) == 80\n"
        "    assert discount(100, False, False) == 100\n",
        encoding="utf-8",
    )
    _git("add", ".")
    _git("commit", "-m", "pr")

    draft_ok = json.dumps(
        {
            "test_code": (
                "from src.calc import extra_note\n\n"
                "def test_extra_note():\n    assert extra_note() == 'ok'\n"
            ),
            "explanation": "covers extra_note",
        }
    )
    oracle_review = json.dumps(
        {
            "likely_source_bug": True,
            "confidence": 0.90,
            "analysis": "Non-differential reinforcement draft assertion mismatch.",
        }
    )
    cfg = DiffGuardConfig(
        sandbox_mode="local",
        mutation_include_v15=False,
        mutation_workers=1,
        max_mutation_rounds=2,
        flaky_rounds=1,
    )
    verdict = await PipelineOrchestrator(
        config=cfg,
        llm_client=_MutantEchoLLM(draft_ok, oracle_review),
    ).run(RunConfig(repo_path=tmp_path, base_ref="HEAD~1", head_ref="HEAD"))

    # Pre-reinforcement already PASS (80% baseline cov + 6/7=85.7% mut) -> stays PASS!
    assert verdict.status == GateStatus.PASS
    assert verdict.suspected_bugs == []
    assert any(t.state == "SAFE_REINFORCEMENT_DISCARDED" for t in verdict.traces)
    assert verdict.mutation_summary is not None
    assert verdict.mutation_summary.survived >= 1
    assert verdict.mutation_summary.mutation_score < 1.0
    assert any(
        m.suspected_equivalent_reason == "Provably identical under documented domain assumptions."
        for m in verdict.mutation_summary.survived_mutants
    )
    md = render_markdown_report(verdict)
    assert "Suspected Equivalent Mutants" in md
    assert "Provably identical under documented domain assumptions." in md
