"""Unit tests for DiffGuard v2.0 benchmark analyzer, private modules, and dry-run harness."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.analyze_v2_results import (  # noqa: E402
    aggregate_runs,
    exact_mcnemar_test,
    percentile,
)
from benchmarks.run_v2_benchmark import (  # noqa: E402
    _build_arm_b_cov_cmd,
    _build_schedule,
    _run_single,
)


def test_exact_mcnemar_all_agree() -> None:
    res = exact_mcnemar_test([True, False, True], [True, False, True])
    assert res["discordant"] == 0
    assert res["p_value"] == 1.0
    assert res["n11"] == 2
    assert res["n00"] == 1


def test_exact_mcnemar_symmetric_tie() -> None:
    res = exact_mcnemar_test([True, False, True, False], [False, True, False, True])
    assert res["n01_b_wins"] == 2
    assert res["n10_a_wins"] == 2
    assert res["p_value"] == 1.0


def test_exact_mcnemar_directional_dominance() -> None:
    # 6 discordant pairs, all won by B: exact two-sided p = 2 * (1 / 2^6) = 2 / 64 = 0.03125
    res = exact_mcnemar_test([False] * 6 + [True] * 2, [True] * 8)
    assert res["n01_b_wins"] == 6
    assert res["n10_a_wins"] == 0
    assert res["p_value"] == pytest.approx(0.03125, abs=1e-9)
    assert res["rate_diff_b_minus_a"] == pytest.approx(0.75, abs=1e-9)


def test_exact_mcnemar_length_mismatch() -> None:
    with pytest.raises(ValueError, match="identical length"):
        exact_mcnemar_test([True], [True, False])


def test_percentile_linear_interpolation() -> None:
    assert percentile([], 50.0) == 0.0
    assert percentile([42.0], 90.0) == 42.0
    assert percentile([10.0, 20.0, 30.0, 40.0], 50.0) == pytest.approx(25.0)
    assert percentile([10.0, 20.0, 30.0, 40.0], 90.0) == pytest.approx(37.0)


def test_build_schedule_114_counts() -> None:
    tasks = [{"task_id": f"t{i}", "variance_sample": i < 6} for i in range(26)]
    schedule = _build_schedule(tasks, ["A", "B", "C"], dry_run=False)
    assert len(schedule) == 114
    dry_schedule = _build_schedule(tasks, ["A", "B", "C"], dry_run=True)
    assert len(dry_schedule) == 78


def test_aggregate_runs_and_variance() -> None:
    runs = [
        {
            "task_id": "t1",
            "kind": "private",
            "arm": "A",
            "rep": 1,
            "bug_caught": False,
            "fixed_passed": True,
            "elapsed_sec": 1.0,
            "total_tokens": 100,
            "cost_usd": 0.01,
        },
        {
            "task_id": "t1",
            "kind": "private",
            "arm": "C",
            "rep": 1,
            "bug_caught": True,
            "fixed_passed": True,
            "elapsed_sec": 2.0,
            "total_tokens": 120,
            "cost_usd": 0.02,
        },
        {
            "task_id": "t1",
            "kind": "private",
            "arm": "C",
            "rep": 2,
            "bug_caught": True,
            "fixed_passed": True,
            "elapsed_sec": 2.5,
            "total_tokens": 130,
            "cost_usd": 0.02,
        },
    ]
    summary = aggregate_runs(runs)
    assert summary["total_runs"] == 3
    assert summary["mcnemar_rep1"]["C_vs_A"]["n01_b_wins"] == 1
    assert summary["variance_k"]["C"]["consistency_rate"] == 1.0
    assert summary["variance_k"]["C"]["pass_pow_k"] == 1.0


def test_private_modules_layout_complete() -> None:
    base = REPO_ROOT / "benchmarks" / "private_modules"
    mods = sorted(p for p in base.iterdir() if p.is_dir())
    assert len(mods) == 6
    for mod in mods:
        for rel in (
            "src/app_base.py",
            "src/app.py",
            "src/app_buggy.py",
            "tests/test_app.py",
            "tests/test_ground_truth.py",
        ):
            assert (mod / rel).is_file(), f"Missing {mod.name}/{rel}"


def test_dry_run_harness_arms_abc_private(tmp_path: Path) -> None:
    task = {
        "task_id": "priv_01_tiered_billing",
        "kind": "private",
        "repo": "private",
        "src_dir": "src",
        "package_name": "src",
        "module_dir": "benchmarks/private_modules/priv_01_tiered_billing",
        "target_test_files": ["tests/test_app.py"],
        "ground_truth_test_files": ["tests/test_ground_truth.py"],
        "changed_src_files": ["src/app.py"],
        "pytest_extra_args": [],
        "variance_sample": True,
    }
    budget = {"spent_usd": 0.0}
    for arm in ("A", "B", "C"):
        rec = asyncio.run(
            _run_single(
                task,
                arm,
                1,
                dry_run=True,
                model="dry-run",
                base_url="",
                api_key="",
                temperature=0.0,
                max_turns=3,
                timeout_sec=120,
                tmp_root=tmp_path,
                budget_state=budget,
                max_budget_usd=10.0,
                http_client=None,
            )
        )
        assert rec["error"] == "", f"Arm {arm} error: {rec['error']}"
        assert rec["fixed_passed"] is True
        assert rec["bug_caught"] is False  # baseline test_app.py does not catch threshold bug
        assert rec["buggy_exit_code"] == 0
        assert rec["diagnostics_preview"]
        assert isinstance(rec["turn_logs"], list) and len(rec["turn_logs"]) == 1
        tlog = rec["turn_logs"][0]
        for key in (
            "turn",
            "pytest_rc",
            "rolled_back",
            "rollback_reason_preview",
            "tool_elapsed_sec",
            "cov_context_used",
            "cached_killed_total",
            "exemplars_chars",
            "deleted_logic_alerts_count",
        ):
            assert key in tlog
        if arm == "B":
            assert "DIFF_COVERAGE_GAPS" in rec["diagnostics_preview"]
        if arm == "C":
            assert "DIFFGUARD_MUTATION_HINTS" in rec["diagnostics_preview"]
            assert "KILL_HINT:" in rec["diagnostics_preview"]
            assert "DIFFGUARD_STATUS: None" not in rec["diagnostics_preview"]
            assert "TARGET_TEST_FILES: {}" not in rec["diagnostics_preview"]


def test_build_arm_b_cov_cmd_includes_fail_under_zero(tmp_path: Path) -> None:
    task = {
        "src_dir": "src/pkg",
        "pytest_extra_args": ["-W", "ignore"],
        "target_test_files": ["tests/test_sample.py"],
    }
    cmd = _build_arm_b_cov_cmd(task, tmp_path / "tmp", tmp_path / "cov.json")
    assert "--cov=src/pkg" in cmd
    assert "--cov-branch" in cmd
    assert "--cov-fail-under=0" in cmd
    assert "tests/test_sample.py" in cmd


def test_aggregate_runs_compatible_with_turn_logs(tmp_path: Path) -> None:
    from benchmarks.analyze_v2_results import write_outputs

    runs = [
        {
            "task_id": "t1",
            "kind": "oss",
            "repo": "r",
            "arm": "B",
            "rep": 1,
            "bug_caught": True,
            "fixed_passed": True,
            "elapsed_sec": 2.0,
            "total_tokens": 200,
            "cost_usd": 0.01,
            "turn_logs": [{"turn": 1, "pytest_rc": 0, "rolled_back": False}],
        }
    ]
    summary = write_outputs(runs, tmp_path / "summary.json", tmp_path / "results.csv")
    assert summary["total_runs"] == 1
    assert (tmp_path / "results.csv").is_file()


def test_tasks_manifest_loads_if_present() -> None:
    manifest_path = REPO_ROOT / "benchmarks" / "v2_tasks.json"
    if not manifest_path.is_file():
        pytest.skip("v2_tasks.json not generated yet")
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert data["private_count"] == 6
    assert data["total_count"] == data["oss_count"] + 6
