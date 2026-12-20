"""Benchmark & ablation study harness for DiffGuard.

Supports two reproducible modes:
1. `--mode rts`: Evaluates Full pytest vs Static-only RTS vs Hybrid RTS and Diff-level
   AST mutation across real historical commits of a cloned repository (no LLM key needed).
2. `--mode ablation`: Evaluates G0 (Bare LLM) vs G1 (AST Context + Self-Healing) vs
   G2 (Full System + Mutation Reinforcement + Flaky Guard) by reverting PR test changes
   in an isolated git worktree (requires `DIFFGUARD_LLM_API_KEY`).
"""

import argparse
import asyncio
import json
import math
import shutil
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from diffguard.agent.llm_client import OpenAILLMClient, extract_json_object
from diffguard.agent.prompts import SYSTEM_PROMPT_TEST_GEN, GeneratedTestPayload

from diffguard.config import DiffGuardConfig
from diffguard.diff_engine.git_parser import parse_diff_text, run_git_diff
from diffguard.diff_engine.symbol_locator import enrich_file_diffs
from diffguard.impact.call_graph import CallGraphEngine
from diffguard.impact.coverage_map import CoverageMapIndex
from diffguard.impact.selector import ImpactSelector
from diffguard.models.diff import ChangeType
from diffguard.models.pipeline import RunConfig
from diffguard.mutation.generator import MutantGenerator
from diffguard.mutation.runner import MutantRunner
from diffguard.pipeline.orchestrator import PipelineOrchestrator
from diffguard.sandbox.coverage_parser import compute_incremental_coverage
from diffguard.sandbox.runner import LocalSandboxRunner


@dataclass
class RTSBenchmarkRecord:
    """Single-commit real RTS + Diff-level AST mutation benchmark metrics."""

    commit: str
    subject: str
    changed_src_files: list[str]
    total_tests: int
    static_only_selected: int
    static_only_reduction_ratio: float
    hybrid_selected: int
    hybrid_reduction_ratio: float
    fallback_full_run: bool
    fallback_reason: str | None
    full_suite_duration_ms: int
    hybrid_rts_duration_ms: int
    rts_passed: bool
    mutants_generated: int
    mutants_killed: int
    mutants_survived: int
    mutants_timeout: int
    mutants_skipped: int
    mutation_score: float
    mutation_duration_ms: int
    sample_survived: list[str] = field(default_factory=list)


@dataclass
class AblationMetrics:
    """Single strategy run metrics for G0 / G1 / G2 comparison."""

    group: str
    repo_name: str
    base_ref: str
    head_ref: str
    gate_status: str
    executable_passed: bool
    rts_selected: int
    rts_total: int
    rts_reduction_ratio: float
    incremental_line_coverage: float
    incremental_branch_coverage: float
    mutation_score: float
    flaky_rejected_count: int
    suspected_bugs_count: int
    total_tokens: int
    total_cost_usd: float
    duration_ms: int
    subject: str = ""
    ai_tests_accepted: int = 0
    notes: str = ""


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


def discover_candidate_commits(
    repo_path: Path,
    src_dir: str,
    limit: int = 8,
    require_test_changes: bool = False,
) -> list[tuple[str, str]]:
    """Find non-merge commits touching Python files under `src_dir`."""
    raw = _git(
        repo_path,
        "log",
        "--no-merges",
        "-n",
        "150",
        "--pretty=format:%H%x09%s",
        "--",
        src_dir,
    )
    candidates: list[tuple[str, str]] = []
    for line in raw.splitlines():
        if "\t" not in line:
            continue
        sha, subject = line.split("\t", 1)
        # Ensure parent commit exists (for shallow clones)
        parent_check = subprocess.run(
            ["git", "rev-parse", "--verify", f"{sha}~1"],
            cwd=repo_path,
            capture_output=True,
            text=True,
        )
        if parent_check.returncode != 0:
            continue

        diff_files = _git(repo_path, "diff", "--name-only", f"{sha}~1..{sha}").splitlines()
        py_src = [f for f in diff_files if f.startswith(src_dir) and f.endswith(".py")]
        py_tests = [f for f in diff_files if f.startswith("tests/") and f.endswith(".py")]
        if not py_src:
            continue
        if require_test_changes and not py_tests:
            continue
        candidates.append((sha, subject))
        if len(candidates) >= limit:
            break
    return candidates


def _p90(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(0.9 * len(ordered)) - 1))
    return ordered[idx]


def run_rts_benchmark_for_commit(
    repo_path: Path,
    commit: str,
    subject: str,
    src_dir: str,
    max_mutants_per_commit: int = 25,
) -> RTSBenchmarkRecord:
    """Benchmark Full vs Static-only vs Hybrid RTS + Diff Mutation in an isolated worktree."""
    worktree_parent = Path(tempfile.mkdtemp(prefix="diffguard_wt_"))
    wt_dir = worktree_parent / "wt"

    try:
        _git(repo_path, "worktree", "add", "--detach", str(wt_dir), f"{commit}~1")

        # 1. Build baseline static call graph + dynamic coverage map at commit~1
        cg = CallGraphEngine()
        cg.build(wt_dir)
        cov_idx = CoverageMapIndex.run_and_build(wt_dir, src_dir=src_dir)

        # 2. Advance worktree to target commit (simulate PR checkout)
        _git(wt_dir, "checkout", "--detach", commit)

        diff_text = run_git_diff(wt_dir, base=f"{commit}~1", head=commit)
        file_diffs = enrich_file_diffs(wt_dir, parse_diff_text(diff_text))
        changed_src_files = [
            fd.file_path
            for fd in file_diffs
            if not fd.is_test_file and fd.file_path.endswith(".py")
        ]

        # Rebuild static call graph incrementally on updated files
        cg.build(wt_dir)

        # Static-only selection for comparison
        static_only_selector = ImpactSelector(call_graph=cg, coverage_index=None)
        seed_nodes = [
            f"{fd.file_path}::{sym.symbol_name}"
            for fd in file_diffs
            if not fd.is_test_file
            for sym in fd.changed_symbols
        ]
        static_hits = cg.reverse_bfs(seed_nodes, max_depth=4)
        total_tests = (
            len(cov_idx.all_tests)
            if cov_idx.all_tests
            else len(static_only_selector._gather_all_tests())
        )
        static_count = len(static_hits)
        static_red = max(0.0, min(1.0, 1.0 - (static_count / total_tests))) if total_tests else 0.0

        # Hybrid RTS selection
        hybrid_selector = ImpactSelector(call_graph=cg, coverage_index=cov_idx)
        impact = hybrid_selector.select(wt_dir, file_diffs, head_ref=commit)

        cfg = DiffGuardConfig(
            sandbox_mode="local",
            src_dir=src_dir,
            mutation_workers=4,
            mutation_include_v15=False,
        )
        with LocalSandboxRunner(wt_dir, cfg) as sandbox:
            # Time full test suite
            full_out = sandbox.run_pytest(tests=None)
            full_ms = full_out.result.duration_ms

            # Time hybrid RTS subset
            if impact.fallback_full_run:
                rts_ms = full_ms
                rts_passed = full_out.result.exit_code == 0
            elif impact.selected_tests:
                rts_out = sandbox.run_pytest(tests=impact.selected_tests)
                rts_ms = rts_out.result.duration_ms
                rts_passed = rts_out.result.exit_code == 0
            else:
                rts_ms = 0
                rts_passed = True

            # Run Diff-level AST Mutation on PR changed lines (capped for bounded runtime)
            mut_t0 = time.perf_counter()
            generator = MutantGenerator(include_v15=False)
            mutants, skipped_eq = generator.generate_for_diffs(wt_dir, file_diffs)
            mutants = mutants[:max_mutants_per_commit]

            runner = MutantRunner(cfg)
            mut_targets = (
                impact.selected_tests
                if (impact.selected_tests and not impact.fallback_full_run)
                else None
            )
            mut_summary = runner.run(
                mutants=mutants,
                sandbox=sandbox,
                selected_tests=mut_targets,
                skipped_equivalent_count=skipped_eq,
            )
            mut_ms = int((time.perf_counter() - mut_t0) * 1000)

        sample_survived = [
            f"{m.file_path}:{m.line_no} [{m.operator_name}] "
            f"`{m.original_code}` -> `{m.mutated_code}`"
            for m in mut_summary.survived_mutants[:3]
        ]

        return RTSBenchmarkRecord(
            commit=commit[:8],
            subject=subject[:72],
            changed_src_files=changed_src_files,
            total_tests=impact.total_tests_in_repo,
            static_only_selected=static_count,
            static_only_reduction_ratio=round(static_red, 4),
            hybrid_selected=len(impact.selected_tests),
            hybrid_reduction_ratio=impact.reduction_ratio,
            fallback_full_run=impact.fallback_full_run,
            fallback_reason=impact.fallback_reason,
            full_suite_duration_ms=full_ms,
            hybrid_rts_duration_ms=rts_ms,
            rts_passed=rts_passed,
            mutants_generated=mut_summary.total_generated,
            mutants_killed=mut_summary.killed,
            mutants_survived=mut_summary.survived,
            mutants_timeout=mut_summary.timeout_killed,
            mutants_skipped=mut_summary.skipped,
            mutation_score=mut_summary.mutation_score
            if mut_summary.mutation_score is not None
            else 0.0,
            mutation_duration_ms=mut_ms,
            sample_survived=sample_survived,
        )
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(wt_dir)],
            cwd=repo_path,
            capture_output=True,
        )
        subprocess.run(["git", "worktree", "prune"], cwd=repo_path, capture_output=True)
        shutil.rmtree(worktree_parent, ignore_errors=True)


async def _run_g0_bare_llm(
    wt_dir: Path,
    base_ref: str,
    head_ref: str,
    src_dir: str,
    cfg: DiffGuardConfig,
    baseline_targets: list[str] | None = None,
    fallback_full_run: bool = True,
    max_mutants: int = 12,
    subject: str = "",
) -> AblationMetrics:
    """G0 Baseline: raw modified file source -> single LLM call, no AST slicing/repair/mutation."""
    t0 = time.perf_counter()
    diff_text = run_git_diff(wt_dir, base=base_ref, head=head_ref)
    file_diffs = enrich_file_diffs(wt_dir, parse_diff_text(diff_text))
    target_diffs = [
        fd
        for fd in file_diffs
        if not fd.is_test_file
        and fd.change_type != ChangeType.DELETED
        and fd.file_path.endswith(".py")
    ]
    llm = OpenAILLMClient(config=cfg)
    generated_tests: dict[str, str] = {}
    tokens = 0
    cost = 0.0
    notes_parts: list[str] = []

    for fd in target_diffs[:2]:
        src_file = wt_dir / fd.file_path
        if not src_file.is_file():
            continue
        raw_src = src_file.read_text(encoding="utf-8", errors="replace")[:12000]
        file_diff_excerpt = diff_text[:6000]
        prompt = (
            f"Write pytest unit tests targeting the PR changes in `{fd.file_path}`.\n"
            'Return JSON: {"test_code": "...", "explanation": "..."}.\n\n'
            f"### Unified Git Diff\n```diff\n{file_diff_excerpt}\n```\n\n"
            f"### File Excerpt (`{fd.file_path}`)\n```python\n{raw_src}\n```"
        )
        try:
            resp = await llm.complete_json(SYSTEM_PROMPT_TEST_GEN, prompt, cfg.tier1_model)
            tokens += resp.prompt_tokens + resp.completion_tokens
            cost += resp.estimated_cost_usd
            payload = GeneratedTestPayload.model_validate_json(extract_json_object(resp.content))
            generated_tests[f"tests/test_g0_{Path(fd.file_path).stem}.py"] = payload.test_code
        except Exception as exc:
            notes_parts.append(f"gen_err({fd.file_path}): {str(exc)[:100]}")

    executable_passed = False
    inc_line = 0.0
    inc_branch = 0.0
    mut_score = 1.0

    with LocalSandboxRunner(wt_dir, cfg) as sandbox:
        if generated_tests:
            gen_out = sandbox.run_pytest(
                tests=list(generated_tests.keys()),
                extra_files=generated_tests,
                collect_coverage=False,
            )
            executable_passed = gen_out.result.exit_code == 0 and not gen_out.result.timed_out
            if not executable_passed:
                err_msg = (
                    gen_out.raw_failures[0].get("message", "")
                    if gen_out.raw_failures
                    else f"exit={gen_out.result.exit_code}"
                )
                notes_parts.append(f"pytest_fail: {err_msg[:120]}")

        extra_for_eval = generated_tests if executable_passed else None
        cov_targets: list[str] | None
        if baseline_targets is None and fallback_full_run:
            cov_targets = None
        else:
            cov_targets = list(baseline_targets or []) + (
                list(generated_tests.keys()) if executable_passed else []
            )

        if cov_targets is None or cov_targets:
            cov_out = sandbox.run_pytest(
                tests=cov_targets,
                extra_files=extra_for_eval,
                collect_coverage=True,
                cov_target=src_dir,
            )
            if cov_out.coverage_data_path:
                inc = compute_incremental_coverage(cov_out.coverage_data_path, wt_dir, file_diffs)
                inc_line = inc.line_coverage if inc.line_coverage is not None else 0.0
                inc_branch = inc.branch_coverage if inc.branch_coverage is not None else 0.0

        gen = MutantGenerator(include_v15=False)
        mutants, skipped = gen.generate_for_diffs(wt_dir, file_diffs)
        mutants = mutants[:max_mutants]
        if mutants:
            summary = MutantRunner(cfg).run(
                mutants,
                sandbox,
                selected_tests=baseline_targets,
                extra_test_files=extra_for_eval,
                skipped_equivalent_count=skipped,
            )
            if summary.mutation_score is not None:
                mut_score = summary.mutation_score

    return AblationMetrics(
        group="G0",
        repo_name=wt_dir.name,
        base_ref=f"{head_ref[:8]}~1",
        head_ref=head_ref[:8],
        gate_status="PASS" if executable_passed else "FAIL",
        executable_passed=executable_passed,
        rts_selected=0,
        rts_total=0,
        rts_reduction_ratio=0.0,
        incremental_line_coverage=inc_line,
        incremental_branch_coverage=inc_branch,
        mutation_score=mut_score,
        flaky_rejected_count=0,
        suspected_bugs_count=0,
        total_tokens=tokens,
        total_cost_usd=round(cost, 6),
        duration_ms=int((time.perf_counter() - t0) * 1000),
        subject=subject[:72],
        ai_tests_accepted=len(generated_tests) if executable_passed else 0,
        notes=" | ".join(notes_parts),
    )


async def run_ablation_for_commit(
    repo_path: Path,
    commit: str,
    src_dir: str,
    budget_usd: float,
    max_mutants: int = 12,
    subject: str = "",
    groups: tuple[str, ...] = ("G0", "G1", "G2"),
) -> list[AblationMetrics]:
    """Run G0 vs G1 vs G2 on one historical commit with its PR test changes reverted."""
    worktree_parent = Path(tempfile.mkdtemp(prefix="diffguard_ablate_"))
    wt_dir = worktree_parent / "wt"

    try:
        _git(repo_path, "worktree", "add", "--detach", str(wt_dir), f"{commit}~1")
        cg = CallGraphEngine()
        cg.build(wt_dir)
        cov_idx = CoverageMapIndex.run_and_build(wt_dir, src_dir=src_dir)

        # Checkout target commit, then revert ONLY `tests/` files to commit~1
        _git(wt_dir, "checkout", "--detach", commit)
        changed_tests = _git(wt_dir, "diff", "--name-only", f"{commit}~1..{commit}", "--", "tests")
        for tf in changed_tests.splitlines():
            tf = tf.strip()
            if not tf:
                continue
            exists_in_base = (
                subprocess.run(
                    ["git", "cat-file", "-e", f"{commit}~1:{tf}"],
                    cwd=wt_dir,
                    capture_output=True,
                ).returncode
                == 0
            )
            if exists_in_base:
                _git(wt_dir, "checkout", f"{commit}~1", "--", tf)
            else:
                target = wt_dir / tf
                if target.exists():
                    target.unlink()

        diff_text = run_git_diff(wt_dir, base=f"{commit}~1", head=commit)
        file_diffs = enrich_file_diffs(wt_dir, parse_diff_text(diff_text))
        cg.build(wt_dir)
        impact = ImpactSelector(call_graph=cg, coverage_index=cov_idx).select(
            wt_dir, file_diffs, head_ref=commit
        )
        baseline_targets = (
            impact.selected_tests
            if (impact.selected_tests and not impact.fallback_full_run)
            else None
        )

        base_cfg = DiffGuardConfig(
            sandbox_mode="local",
            src_dir=src_dir,
            max_cost_usd_per_pr=budget_usd,
            mutation_include_v15=False,
            enable_prompt_cache=False,
            max_mutants_per_run=max_mutants,
        )

        # Skip breaking commits where reverted commit~1 tests already fail on commit
        if impact.fallback_full_run or impact.selected_tests:
            with LocalSandboxRunner(wt_dir, base_cfg) as pre_sandbox:
                pre_out = pre_sandbox.run_pytest(tests=baseline_targets)
                if pre_out.result.exit_code != 0 and pre_out.result.exit_code != 5:
                    print(
                        f"   [SKIP] {commit[:8]}: reverted baseline fails "
                        f"(exit={pre_out.result.exit_code}); skipping breaking change.",
                        flush=True,
                    )
                    return []

        results: list[AblationMetrics] = []
        if "G0" in groups:
            g0 = await _run_g0_bare_llm(
                wt_dir,
                f"{commit}~1",
                commit,
                src_dir,
                base_cfg,
                baseline_targets=baseline_targets,
                fallback_full_run=impact.fallback_full_run,
                max_mutants=max_mutants,
                subject=subject,
            )
            print(
                f"   G0: pass={g0.executable_passed}, line_cov={g0.incremental_line_coverage:.1%}, "
                f"mut={g0.mutation_score:.1%}, tok={g0.total_tokens}, "
                f"${g0.total_cost_usd:.4f}, {g0.duration_ms}ms",
                flush=True,
            )
            results.append(g0)

        for group, mut_rounds, flaky_rounds in (("G1", 0, 1), ("G2", 2, 3)):
            if group not in groups:
                continue
            t0 = time.perf_counter()
            cfg = base_cfg.model_copy(
                update={
                    "max_repair_rounds": 3,
                    "max_mutation_rounds": mut_rounds,
                    "flaky_rounds": flaky_rounds,
                }
            )
            verdict = await PipelineOrchestrator(config=cfg).run(
                RunConfig(
                    repo_path=wt_dir,
                    base_ref=f"{commit}~1",
                    head_ref=commit,
                    budget_usd=budget_usd,
                )
            )
            mut_score = (
                verdict.mutation_summary.mutation_score
                if (
                    verdict.mutation_summary is not None
                    and verdict.mutation_summary.mutation_score is not None
                )
                else 1.0
            )
            accepted_cnt = max(
                0,
                sum(1 for t in verdict.traces if t.state == "ACCEPTED")
                - verdict.flaky_rejected_count,
            )
            trace_note = " -> ".join(t.state for t in verdict.traces)
            if verdict.suspected_bugs:
                trace_note = (
                    f"{trace_note} | oracle_locks={len(verdict.suspected_bugs)}"
                    if trace_note
                    else f"oracle_locks={len(verdict.suspected_bugs)}"
                )

            metric = AblationMetrics(
                group=group,
                repo_name=repo_path.name,
                base_ref=f"{commit[:8]}~1",
                head_ref=commit[:8],
                gate_status=verdict.status.value,
                executable_passed=verdict.status.value != "FAIL",
                rts_selected=len(verdict.impact.selected_tests),
                rts_total=verdict.impact.total_tests_in_repo,
                rts_reduction_ratio=verdict.impact.reduction_ratio,
                incremental_line_coverage=(
                    verdict.incremental_line_coverage
                    if verdict.incremental_line_coverage is not None
                    else 0.0
                ),
                incremental_branch_coverage=(
                    verdict.incremental_branch_coverage
                    if verdict.incremental_branch_coverage is not None
                    else 0.0
                ),
                mutation_score=mut_score,
                flaky_rejected_count=verdict.flaky_rejected_count,
                suspected_bugs_count=len(verdict.suspected_bugs),
                total_tokens=verdict.total_tokens,
                total_cost_usd=verdict.total_cost_usd,
                duration_ms=int((time.perf_counter() - t0) * 1000),
                subject=subject[:72],
                ai_tests_accepted=accepted_cnt,
                notes=trace_note,
            )
            results.append(metric)
            print(
                f"   {group}: gate={metric.gate_status}, pass={metric.executable_passed}, "
                f"line_cov={metric.incremental_line_coverage:.1%}, "
                f"mut={metric.mutation_score:.1%}, tok={metric.total_tokens}, "
                f"${metric.total_cost_usd:.4f}, {metric.duration_ms}ms",
                flush=True,
            )
        return results
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(wt_dir)],
            cwd=repo_path,
            capture_output=True,
        )
        subprocess.run(["git", "worktree", "prune"], cwd=repo_path, capture_output=True)
        shutil.rmtree(worktree_parent, ignore_errors=True)


def summarize_ablation(records: list[AblationMetrics]) -> dict[str, dict[str, Any]]:
    """Aggregate Mean and P90 metrics per experimental group (G0 / G1 / G2)."""
    summary: dict[str, dict[str, Any]] = {}
    for group in ("G0", "G1", "G2"):
        items = [r for r in records if r.group == group]
        if not items:
            continue
        n = len(items)
        summary[group] = {
            "samples": n,
            "executable_pass_rate": round(sum(1 for x in items if x.executable_passed) / n, 4),
            "mean_inc_line_cov": round(sum(x.incremental_line_coverage for x in items) / n, 4),
            "p90_inc_line_cov": round(_p90([x.incremental_line_coverage for x in items]), 4),
            "mean_mutation_score": round(sum(x.mutation_score for x in items) / n, 4),
            "p90_mutation_score": round(_p90([x.mutation_score for x in items]), 4),
            "mean_tokens": round(sum(x.total_tokens for x in items) / n, 1),
            "mean_cost_usd": round(sum(x.total_cost_usd for x in items) / n, 4),
            "mean_duration_ms": round(sum(x.duration_ms for x in items) / n, 1),
        }
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="DiffGuard Real-Repo Benchmark & Ablation Runner")
    parser.add_argument("--repo", type=Path, required=True, help="Local cloned target repo path")
    parser.add_argument("--src-dir", type=str, default="src", help="Source directory path")
    parser.add_argument(
        "--mode",
        choices=["rts", "ablation"],
        default="rts",
        help="rts: Full vs Static vs Hybrid RTS + Mutation (no LLM); ablation: G0 vs G1 vs G2",
    )
    parser.add_argument("--limit", type=int, default=8, help="Number of historical commits to test")
    parser.add_argument(
        "--max-mutants",
        type=int,
        default=15,
        help="Cap mutants evaluated per commit in RTS benchmark mode",
    )
    parser.add_argument("--budget-usd", type=float, default=0.50, help="Budget per PR in USD")
    parser.add_argument(
        "--commits",
        type=str,
        default="",
        help="Optional comma-separated commit SHAs/prefixes to evaluate explicitly",
    )
    parser.add_argument(
        "--groups",
        type=str,
        default="G0,G1,G2",
        help="Comma-separated ablation groups to run (subset of G0,G1,G2)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("benchmarks/results/benchmark_output.json"),
        help="Output JSON path",
    )
    args = parser.parse_args()
    resolved_repo = args.repo.resolve()

    if args.mode == "rts":
        commits = discover_candidate_commits(
            resolved_repo, src_dir=args.src_dir, limit=args.limit, require_test_changes=False
        )
        rts_records: list[dict[str, Any]] = []
        for idx, (sha, subj) in enumerate(commits, start=1):
            print(f"[{idx}/{len(commits)}] Benchmarking {sha[:8]}: {subj}", flush=True)
            rec = run_rts_benchmark_for_commit(
                resolved_repo,
                sha,
                subj,
                src_dir=args.src_dir,
                max_mutants_per_commit=args.max_mutants,
            )
            rts_records.append(asdict(rec))
            print(
                f"   RTS: {rec.hybrid_selected}/{rec.total_tests} "
                f"(reduction={rec.hybrid_reduction_ratio:.1%}, fallback={rec.fallback_full_run}, "
                f"passed={rec.rts_passed}, full={rec.full_suite_duration_ms}ms vs "
                f"rts={rec.hybrid_rts_duration_ms}ms) | "
                f"Mutants: {rec.mutants_killed}/{rec.mutants_generated} killed "
                f"(survived={rec.mutants_survived}, score={rec.mutation_score:.1%})",
                flush=True,
            )

        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps({"records": rts_records}, indent=2), encoding="utf-8")
        print(f"Saved RTS benchmark results to {args.output}")
        return

    # Mode: ablation (requires LLM API key)
    cfg = DiffGuardConfig()
    if not cfg.llm_api_key:
        raise SystemExit(
            "DIFFGUARD_LLM_API_KEY is required for --mode ablation. "
            "Configure .env first or run --mode rts."
        )

    selected_groups = tuple(g.strip().upper() for g in args.groups.split(",") if g.strip())
    if args.commits.strip():
        commits = []
        for token in args.commits.split(","):
            tok = token.strip()
            if not tok:
                continue
            full_sha = _git(resolved_repo, "rev-parse", tok).strip()
            subj = _git(resolved_repo, "log", "-1", "--format=%s", full_sha).strip()
            commits.append((full_sha, subj))
        target_limit = len(commits)
    else:
        pool_limit = max(args.limit * 4, 40)
        commits = discover_candidate_commits(
            resolved_repo, src_dir=args.src_dir, limit=pool_limit, require_test_changes=True
        )
        target_limit = args.limit

    def _save_checkpoint(rows: list[AblationMetrics]) -> None:
        summary = summarize_ablation(rows)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(
                {"summary": summary, "records": [asdict(r) for r in rows]},
                indent=2,
            ),
            encoding="utf-8",
        )

    async def _run_ablation() -> list[AblationMetrics]:
        all_rows: list[AblationMetrics] = []
        completed_commits = 0
        for idx, (sha, subj) in enumerate(commits, start=1):
            if completed_commits >= target_limit:
                break
            print(
                f"[{completed_commits + 1}/{target_limit} | cand {idx}/{len(commits)}] "
                f"Ablating {sha[:8]}: {subj}",
                flush=True,
            )
            rows = await run_ablation_for_commit(
                resolved_repo,
                sha,
                src_dir=args.src_dir,
                budget_usd=args.budget_usd,
                max_mutants=args.max_mutants,
                subject=subj,
                groups=selected_groups,
            )
            if not rows:
                continue
            all_rows.extend(rows)
            completed_commits += 1
            _save_checkpoint(all_rows)
        return all_rows

    ablation_rows = asyncio.run(_run_ablation())
    _save_checkpoint(ablation_rows)
    print(f"Saved G0/G1/G2 ablation results to {args.output}")


if __name__ == "__main__":
    main()
