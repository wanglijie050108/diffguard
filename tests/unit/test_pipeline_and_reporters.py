"""Unit tests for GateEvaluator, Markdown reporter, lazy CLI, and startup guarantees."""

import os
import re
import subprocess
import sys
import time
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


def test_gate_evaluator_pass_warn_partial_fail() -> None:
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

    # LOW_STATIC_ONLY must NEVER return green PASS
    s_partial, p_reasons = ev.evaluate(
        True, 1.0, 1.0, high_mut, [], recall_confidence="LOW_STATIC_ONLY"
    )
    assert s_partial == GateStatus.PARTIAL
    assert any("LOW_STATIC_ONLY" in r for r in p_reasons)

    # Pure deletion audit downgrades PASS -> WARN
    s_del, d_reasons = ev.evaluate(
        True,
        None,
        None,
        None,
        [],
        deletion_audit_warnings=["DeletionAudit: pure deletion in src/old.py"],
    )
    assert s_del == GateStatus.WARN
    assert any("DeletionAudit" in r for r in d_reasons)

    # Time-budget truncation downgrades PASS -> PARTIAL
    s_trunc, t_reasons = ev.evaluate(True, 1.0, 1.0, high_mut, [], truncated=True)
    assert s_trunc == GateStatus.PARTIAL
    assert any("TIME_BUDGET_TRUNCATED" in r for r in t_reasons)

    # Baseline failure always FAIL even with LOW_STATIC_ONLY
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
        recall_confidence="LOW_STATIC_ONLY",
    )
    assert s3 == GateStatus.FAIL


def test_markdown_report_and_git_apply_patch_exporter(tmp_path: Path) -> None:
    verdict = GateVerdict(
        run_id="run_01",
        status=GateStatus.PARTIAL,
        recall_confidence="LOW_STATIC_ONLY",
        truncated=True,
        deletion_audit_warnings=["DeletionAudit: pure deletion in src/a.py"],
        impact=ImpactResult(
            selected_tests=["tests/test_a.py::test_1"],
            selection_reasons=[],
            total_tests_in_repo=5,
            recall_confidence="LOW_STATIC_ONLY",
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
            truncated=True,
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
    assert "PARTIAL" in md
    assert "LOW_STATIC_ONLY" in md
    assert "DeletionAudit" in md
    assert "Truncated: true" in md
    assert "80.0%" in md
    assert "BoundaryCompareSwap_GtToGtE" in md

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


def test_cli_lazy_import_no_mcp_or_legacy_deps_and_fast_startup() -> None:
    """`import diffguard.cli.main` must NOT import mcp/starlette/openai/docker and be <250ms."""
    code = (
        "import sys, time; "
        "t0 = time.perf_counter(); "
        "import diffguard.cli; import diffguard.cli.main; "
        "elapsed_ms = (time.perf_counter() - t0) * 1000; "
        "forbidden = [m for m in ('mcp', 'starlette', 'openai', 'docker') if m in sys.modules]; "
        "assert not forbidden, f'eagerly imported: {forbidden}'; "
        "print(f'{elapsed_ms:.1f}')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    elapsed_ms = float(proc.stdout.strip())
    import_limit_ms = 350.0 if os.environ.get("CI") else 250.0
    assert elapsed_ms < import_limit_ms, (
        f"CLI import took {elapsed_ms:.1f}ms (>= {import_limit_ms}ms)"
    )

    # Warm one-time lazy `typer.rich_utils` + `rich.*` import under coverage tracing
    # so dispatch latency is independent of pytest-randomly execution order.
    warm = CliRunner().invoke(app, ["--help"])
    assert warm.exit_code == 0

    t0 = time.perf_counter()
    res = CliRunner().invoke(app, ["--help"])
    help_ms = (time.perf_counter() - t0) * 1000
    assert res.exit_code == 0
    assert help_ms < 250.0, f"in-process --help took {help_ms:.1f}ms (>= 250ms)"


def test_cli_help_and_check_init_and_select(tmp_path: Path) -> None:
    runner = CliRunner()
    help_res = runner.invoke(app, ["--help"])
    assert help_res.exit_code == 0
    assert "check" in help_res.stdout
    assert "init" in help_res.stdout
    assert "select" in help_res.stdout
    assert "mcp" in help_res.stdout
    assert "fix" not in help_res.stdout

    check_res = runner.invoke(app, ["check", "--help"], env={"COLUMNS": "140"})
    assert check_res.exit_code == 0
    plain_check_help = re.sub(r"\x1b\[[0-9;]*m", "", check_res.stdout)
    assert "--static-only" in plain_check_help
    assert "--fast" in plain_check_help
    assert "--ci" in plain_check_help
    assert "--policy" in plain_check_help
    assert "--format" in plain_check_help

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

    normal_status, _ = ev.evaluate(True, 0.82, 0.80, mut, [], changed_files=["src/utils.py"])
    assert normal_status == GateStatus.PASS

    crit_warn, warn_reasons = ev.evaluate(
        True, 0.82, 0.80, mut, [], changed_files=["src/pay/checkout.py"]
    )
    assert crit_warn == GateStatus.WARN
    assert any("[critical module: src/pay/checkout.py]" in r for r in warn_reasons)

    crit_fail, fail_reasons = ev.evaluate(
        True, 0.68, 0.80, mut, [], changed_files=["src/auth/token.py"]
    )
    assert crit_fail == GateStatus.FAIL
    assert any("below fail threshold 70.0%" in r for r in fail_reasons)


def test_gate_evaluator_and_markdown_render_branchless_na_and_partial_local_scope() -> None:
    ev = GateEvaluator(DiffGuardConfig())
    high_mut = MutationSummary(
        total_generated=2, killed=2, survived=0, timeout_killed=0, skipped=0, mutation_score=1.0
    )

    status, reasons = ev.evaluate(True, 1.0, None, high_mut, [])
    assert status == GateStatus.PASS
    assert any("inc_branch_cov=N/A" in r for r in reasons)

    partial_status, partial_reasons = ev.evaluate(
        True,
        1.0,
        None,
        high_mut,
        [],
        scope_degradation_reason=(
            "Local on-demand mode skipped full-suite fallback despite: "
            "Critical config or shared fixture modified: tests/conftest.py"
        ),
    )
    assert partial_status == GateStatus.PARTIAL
    assert any("PARTIAL_LOCAL_SCOPE" in r for r in partial_reasons)

    md = render_markdown_report(
        GateVerdict(
            run_id="run_na",
            status=status,
            impact=ImpactResult(
                selected_tests=["tests/test_a.py::test_1"],
                selection_reasons=[],
                total_tests_in_repo=1,
                reduction_ratio=0.0,
            ),
            incremental_line_coverage=1.0,
            incremental_branch_coverage=None,
            mutation_summary=high_mut,
            summary_reasons=reasons,
        )
    )
    assert "| **Incremental Branch Coverage** | `N/A` |" in md
