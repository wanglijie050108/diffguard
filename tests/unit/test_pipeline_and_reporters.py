"""Unit tests for GateEvaluator, Markdown reporter, git patch exporter, and CLI."""

import subprocess
from pathlib import Path

from typer.testing import CliRunner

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
)
from diffguard.pipeline import GateEvaluator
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


def test_cli_help_and_serve_and_select(tmp_path: Path) -> None:
    runner = CliRunner()
    help_res = runner.invoke(app, ["--help"])
    assert help_res.exit_code == 0
    assert "index" in help_res.stdout
    assert "select" in help_res.stdout
    assert "run" in help_res.stdout

    serve_res = runner.invoke(app, ["serve"])
    assert serve_res.exit_code == 0
    assert "V2.0" in serve_res.stdout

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
