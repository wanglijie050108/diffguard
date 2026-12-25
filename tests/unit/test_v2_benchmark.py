"""Unit tests for DiffGuard benchmark analyzer, private modules layout, and tasks manifest."""

from __future__ import annotations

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
    write_outputs,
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


def test_aggregate_runs_compatible_with_turn_logs(tmp_path: Path) -> None:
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
