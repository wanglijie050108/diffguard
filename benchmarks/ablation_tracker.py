"""Repeatable longitudinal ablation & efficiency tracker for DiffGuard.

Evaluates 4 deterministic arms on isolated `git worktree` checkouts (0 LLM tokens):
- A0 (`a0_full_pytest_ms`): Full repository pytest suite (`tests=None`).
- A1 (`a1_copy_no_route_ms`): Hybrid RTS + stratified AST mutants via workspace copies
  (`force_copy=True`), without per-line routing or 0ms NO_COVERAGE shortcut.
- A2 (`a2_zerocopy_no_route_ms`): Hybrid RTS + same mutants via zero-copy `sitecustomize`
  bytecode hook, without per-line routing or 0ms shortcut (isolates zero-copy speedup).
- A3 (`a3_full_diffguard_ms`): Full DiffGuard V3.1 (zero-copy + `--cov-context=test`
  per-line routing + 0ms NO_COVERAGE shortcut).

Every run appends JSONL records to `benchmarks/results/ablation_history.jsonl` and
regenerates `benchmarks/results/ablation_summary.md` with cumulative statistics across
all historical runs so efficiency and blind-spot trends can be tracked over time.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from diffguard.config import DiffGuardConfig
from diffguard.diff_engine.git_parser import parse_diff_text, run_git_diff
from diffguard.diff_engine.symbol_locator import enrich_file_diffs
from diffguard.impact.call_graph import CallGraphEngine
from diffguard.impact.coverage_map import CoverageMapIndex
from diffguard.impact.selector import ImpactSelector
from diffguard.mutation.generator import MutantGenerator, select_stratified_mutants
from diffguard.mutation.runner import MutantRunner
from diffguard.sandbox.coverage_parser import compute_incremental_coverage
from diffguard.sandbox.runner import BaseSandboxRunner, LocalSandboxRunner, SandboxExecutionOutput
from diffguard.utils import detect_repo_src_dir, resolve_target_python


@dataclass
class AblationRunRecord:
    """One commit-level deterministic ablation & efficiency measurement."""

    run_id: str
    timestamp_utc: str
    tag: str
    notes: str
    repo_name: str
    commit_sha: str
    commit_short: str
    commit_subject: str
    src_dir: str
    changed_py_files: list[str]
    total_tests: int
    rts_selected_tests: int
    rts_reduction_ratio: float
    fallback_full_run: bool
    a0_full_pytest_ms: int
    rts_only_ms: int
    rts_speedup_vs_full: float
    mutants_evaluated: int
    a1_copy_no_route_ms: int
    a2_zerocopy_no_route_ms: int
    a3_full_diffguard_ms: int
    speedup_zerocopy_vs_copy: float
    speedup_routing_vs_zerocopy: float
    speedup_end_to_end_mut: float
    time_saved_rts_ms: int
    time_saved_mutation_ms: int
    killed: int
    timeout_killed: int
    survived: int
    no_coverage: int
    skipped: int
    mutation_score: float | None
    covered_mutation_score: float | None
    incremental_line_coverage: float | None
    incremental_branch_coverage: float | None
    hook_fallback_count: int = 0
    tags: list[str] = field(default_factory=list)


class _ForcedCopySandboxProxy(BaseSandboxRunner):
    """Test-harness proxy forcing `LocalSandboxRunner(..., force_copy=True)` for Arm A1."""

    is_local: bool = True

    def __init__(self, inner: LocalSandboxRunner) -> None:
        self._inner = inner

    def start(self) -> None:
        self._inner.start()

    def stop(self) -> None:
        self._inner.stop()

    def run_pytest(
        self,
        tests: list[str] | None = None,
        extra_files: dict[str, str] | None = None,
        file_overrides: dict[str, str] | None = None,
        collect_coverage: bool = False,
        cov_target: str = "src",
        fail_fast: bool = False,
        extra_pytest_args: list[str] | None = None,
        timeout_sec: int | None = None,
    ) -> SandboxExecutionOutput:
        return self._inner.run_pytest(
            tests=tests,
            extra_files=extra_files,
            file_overrides=file_overrides,
            collect_coverage=collect_coverage,
            cov_target=cov_target,
            fail_fast=fail_fast,
            extra_pytest_args=extra_pytest_args,
            timeout_sec=timeout_sec,
            force_copy=True,
        )


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def discover_src_commits(repo_path: Path, src_dir: str, limit: int = 3) -> list[tuple[str, str]]:
    """Find recent non-merge commits touching Python source files under `src_dir`."""
    raw = _git(
        repo_path,
        "log",
        "--no-merges",
        "-n",
        "100",
        "--pretty=format:%H%x09%s",
        "--",
        src_dir,
    )
    found: list[tuple[str, str]] = []
    for line in raw.splitlines():
        if "\t" not in line:
            continue
        sha, subj = line.split("\t", 1)
        parent = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{sha}~1"],
            cwd=repo_path,
            capture_output=True,
        )
        if parent.returncode != 0:
            continue
        diff_files = _git(repo_path, "diff", "--name-only", f"{sha}~1..{sha}").splitlines()
        py_src = [
            f
            for f in diff_files
            if f.endswith(".py")
            and (src_dir in (".", "") or f.startswith(src_dir.rstrip("/") + "/"))
            and "/tests/" not in f
            and not f.startswith("tests/")
        ]
        if not py_src:
            continue
        found.append((sha, subj))
        if len(found) >= max(1, limit):
            break
    return found


def run_ablation_arms_for_commit(
    repo_path: Path,
    commit: str,
    *,
    src_dir: str = "",
    max_mutants: int = 10,
    workers: int = 2,
    tag: str = "default",
    notes: str = "",
) -> AblationRunRecord:
    """Execute A0/A1/A2/A3 on an isolated detached worktree for `commit`."""
    resolved_repo = repo_path.resolve()
    eff_src = src_dir.strip() or detect_repo_src_dir(resolved_repo)
    target_py = resolve_target_python(resolved_repo, require_coverage=True)
    full_sha = _git(resolved_repo, "rev-parse", commit).strip()
    subject = _git(resolved_repo, "log", "-1", "--format=%s", full_sha).strip()

    wt_parent = Path(tempfile.mkdtemp(prefix="diffguard_ablation_wt_"))
    wt_dir = wt_parent / "wt"

    try:
        _git(resolved_repo, "worktree", "add", "--detach", str(wt_dir), f"{full_sha}~1")

        cg = CallGraphEngine()
        cg.build(wt_dir)
        cov_idx = CoverageMapIndex.run_and_build(wt_dir, src_dir=eff_src, python_exe=target_py)

        _git(wt_dir, "checkout", "--detach", full_sha)
        diff_text = run_git_diff(wt_dir, base=f"{full_sha}~1", head=full_sha)
        file_diffs = enrich_file_diffs(wt_dir, parse_diff_text(diff_text))
        changed_py_files = sorted(
            {
                fd.file_path
                for fd in file_diffs
                if not fd.is_test_file and fd.file_path.endswith(".py")
            }
        )

        cg.build(wt_dir)
        selector = ImpactSelector(call_graph=cg, coverage_index=cov_idx)
        impact = selector.select(wt_dir, file_diffs, head_ref=full_sha)

        cfg = DiffGuardConfig(
            sandbox_mode="local",
            src_dir=eff_src,
            target_python=target_py,
            mutation_workers=max(1, workers),
            max_mutants_per_run=max(0, max_mutants),
        )

        # A0 + RTS baseline timing + baseline incremental coverage context
        with LocalSandboxRunner(wt_dir, cfg) as base_sb:
            t0 = time.perf_counter()
            full_out = base_sb.run_pytest(tests=None, collect_coverage=False)
            a0_ms = max(full_out.result.duration_ms, int((time.perf_counter() - t0) * 1000))

            baseline_targets = (
                impact.selected_tests
                if (impact.selected_tests and not impact.fallback_full_run)
                else None
            )
            t_rts = time.perf_counter()
            rts_cov_out = base_sb.run_pytest(
                tests=baseline_targets,
                collect_coverage=True,
                cov_target=eff_src,
            )
            rts_ms = (
                max(rts_cov_out.result.duration_ms, int((time.perf_counter() - t_rts) * 1000))
                if (baseline_targets or impact.fallback_full_run)
                else 0
            )
            if rts_cov_out.coverage_data_path is not None:
                inc_cov = compute_incremental_coverage(
                    rts_cov_out.coverage_data_path, wt_dir, file_diffs
                )
            else:
                inc_cov = compute_incremental_coverage(
                    wt_dir / "__missing__.cov", wt_dir, file_diffs
                )

        generator = MutantGenerator(include_v15=True)
        all_mutants, skipped_eq = generator.generate_for_diffs(wt_dir, file_diffs)
        mutants = select_stratified_mutants(all_mutants, max_mutants)
        total_candidates = len(all_mutants)
        sampled = len(mutants) < total_candidates

        mutant_runner = MutantRunner(cfg)
        mut_targets = (
            impact.selected_tests
            if (impact.selected_tests and not impact.fallback_full_run)
            else None
        )

        # Arm A1: Workspace copy (`force_copy=True`), NO per-line routing, NO 0ms shortcut
        t_a1 = time.perf_counter()
        if mutants:
            sb_a1 = LocalSandboxRunner(wt_dir, cfg)
            with sb_a1:
                mutant_runner.run(
                    mutants=mutants,
                    sandbox=_ForcedCopySandboxProxy(sb_a1),
                    selected_tests=mut_targets,
                    skipped_equivalent_count=skipped_eq,
                    total_candidates=total_candidates,
                    sampled=sampled,
                    allow_line_routing=False,
                    allow_uncovered_shortcut=False,
                )
        a1_ms = int((time.perf_counter() - t_a1) * 1000)

        # Arm A2: Zero-copy hook, NO per-line routing, NO 0ms shortcut
        t_a2 = time.perf_counter()
        if mutants:
            sb_a2 = LocalSandboxRunner(wt_dir, cfg)
            with sb_a2:
                mutant_runner.run(
                    mutants=mutants,
                    sandbox=sb_a2,
                    selected_tests=mut_targets,
                    skipped_equivalent_count=skipped_eq,
                    total_candidates=total_candidates,
                    sampled=sampled,
                    allow_line_routing=False,
                    allow_uncovered_shortcut=False,
                )
        a2_ms = int((time.perf_counter() - t_a2) * 1000)

        # Arm A3: Full DiffGuard (Zero-copy + Per-line routing + 0ms NO_COVERAGE shortcut)
        t_a3 = time.perf_counter()
        if mutants:
            sb_a3 = LocalSandboxRunner(wt_dir, cfg)
            with sb_a3:
                summary_a3 = mutant_runner.run(
                    mutants=mutants,
                    sandbox=sb_a3,
                    selected_tests=mut_targets,
                    skipped_equivalent_count=skipped_eq,
                    total_candidates=total_candidates,
                    sampled=sampled,
                    uncovered_lines_by_file=inc_cov.uncovered_lines_by_file,
                    line_to_tests_by_file=inc_cov.line_to_tests_by_file,
                    allow_line_routing=True,
                    allow_uncovered_shortcut=True,
                )
                hook_fallbacks = max(sb_a3.hook_fallback_count, summary_a3.hook_fallback_count)
        else:
            summary_a3 = mutant_runner.run(mutants=[], sandbox=LocalSandboxRunner(wt_dir, cfg))
            hook_fallbacks = 0
        a3_ms = int((time.perf_counter() - t_a3) * 1000)

        return AblationRunRecord(
            run_id=uuid.uuid4().hex[:12],
            timestamp_utc=datetime.now(UTC).isoformat(timespec="seconds"),
            tag=tag,
            notes=notes,
            repo_name=resolved_repo.name,
            commit_sha=full_sha,
            commit_short=full_sha[:8],
            commit_subject=subject[:72],
            src_dir=eff_src,
            changed_py_files=changed_py_files,
            total_tests=impact.total_tests_in_repo,
            rts_selected_tests=len(impact.selected_tests),
            rts_reduction_ratio=impact.reduction_ratio,
            fallback_full_run=impact.fallback_full_run,
            a0_full_pytest_ms=a0_ms,
            rts_only_ms=rts_ms,
            rts_speedup_vs_full=round(a0_ms / max(1, rts_ms), 2),
            mutants_evaluated=summary_a3.total_generated,
            a1_copy_no_route_ms=a1_ms,
            a2_zerocopy_no_route_ms=a2_ms,
            a3_full_diffguard_ms=a3_ms,
            speedup_zerocopy_vs_copy=round(a1_ms / max(1, a2_ms), 2) if mutants else 1.0,
            speedup_routing_vs_zerocopy=round(a2_ms / max(1, a3_ms), 2) if mutants else 1.0,
            speedup_end_to_end_mut=round(a1_ms / max(1, a3_ms), 2) if mutants else 1.0,
            time_saved_rts_ms=a0_ms - rts_ms,
            time_saved_mutation_ms=a1_ms - a3_ms,
            killed=summary_a3.killed,
            timeout_killed=summary_a3.timeout_killed,
            survived=summary_a3.survived,
            no_coverage=summary_a3.no_coverage,
            skipped=summary_a3.skipped,
            mutation_score=summary_a3.mutation_score,
            covered_mutation_score=summary_a3.covered_mutation_score,
            incremental_line_coverage=inc_cov.line_coverage,
            incremental_branch_coverage=inc_cov.branch_coverage,
            hook_fallback_count=hook_fallbacks,
            tags=[tag] if tag else [],
        )
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(wt_dir)],
            cwd=resolved_repo,
            capture_output=True,
        )
        subprocess.run(["git", "worktree", "prune"], cwd=resolved_repo, capture_output=True)
        shutil.rmtree(wt_parent, ignore_errors=True)


def _mean(vals: list[float]) -> float:
    return (sum(vals) / len(vals)) if vals else 0.0


def _median(vals: list[float]) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    mid = len(s) // 2
    if len(s) % 2 == 1:
        return s[mid]
    return (s[mid - 1] + s[mid]) / 2.0


def _p90(vals: list[float]) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, math.ceil(0.9 * len(s)) - 1))
    return s[idx]


def load_ablation_history(history_path: Path) -> list[AblationRunRecord]:
    """Load all persisted ablation run records from JSONL."""
    if not history_path.is_file():
        return []
    records: list[AblationRunRecord] = []
    for raw_line in history_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        data: dict[str, Any] = json.loads(line)
        records.append(AblationRunRecord(**data))
    return records


def append_ablation_record(history_path: Path, record: AblationRunRecord) -> None:
    """Append a single run record atomically to the longitudinal JSONL history."""
    history_path.parent.mkdir(parents=True, exist_ok=True)
    with history_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(asdict(record), ensure_ascii=False) + "\n")


def compute_cumulative_stats(records: list[AblationRunRecord]) -> dict[str, Any]:
    """Compute cumulative speedup, reduction, time saved, and quality stats across all runs."""
    if not records:
        return {"total_runs": 0}

    rts_reductions = [r.rts_reduction_ratio for r in records]
    rts_speedups = [r.rts_speedup_vs_full for r in records if r.rts_only_ms > 0]
    mut_records = [r for r in records if r.mutants_evaluated > 0]

    zc_speedups = [r.speedup_zerocopy_vs_copy for r in mut_records]
    route_speedups = [r.speedup_routing_vs_zerocopy for r in mut_records]
    e2e_mut_speedups = [r.speedup_end_to_end_mut for r in mut_records]

    mut_scores = [r.mutation_score for r in mut_records if r.mutation_score is not None]
    cov_mut_scores = [
        r.covered_mutation_score for r in mut_records if r.covered_mutation_score is not None
    ]
    line_covs = [
        r.incremental_line_coverage for r in records if r.incremental_line_coverage is not None
    ]

    total_rts_saved_s = sum(r.time_saved_rts_ms for r in records) / 1000.0
    total_mut_saved_s = sum(r.time_saved_mutation_ms for r in records) / 1000.0
    total_blind_spots = sum(r.survived + r.no_coverage for r in records)

    total_a0_ms = sum(r.a0_full_pytest_ms for r in records if r.rts_only_ms > 0)
    total_rts_ms = sum(r.rts_only_ms for r in records if r.rts_only_ms > 0)
    total_a1_ms = sum(r.a1_copy_no_route_ms for r in mut_records)
    total_a2_ms = sum(r.a2_zerocopy_no_route_ms for r in mut_records)
    total_a3_ms = sum(r.a3_full_diffguard_ms for r in mut_records)

    return {
        "total_runs": len(records),
        "unique_repos": sorted({r.repo_name for r in records}),
        "unique_commits": len({(r.repo_name, r.commit_sha) for r in records}),
        "rts_reduction_mean": round(_mean(rts_reductions), 4),
        "rts_reduction_median": round(_median(rts_reductions), 4),
        "rts_reduction_p90": round(_p90(rts_reductions), 4),
        "rts_speedup_weighted": round(total_a0_ms / total_rts_ms, 2) if total_rts_ms > 0 else 0.0,
        "rts_speedup_mean": round(_mean(rts_speedups), 2),
        "rts_speedup_median": round(_median(rts_speedups), 2),
        "zerocopy_speedup_weighted": round(total_a1_ms / total_a2_ms, 2)
        if total_a2_ms > 0
        else 0.0,
        "zerocopy_speedup_mean": round(_mean(zc_speedups), 2),
        "routing_speedup_weighted": round(total_a2_ms / total_a3_ms, 2) if total_a3_ms > 0 else 0.0,
        "routing_speedup_mean": round(_mean(route_speedups), 2),
        "e2e_mutation_speedup_weighted": round(total_a1_ms / total_a3_ms, 2)
        if total_a3_ms > 0
        else 0.0,
        "e2e_mutation_speedup_mean": round(_mean(e2e_mut_speedups), 2),
        "e2e_mutation_speedup_median": round(_median(e2e_mut_speedups), 2),
        "total_rts_time_saved_sec": round(total_rts_saved_s, 2),
        "total_mutation_time_saved_sec": round(total_mut_saved_s, 2),
        "total_combined_time_saved_sec": round(total_rts_saved_s + total_mut_saved_s, 2),
        "mean_incremental_line_coverage": round(_mean(line_covs), 4) if line_covs else None,
        "mean_mutation_score": round(_mean(mut_scores), 4) if mut_scores else None,
        "mean_covered_mutation_score": (
            round(_mean(cov_mut_scores), 4) if cov_mut_scores else None
        ),
        "total_blind_spots_detected": total_blind_spots,
        "total_survived": sum(r.survived for r in records),
        "total_no_coverage": sum(r.no_coverage for r in records),
        "total_hook_fallbacks": sum(r.hook_fallback_count for r in records),
    }


def render_ablation_summary_markdown(records: list[AblationRunRecord]) -> str:
    """Render cumulative longitudinal statistics + chronological history table."""
    stats = compute_cumulative_stats(records)
    if not records:
        return "# DiffGuard Longitudinal Ablation Summary\n\n_No runs recorded yet._\n"

    def _pct(v: float | None) -> str:
        return f"{v:.1%}" if v is not None else "N/A"

    lines = [
        "# DiffGuard Longitudinal Ablation & Efficiency Report",
        "",
        f"- **Total Recorded Runs**: `{stats['total_runs']}` "
        f"({stats['unique_commits']} unique commits across {', '.join(stats['unique_repos'])})",
        f"- **Cumulative Time Saved (RTS)**: `{stats['total_rts_time_saved_sec']:.2f}s`",
        f"- **Cumulative Time Saved (Mutation)**: `{stats['total_mutation_time_saved_sec']:.2f}s`",
        f"- **Total Combined Time Saved**: `{stats['total_combined_time_saved_sec']:.2f}s`",
        f"- **Total Blind Spots Surfaced**: `{stats['total_blind_spots_detected']}` "
        f"(Survived: `{stats['total_survived']}`, No-Coverage: `{stats['total_no_coverage']}`)",
        f"- **Total Hook Fallbacks Triggered**: `{stats['total_hook_fallbacks']}`",
        "",
        "## Cumulative Ablation Gains",
        "",
        "| Metric | Weighted Total | Mean | Median / P90 |",
        "| :--- | ---: | ---: | ---: |",
        (
            f"| **RTS Test Reduction** | - | {_pct(stats['rts_reduction_mean'])} | "
            f"{_pct(stats['rts_reduction_median'])} / {_pct(stats['rts_reduction_p90'])} |"
        ),
        (
            f"| **RTS Speedup (`A0 / RTS`)** | **{stats['rts_speedup_weighted']:.2f}x** | "
            f"{stats['rts_speedup_mean']:.2f}x | {stats['rts_speedup_median']:.2f}x |"
        ),
        (
            f"| **Zero-Copy Speedup (`A1 / A2`)** | "
            f"**{stats['zerocopy_speedup_weighted']:.2f}x** | "
            f"{stats['zerocopy_speedup_mean']:.2f}x | - |"
        ),
        (
            f"| **Line Routing + 0ms Skip (`A2 / A3`)** | "
            f"**{stats['routing_speedup_weighted']:.2f}x** | "
            f"{stats['routing_speedup_mean']:.2f}x | - |"
        ),
        (
            f"| **End-to-End Mutation Speedup (`A1 / A3`)** | "
            f"**{stats['e2e_mutation_speedup_weighted']:.2f}x** | "
            f"{stats['e2e_mutation_speedup_mean']:.2f}x | "
            f"{stats['e2e_mutation_speedup_median']:.2f}x |"
        ),
        (
            f"| **Incremental Line Coverage** | - | "
            f"{_pct(stats['mean_incremental_line_coverage'])} | - |"
        ),
        f"| **Mutation Score (All)** | - | {_pct(stats['mean_mutation_score'])} | - |",
        (
            f"| **Mutation Score (Covered-Only)** | - | "
            f"{_pct(stats['mean_covered_mutation_score'])} | - |"
        ),
        "",
        "## Chronological Run Log",
        "",
        "| Timestamp (UTC) | Tag | Repo@Commit | RTS (Sel/Tot) | A0 Full | RTS | "
        "A1 Copy | A2 ZeroCopy | A3 Full | Mut Speedup | Blind Spots |",
        "| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for r in records:
        blind = r.survived + r.no_coverage
        lines.append(
            f"| {r.timestamp_utc} | `{r.tag}` | `{r.repo_name}@{r.commit_short}` | "
            f"{r.rts_selected_tests}/{r.total_tests} "
            f"({r.rts_reduction_ratio:.1%}) | "
            f"{r.a0_full_pytest_ms}ms | {r.rts_only_ms}ms | "
            f"{r.a1_copy_no_route_ms}ms | {r.a2_zerocopy_no_route_ms}ms | "
            f"{r.a3_full_diffguard_ms}ms | **{r.speedup_end_to_end_mut:.2f}x** | "
            f"{blind} ({r.survived}S/{r.no_coverage}NC) |"
        )
    lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Repeatable DiffGuard 4-Arm Ablation & Efficiency Tracker"
    )
    parser.add_argument("--repo", type=Path, default=None, help="Target cloned Git repository")
    parser.add_argument("--src-dir", type=str, default="", help="Source dir (auto if empty)")
    parser.add_argument("--commits", type=str, default="", help="Comma-separated commits to run")
    parser.add_argument("--limit", type=int, default=2, help="Auto-discover N commits if empty")
    parser.add_argument("--max-mutants", type=int, default=10, help="Stratified mutant cap")
    parser.add_argument("--workers", type=int, default=2, help="Sandbox worker concurrency")
    parser.add_argument("--tag", type=str, default="manual", help="Experiment tag label")
    parser.add_argument("--notes", type=str, default="", help="Optional run note")
    parser.add_argument(
        "--history",
        type=Path,
        default=Path("benchmarks/results/ablation_history.jsonl"),
        help="Append-only JSONL history path",
    )
    parser.add_argument(
        "--summary",
        type=Path,
        default=Path("benchmarks/results/ablation_summary.md"),
        help="Cumulative Markdown summary output path",
    )
    parser.add_argument(
        "--summarize-only",
        action="store_true",
        help="Only regenerate summary Markdown from existing history JSONL",
    )
    args = parser.parse_args()

    if not args.summarize_only:
        if args.repo is None:
            raise SystemExit("--repo is required unless --summarize-only is set")
        resolved = args.repo.resolve()
        eff_src = args.src_dir.strip() or detect_repo_src_dir(resolved)
        if args.commits.strip():
            commit_list = [c.strip() for c in args.commits.split(",") if c.strip()]
        else:
            commit_list = [
                sha for sha, _ in discover_src_commits(resolved, eff_src, limit=args.limit)
            ]
        for idx, sha in enumerate(commit_list, start=1):
            print(
                f"[{idx}/{len(commit_list)}] Running 4-arm ablation on {resolved.name}@{sha[:8]}",
                flush=True,
            )
            rec = run_ablation_arms_for_commit(
                resolved,
                sha,
                src_dir=eff_src,
                max_mutants=args.max_mutants,
                workers=args.workers,
                tag=args.tag,
                notes=args.notes,
            )
            append_ablation_record(args.history, rec)
            print(
                f"   RTS={rec.rts_selected_tests}/{rec.total_tests} ({rec.rts_only_ms}ms vs "
                f"A0={rec.a0_full_pytest_ms}ms, {rec.rts_speedup_vs_full:.2f}x) | "
                f"Mut A1={rec.a1_copy_no_route_ms}ms -> A2={rec.a2_zerocopy_no_route_ms}ms -> "
                f"A3={rec.a3_full_diffguard_ms}ms ({rec.speedup_end_to_end_mut:.2f}x)",
                flush=True,
            )

    all_records = load_ablation_history(args.history)
    md = render_ablation_summary_markdown(all_records)
    args.summary.parent.mkdir(parents=True, exist_ok=True)
    args.summary.write_text(md, encoding="utf-8")
    print(f"Updated cumulative summary ({len(all_records)} runs): {args.summary}")


if __name__ == "__main__":
    main()
