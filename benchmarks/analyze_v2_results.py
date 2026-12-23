"""Statistical analyzer for DiffGuard v2.0 3-arm equal-budget benchmark runs.

Computes exact two-sided McNemar test using stdlib math.comb, P50/P90 latency,
token/cost deltas, OSS vs Private breakdowns, and k=3 variance metrics.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
from collections import defaultdict
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RUNS_DIR = REPO_ROOT / "benchmarks" / "results" / "v2_runs"
DEFAULT_SUMMARY_JSON = REPO_ROOT / "benchmarks" / "results" / "v2_summary.json"
DEFAULT_RESULTS_CSV = REPO_ROOT / "benchmarks" / "results" / "v2_results.csv"


def exact_mcnemar_test(outcomes_a: list[bool], outcomes_b: list[bool]) -> dict[str, Any]:
    """Compute exact two-sided binomial McNemar test on paired binary outcomes."""
    if len(outcomes_a) != len(outcomes_b):
        raise ValueError(
            f"Paired lists must have identical length ({len(outcomes_a)} != {len(outcomes_b)})"
        )
    n00 = n01 = n10 = n11 = 0
    for a, b in zip(outcomes_a, outcomes_b, strict=True):
        if a and b:
            n11 += 1
        elif a and not b:
            n10 += 1
        elif not a and b:
            n01 += 1
        else:
            n00 += 1

    discordant = n01 + n10
    if discordant == 0:
        p_value = 1.0
        zero_note = "No discordant pairs (n01=n10=0); paired outcomes are identical."
    else:
        k = min(n01, n10)
        tail = sum(math.comb(discordant, i) for i in range(k + 1)) / (2**discordant)
        p_value = min(1.0, 2.0 * tail)
        zero_note = ""

    total = len(outcomes_a)
    rate_a = (sum(1 for x in outcomes_a if x) / total) if total else 0.0
    rate_b = (sum(1 for x in outcomes_b if x) / total) if total else 0.0
    return {
        "n_pairs": total,
        "n00": n00,
        "n01_b_wins": n01,
        "n10_a_wins": n10,
        "n11": n11,
        "discordant": discordant,
        "zero_discordance_note": zero_note,
        "rate_a": rate_a,
        "rate_b": rate_b,
        "rate_diff_b_minus_a": rate_b - rate_a,
        "p_value": p_value,
    }


def percentile(values: list[float], pct: float) -> float:
    """Compute linear-interpolated percentile in [0, 100]."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(ordered[lo])
    frac = pos - lo
    return float(ordered[lo] + frac * (ordered[hi] - ordered[lo]))


def _summarize_arm(records: list[dict[str, Any]]) -> dict[str, Any]:
    if not records:
        return {
            "runs": 0,
            "catch_rate": 0.0,
            "fixed_pass_rate": 0.0,
            "latency_p50_sec": 0.0,
            "latency_p90_sec": 0.0,
            "mean_tokens": 0.0,
            "total_tokens": 0,
            "mean_cost_usd": 0.0,
            "total_cost_usd": 0.0,
        }
    latencies = [float(r.get("wall_elapsed_sec", r.get("elapsed_sec", 0.0))) for r in records]
    tool_times = [float(r.get("tool_elapsed_sec", 0.0)) for r in records]
    llm_times = [float(r.get("llm_elapsed_sec", 0.0)) for r in records]
    turns = [int(r.get("turns_completed", r.get("turns_used", 0))) for r in records]
    prompt_chars = [int(r.get("prompt_chars_total", 0)) for r in records]
    timed_out_count = sum(1 for r in records if r.get("timed_out"))
    truncated_total = sum(int(r.get("truncated_count", 0)) for r in records)
    tokens = [int(r.get("total_tokens", 0)) for r in records]
    costs = [float(r.get("cost_usd", 0.0)) for r in records]
    caught = sum(1 for r in records if r.get("bug_caught"))
    fixed_ok = sum(1 for r in records if r.get("fixed_passed"))
    gt_cats: dict[str, int] = defaultdict(int)
    for r in records:
        cat = str(r.get("gt_failure_category") or "").strip()
        if cat:
            gt_cats[cat] += 1
    n = len(records)
    return {
        "runs": n,
        "caught": caught,
        "catch_rate": caught / n,
        "fixed_passed": fixed_ok,
        "fixed_pass_rate": fixed_ok / n,
        "timed_out_count": timed_out_count,
        "truncated_total": truncated_total,
        "mean_turns_completed": sum(turns) / n,
        "latency_p50_sec": percentile(latencies, 50.0),
        "latency_p90_sec": percentile(latencies, 90.0),
        "mean_wall_elapsed_sec": sum(latencies) / n,
        "mean_tool_elapsed_sec": sum(tool_times) / n,
        "mean_llm_elapsed_sec": sum(llm_times) / n,
        "mean_prompt_chars_total": sum(prompt_chars) / n,
        "mean_tokens": sum(tokens) / n,
        "total_tokens": sum(tokens),
        "mean_cost_usd": sum(costs) / n,
        "total_cost_usd": sum(costs),
        "gt_failure_categories": dict(sorted(gt_cats.items())),
    }


def _variance_stats(records: list[dict[str, Any]]) -> dict[str, Any]:
    by_task_arm: dict[tuple[str, str], list[bool]] = defaultdict(list)
    for r in records:
        by_task_arm[(str(r["task_id"]), str(r["arm"]))].append(bool(r.get("bug_caught")))

    by_arm: dict[str, list[list[bool]]] = defaultdict(list)
    for (_tid, arm), outcomes in by_task_arm.items():
        if len(outcomes) >= 2:
            by_arm[arm].append(outcomes)

    out: dict[str, Any] = {}
    for arm, groups in sorted(by_arm.items()):
        n_tasks = len(groups)
        pass_at_k = sum(1 for g in groups if any(g)) / n_tasks if n_tasks else 0.0
        pass_pow_k = sum(1 for g in groups if all(g)) / n_tasks if n_tasks else 0.0
        consistent = sum(1 for g in groups if len(set(g)) == 1) / n_tasks if n_tasks else 0.0
        out[arm] = {
            "tasks_with_repeats": n_tasks,
            "pass_at_k": pass_at_k,
            "pass_pow_k": pass_pow_k,
            "consistency_rate": consistent,
        }
    return out


def _paired_comparison(
    rep1_by_task: dict[str, dict[str, dict[str, Any]]],
    arm_a: str,
    arm_b: str,
) -> dict[str, Any]:
    shared = sorted(
        tid for tid, arm_map in rep1_by_task.items() if arm_a in arm_map and arm_b in arm_map
    )
    out_a = [bool(rep1_by_task[tid][arm_a].get("bug_caught")) for tid in shared]
    out_b = [bool(rep1_by_task[tid][arm_b].get("bug_caught")) for tid in shared]
    stats = exact_mcnemar_test(out_a, out_b)
    cost_delta = sum(
        float(rep1_by_task[tid][arm_b].get("cost_usd", 0.0))
        - float(rep1_by_task[tid][arm_a].get("cost_usd", 0.0))
        for tid in shared
    )
    lat_delta = (
        sum(
            float(rep1_by_task[tid][arm_b].get("elapsed_sec", 0.0))
            - float(rep1_by_task[tid][arm_a].get("elapsed_sec", 0.0))
            for tid in shared
        )
        / len(shared)
        if shared
        else 0.0
    )
    stats["cost_delta_total_usd"] = cost_delta
    stats["mean_latency_delta_sec"] = lat_delta
    return stats


def aggregate_runs(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate per-run dicts into summary statistics and paired McNemar tests."""
    by_arm: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_kind_arm: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    rep1_by_task: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)

    rep1_by_kind_task: dict[str, dict[str, dict[str, dict[str, Any]]]] = defaultdict(
        lambda: defaultdict(dict)
    )

    for r in runs:
        arm = str(r["arm"])
        kind = str(r.get("kind", "unknown"))
        rep = int(r.get("rep", 1))
        by_arm[arm].append(r)
        by_kind_arm[kind][arm].append(r)
        if rep == 1:
            rep1_by_task[str(r["task_id"])][arm] = r
            rep1_by_kind_task[kind][str(r["task_id"])][arm] = r

    return {
        "total_runs": len(runs),
        "arms": {arm: _summarize_arm(recs) for arm, recs in sorted(by_arm.items())},
        "by_kind": {
            kind: {arm: _summarize_arm(recs) for arm, recs in sorted(arm_map.items())}
            for kind, arm_map in sorted(by_kind_arm.items())
        },
        "mcnemar_rep1": {
            "C_vs_A": _paired_comparison(rep1_by_task, "A", "C"),
            "C_vs_B": _paired_comparison(rep1_by_task, "B", "C"),
            "B_vs_A": _paired_comparison(rep1_by_task, "A", "B"),
        },
        "mcnemar_rep1_by_kind": {
            kind: {
                "C_vs_A": _paired_comparison(tmap, "A", "C"),
                "C_vs_B": _paired_comparison(tmap, "B", "C"),
                "B_vs_A": _paired_comparison(tmap, "A", "B"),
            }
            for kind, tmap in sorted(rep1_by_kind_task.items())
        },
        "variance_k": _variance_stats(runs),
    }


def write_outputs(
    runs: list[dict[str, Any]],
    summary_json: Path,
    results_csv: Path,
) -> dict[str, Any]:
    summary = aggregate_runs(runs)
    summary_json.parent.mkdir(parents=True, exist_ok=True)
    summary_json.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")

    csv_fields = [
        "task_id",
        "kind",
        "repo",
        "arm",
        "rep",
        "dry_run",
        "patch_strategy",
        "arm_prompt_summary",
        "initial_prompt_chars",
        "prompt_chars_total",
        "bug_caught",
        "fixed_passed",
        "buggy_exit_code",
        "fixed_exit_code",
        "gt_failure_category",
        "added_nodeids_count",
        "caught_nodeids_count",
        "turns_used",
        "turns_completed",
        "timed_out",
        "truncated_count",
        "elapsed_sec",
        "wall_elapsed_sec",
        "tool_elapsed_sec",
        "llm_elapsed_sec",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "cost_usd",
        "retried",
        "attempts_count",
        "error",
    ]
    results_csv.parent.mkdir(parents=True, exist_ok=True)
    with results_csv.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=csv_fields, extrasaction="ignore")
        writer.writeheader()
        for r in sorted(
            runs, key=lambda x: (str(x["task_id"]), str(x["arm"]), int(x.get("rep", 1)))
        ):
            writer.writerow(r)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs-dir", type=Path, default=DEFAULT_RUNS_DIR)
    parser.add_argument("--summary-json", type=Path, default=DEFAULT_SUMMARY_JSON)
    parser.add_argument("--results-csv", type=Path, default=DEFAULT_RESULTS_CSV)
    args = parser.parse_args()

    runs: list[dict[str, Any]] = []
    if args.runs_dir.is_dir():
        for fp in sorted(args.runs_dir.glob("*.json")):
            runs.append(json.loads(fp.read_text(encoding="utf-8")))

    summary = write_outputs(runs, args.summary_json, args.results_csv)
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
