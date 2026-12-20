"""End-to-end deterministic integration tests for the DiffGuard v2.0 verification kernel."""

import subprocess
from pathlib import Path

import pytest

from diffguard.config import DiffGuardConfig
from diffguard.impact import CallGraphEngine, CoverageMapIndex
from diffguard.models.pipeline import GateStatus, RunConfig
from diffguard.pipeline import PipelineOrchestrator


def _init_git_repo(repo: Path) -> None:
    def _git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

    _git("init")
    _git("config", "user.email", "ci@diffguard.dev")
    _git("config", "user.name", "DiffGuard CI")


@pytest.mark.asyncio
async def test_e2e_deterministic_rts_coverage_and_mutation_pass(tmp_path: Path) -> None:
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

    cg = CallGraphEngine()
    cg.build(tmp_path)
    CoverageMapIndex.run_and_build(tmp_path, src_dir="src")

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
    (tmp_path / "tests" / "test_pricing.py").write_text(
        "from src.pricing import calculate_discount, helper_tax, unrelated_calc\n\n"
        "def test_helper_tax():\n"
        "    assert helper_tax(5) == 6\n\n"
        "def test_unrelated_calc():\n"
        "    assert unrelated_calc(4) == 8\n\n"
        "def test_discount_boundaries():\n"
        "    assert calculate_discount(150) == 130\n"
        "    assert calculate_discount(100) == 100\n"
        "    assert calculate_discount(50) == 50\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "feat: add calculate_discount"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )

    cfg = DiffGuardConfig(mutation_include_v15=False, mutation_workers=2)
    report_out = tmp_path / "diffguard_report.md"
    verdict = await PipelineOrchestrator(config=cfg).run(
        RunConfig(
            repo_path=tmp_path,
            base_ref="HEAD~1",
            head_ref="HEAD",
            report_out_path=report_out,
        )
    )

    assert verdict.status == GateStatus.PASS
    assert verdict.recall_confidence == "HIGH_DYNAMIC"
    assert verdict.incremental_line_coverage == 1.0
    assert verdict.mutation_summary is not None
    assert verdict.mutation_summary.survived == 0
    assert verdict.mutation_summary.mutation_score == 1.0
    assert verdict.suspected_bugs == []
    assert report_out.is_file()
    assert "HIGH_DYNAMIC" in report_out.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_e2e_pure_deletion_triggers_deletion_audit_warn_and_routes_tests(
    tmp_path: Path,
) -> None:
    _init_git_repo(tmp_path)
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "__init__.py").write_text("", encoding="utf-8")
    mod = tmp_path / "src" / "guard.py"
    mod.write_text(
        "def allow(x: int) -> bool:\n    if x == -999:\n        return False\n    return x >= 0\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_guard.py").write_text(
        "from src.guard import allow\n\n"
        "def test_allow_normal():\n"
        "    assert allow(1) is True\n"
        "    assert allow(-1) is False\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=tmp_path, check=True, capture_output=True)

    cg = CallGraphEngine()
    cg.build(tmp_path)
    CoverageMapIndex.run_and_build(tmp_path, src_dir="src")

    # Warm IndexStore baseline on clean HEAD
    await PipelineOrchestrator(config=DiffGuardConfig()).run(
        RunConfig(repo_path=tmp_path, base_ref="HEAD", working_tree=True)
    )

    # Pure deletion: remove lines 2-3 (zero added lines), existing test still passes!
    mod.write_text(
        "def allow(x: int) -> bool:\n    return x >= 0\n",
        encoding="utf-8",
    )
    verdict = await PipelineOrchestrator(config=DiffGuardConfig()).run(
        RunConfig(repo_path=tmp_path, base_ref="HEAD", working_tree=True)
    )

    assert verdict.status == GateStatus.WARN
    assert len(verdict.deletion_audit_warnings) == 1
    assert "DeletionAudit" in verdict.deletion_audit_warnings[0]
    assert "src/guard.py" in verdict.deletion_audit_warnings[0]
    assert "tests/test_guard.py::test_allow_normal" in verdict.impact.selected_tests
