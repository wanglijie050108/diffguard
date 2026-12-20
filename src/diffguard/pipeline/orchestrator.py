"""End-to-end deterministic DiffGuard verification pipeline orchestrator."""

import hashlib
import logging
import subprocess
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from uuid import uuid4

from diffguard.config import DiffGuardConfig
from diffguard.diff_engine.context import DiffContext
from diffguard.impact.call_graph import CallGraphEngine
from diffguard.impact.coverage_map import CoverageMapIndex
from diffguard.impact.index_store import IndexStore, file_sha256, is_working_tree_clean
from diffguard.impact.selector import ImpactSelector
from diffguard.models.diff import ChangeType
from diffguard.models.execution import FailureCategory, FailureDiagnosis
from diffguard.models.graph import ImpactResult, SelectionReason
from diffguard.models.mutation import MutationSummary
from diffguard.models.pipeline import GateVerdict, RunConfig
from diffguard.mutation.generator import MutantGenerator, select_stratified_mutants
from diffguard.mutation.runner import MutantRunner
from diffguard.pipeline.gate import GateEvaluator
from diffguard.reporters.markdown import render_markdown_report
from diffguard.sandbox.coverage_parser import (
    IncrementalCoverageResult,
    compute_incremental_coverage,
)
from diffguard.sandbox.runner import create_sandbox_runner
from diffguard.utils import normalize_repo_path

logger = logging.getLogger(__name__)


def _is_runnable_test_file(rel_path: str) -> bool:
    """Return True iff `rel_path` is a runnable pytest module (`test_*.py` / `*_test.py`)."""
    name = Path(normalize_repo_path(rel_path)).name
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _compute_source_diff_hash(repo_path: Path, ctx: DiffContext) -> str:
    """Compute a content hash covering HEAD SHA and non-test diff files for CallGraph reuse."""
    head_sha = ""
    if (repo_path / ".git").exists():
        proc = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", "HEAD"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode == 0:
            head_sha = proc.stdout.strip()

    digest = hashlib.sha256()
    digest.update(head_sha.encode("utf-8"))
    digest.update(b"\x00")
    for fd in sorted(ctx.file_diffs, key=lambda d: d.file_path):
        if fd.is_test_file:
            continue
        if fd.change_type == ChangeType.DELETED:
            file_hash = "DELETED"
        else:
            info = file_sha256(repo_path / fd.file_path)
            file_hash = info[0] if info is not None else "MISSING"
        entry = f"{fd.file_path}\x1f{fd.change_type.value}\x1f{file_hash}\x00"
        digest.update(entry.encode("utf-8"))
    return digest.hexdigest()


def _select_on_demand_targets(
    repo_path: Path,
    ctx: DiffContext,
    call_graph: CallGraphEngine,
    index_store: IndexStore,
    base_lookup_ref: str,
    max_bfs_depth: int,
    stale_test_files: list[str],
    max_callgraph_tests: int = 25,
) -> tuple[list[str], list[SelectionReason], bool]:
    """Select local test targets without full-repo fallback.

    Returns `(targets, reasons, has_cached_source_cov)`.
    """
    reasons_by_target: dict[str, SelectionReason] = {}

    def _add(target: str, source: str, matched_symbol: str, hop: int) -> None:
        reasons_by_target.setdefault(
            target,
            SelectionReason(
                test_node_id=target,
                source=source,
                matched_symbol=matched_symbol,
                hop_distance=hop,
            ),
        )

    # Check exact H_curr source coverage in IndexStore for Turn 2+ fast path.
    source_py_diffs = [
        fd
        for fd in ctx.file_diffs
        if not fd.is_test_file
        and fd.change_type != ChangeType.DELETED
        and fd.file_path.endswith(".py")
    ]
    diffs_with_added = [fd for fd in source_py_diffs if fd.added_lines]
    has_cached_source_cov = bool(diffs_with_added)
    for fd in diffs_with_added:
        info = file_sha256(repo_path / fd.file_path)
        if info is None or not index_store._query_blob_coverage(
            normalize_repo_path(fd.file_path), info[0]
        ):
            has_cached_source_cov = False
            break

    # Priority 1: Runnable changed test files existing on disk.
    runnable_changed_tests = sorted(
        {
            norm
            for tf in ctx.changed_test_files
            if _is_runnable_test_file(norm := normalize_repo_path(tf))
            and (repo_path / norm).is_file()
        }
    )
    if runnable_changed_tests:
        stale_runnable = sorted(
            {
                norm
                for tf in stale_test_files
                if _is_runnable_test_file(norm := normalize_repo_path(tf))
                and (repo_path / norm).is_file()
            }
        )
        if has_cached_source_cov and stale_runnable:
            fast_targets = stale_runnable
            src_label = "on_demand_changed_test"
        else:
            fast_targets = runnable_changed_tests
            src_label = "on_demand_changed_test" if has_cached_source_cov else "direct_test_diff"
        for tf in fast_targets:
            _add(tf, src_label, tf, 0)
        return fast_targets, [reasons_by_target[t] for t in fast_targets], has_cached_source_cov

    # Priority 2: IndexStore cached covering tests.
    cached_hits: list[tuple[str, str]] = []
    seen_cached: set[str] = set()
    for fd in source_py_diffs:
        cov_map = index_store.lookup_file_coverage(fd, base_ref=base_lookup_ref)
        if not cov_map:
            continue
        target_lines = sorted(set(fd.added_lines) | set(fd.base_lookup_lines))
        for ln in target_lines:
            for tid in cov_map.get(ln, ()):
                t_file = normalize_repo_path(tid.split("::", 1)[0])
                if (
                    tid not in seen_cached
                    and _is_runnable_test_file(t_file)
                    and (repo_path / t_file).is_file()
                ):
                    seen_cached.add(tid)
                    cached_hits.append((tid, fd.file_path))
                    if len(cached_hits) >= max_callgraph_tests:
                        break
            if len(cached_hits) >= max_callgraph_tests:
                break
        if len(cached_hits) >= max_callgraph_tests:
            break
    for tid, matched_fp in cached_hits:
        _add(tid, "index_store_coverage", matched_fp, 0)

    # Priority 3: Filename convention `test_<stem>.py` / `<stem>_test.py`.
    all_static_tests = call_graph.get_all_test_node_ids()
    all_static_files = sorted(
        {
            norm
            for tid in all_static_tests
            if _is_runnable_test_file(norm := normalize_repo_path(tid.split("::", 1)[0]))
            and (repo_path / norm).is_file()
        }
    )
    for fd in source_py_diffs:
        stem = Path(fd.file_path).stem
        if not stem or stem == "__init__":
            continue
        matching_names = {f"test_{stem}.py", f"{stem}_test.py"}
        for tf in all_static_files:
            if Path(tf).name in matching_names:
                _add(tf, "filename_convention", fd.file_path, 1)

    # Priority 4: Bounded CallGraph reverse BFS (hop <= 2 first; hop >= 3 only if nothing else).
    seed_nodes = [
        f"{fd.file_path}::{sym.symbol_name}" for fd in source_py_diffs for sym in fd.changed_symbols
    ]
    if seed_nodes:
        bfs_hits = call_graph.reverse_bfs(seed_nodes, max_depth=max_bfs_depth)
        ranked_hits = sorted(
            (
                (hops, tid, matched_sym)
                for tid, (matched_sym, hops) in bfs_hits.items()
                if _is_runnable_test_file(normalize_repo_path(tid.split("::", 1)[0]))
                and (repo_path / normalize_repo_path(tid.split("::", 1)[0])).is_file()
            ),
            key=lambda item: (item[0], item[1]),
        )
        near_hits = [item for item in ranked_hits if item[0] <= 2]
        added_cg = 0
        for hops, tid, matched_sym in near_hits:
            t_file = normalize_repo_path(tid.split("::", 1)[0])
            if t_file in reasons_by_target:
                continue
            _add(tid, "static_call_graph", matched_sym, hops)
            added_cg += 1
            if added_cg >= max_callgraph_tests:
                break

        if not reasons_by_target:
            far_hits = [item for item in ranked_hits if item[0] >= 3]
            for hops, tid, matched_sym in far_hits[:max_callgraph_tests]:
                _add(tid, "static_call_graph", matched_sym, hops)

    targets = sorted(reasons_by_target.keys())
    return targets, [reasons_by_target[t] for t in targets], has_cached_source_cov


class PipelineOrchestrator:
    """确定性验证流水线总控：DiffContext -> SQLite CallGraph/IndexStore -> RTS -> 变异裁决。"""

    def __init__(self, config: DiffGuardConfig | None = None) -> None:
        self.config = config or DiffGuardConfig()

    async def run(
        self,
        run_config: RunConfig,
        *,
        diff_context: DiffContext | None = None,
        progress_callback: Callable[[int, int, str], Awaitable[None]] | None = None,
    ) -> GateVerdict:
        repo_path = run_config.repo_path.resolve()
        run_id = uuid4().hex[:12]

        # 1. Unified DiffContext (single source of truth for Git diff, -M renames, and src_dir)
        ctx = diff_context or DiffContext.build(
            repo_path,
            base_ref=run_config.base_ref,
            head_ref=run_config.head_ref,
            working_tree=run_config.working_tree,
            staged=run_config.staged,
            configured_src_dir=self.config.src_dir,
            critical_file_globs=self.config.critical_file_globs,
        )
        effective_config = self.config.model_copy(update={"src_dir": ctx.src_dir})
        file_diffs = ctx.file_diffs
        changed_source_files = ctx.changed_source_files
        changed_test_files = ctx.changed_test_files
        untracked_non_py_files = ctx.untracked_non_py_files

        # 2. SQLite CallGraph + Content-Addressed IndexStore + Hybrid RTS
        source_diff_hash = _compute_source_diff_hash(repo_path, ctx)
        call_graph = CallGraphEngine.load_or_build(repo_path, source_diff_hash=source_diff_hash)

        index_store = IndexStore(repo_path)
        clean_tree = not ctx.working_tree and not ctx.staged and is_working_tree_clean(repo_path)
        stale_test_files = index_store.detect_changed_test_files(changed_test_files)

        cov_cache = CoverageMapIndex.default_cache_path(repo_path)
        coverage_index = CoverageMapIndex.load(cov_cache) if cov_cache.is_file() else None

        selector = ImpactSelector(
            call_graph=call_graph,
            coverage_index=coverage_index,
            max_bfs_depth=effective_config.max_bfs_depth,
            max_index_commit_lag=effective_config.max_index_commit_lag,
        )
        impact = selector.select(
            repo_path,
            file_diffs,
            head_ref=ctx.head_ref,
            working_tree=ctx.working_tree,
            staged=ctx.staged,
            allow_static_cold_start=run_config.static_only,
        )

        # 2.2 Pure DeletionAudit ref calculation
        base_lookup_ref = (
            "HEAD"
            if (ctx.working_tree or ctx.staged) and ctx.base_ref in ("", "HEAD~1")
            else (ctx.base_ref or "HEAD")
        )

        # 2.1 On-Demand local coverage (MCP default): never silently fall back to full repo.
        has_source_py_changes = any(
            not fd.is_test_file
            and fd.change_type != ChangeType.DELETED
            and fd.file_path.endswith(".py")
            for fd in file_diffs
        )
        if run_config.on_demand_coverage and (impact.fallback_full_run or coverage_index is None):
            od_targets, od_reasons, _ = _select_on_demand_targets(
                repo_path=repo_path,
                ctx=ctx,
                call_graph=call_graph,
                index_store=index_store,
                base_lookup_ref=base_lookup_ref,
                max_bfs_depth=effective_config.max_bfs_depth,
                stale_test_files=stale_test_files,
            )
            if not od_targets and has_source_py_changes:
                impact = ImpactResult(
                    selected_tests=[],
                    selection_reasons=[],
                    total_tests_in_repo=impact.total_tests_in_repo,
                    fallback_full_run=False,
                    fallback_reason=(
                        "NO_COVERAGE: no related test files matched (changed_test_files, "
                        "test_<stem>.py, IndexStore, and CallGraph were all empty); skipped "
                        "full-repo fallback."
                    ),
                    recall_confidence="NO_COVERAGE",
                    reduction_ratio=1.0,
                )
            elif od_targets:
                all_static_tests_set = set(call_graph.get_all_test_node_ids())
                covered_files = {t for t in od_targets if "::" not in t}
                covered_static = sum(
                    1
                    for t in all_static_tests_set
                    if t in od_targets or normalize_repo_path(t.split("::", 1)[0]) in covered_files
                )
                total_t = impact.total_tests_in_repo
                red_ratio = (
                    max(0.0, min(1.0, 1.0 - (covered_static / total_t))) if total_t > 0 else 0.0
                )
                impact = ImpactResult(
                    selected_tests=od_targets,
                    selection_reasons=od_reasons,
                    total_tests_in_repo=total_t,
                    fallback_full_run=False,
                    fallback_reason=None,
                    recall_confidence="ON_DEMAND_LOCAL",
                    reduction_ratio=round(red_ratio, 4),
                )

        # 2.2 Pure DeletionAudit: surface warnings & route baseline tests covering deleted lines
        deletion_audit_warnings: list[str] = []
        if ctx.pure_deletion_files:
            selected_set = set(impact.selected_tests)
            for fd in ctx.pure_deletion_files:
                lookup_path = fd.old_path or fd.file_path
                routed_set: set[str] = set(
                    index_store.lookup_base_line_coverage(
                        lookup_path, base_lookup_ref, fd.deleted_lines
                    )
                )
                if coverage_index is not None:
                    routed_set.update(coverage_index.lookup_tests(lookup_path, fd.deleted_lines))
                routed = sorted(routed_set)
                if not impact.fallback_full_run:
                    for tid in routed:
                        if tid not in selected_set:
                            selected_set.add(tid)
                            impact.selected_tests.append(tid)
                            impact.selection_reasons.append(
                                SelectionReason(
                                    test_node_id=tid,
                                    source="deletion_audit",
                                    matched_symbol=lookup_path,
                                    hop_distance=0,
                                )
                            )
                impact.selected_tests.sort()
                preview = ", ".join(str(x) for x in fd.deleted_lines[:10])
                if len(fd.deleted_lines) > 10:
                    preview += f", ... (+{len(fd.deleted_lines) - 10} more)"
                deletion_audit_warnings.append(
                    f"DeletionAudit: pure deletion in {fd.file_path} "
                    f"(deleted lines: {preview}; routed {len(routed)} baseline test(s))."
                )

        suspected_bugs: list[FailureDiagnosis] = []
        mutation_summary: MutationSummary | None = None
        baseline_passed = True
        evaluator = GateEvaluator(config=effective_config)
        executed_tests_count = 0
        hook_fallback_count = 0
        truncated = False
        deadline = (
            (time.monotonic() + run_config.time_budget_sec)
            if run_config.time_budget_sec is not None
            else None
        )

        on_demand_target_lines: dict[str, set[int]] = {}
        for fd in file_diffs:
            if (
                fd.is_test_file
                or fd.change_type == ChangeType.DELETED
                or not fd.file_path.endswith(".py")
            ):
                continue
            diff_lines = set(fd.added_lines) | set(fd.base_lookup_lines)
            if diff_lines:
                on_demand_target_lines[normalize_repo_path(fd.file_path)] = diff_lines

        with create_sandbox_runner(repo_path, effective_config) as sandbox:
            baseline_targets = (
                impact.selected_tests
                if (impact.selected_tests and not impact.fallback_full_run)
                else None
            )
            baseline_target_files = {
                normalize_repo_path(t) for t in (baseline_targets or ()) if "::" not in t
            }
            refresh_test_files = [
                tf
                for tf in stale_test_files
                if _is_runnable_test_file(tf)
                and normalize_repo_path(tf) not in baseline_target_files
            ]
            # 2.5 On-Demand incremental coverage refresh for changed test files (RFC P0-3)
            if (
                refresh_test_files
                and not impact.fallback_full_run
                and impact.recall_confidence != "NO_COVERAGE"
            ):
                try:
                    test_cov_out = await sandbox.run_pytest_async(
                        tests=refresh_test_files,
                        collect_coverage=True,
                        cov_target=effective_config.src_dir,
                    )
                    if test_cov_out.test_durations_ms:
                        index_store.upsert_test_durations_ms(test_cov_out.test_durations_ms)
                    if test_cov_out.coverage_data_path is not None:
                        index_store.update_from_coverage_file(
                            cov_file=test_cov_out.coverage_data_path,
                            updated_test_files=refresh_test_files,
                            dirty_source_files=([] if clean_tree else changed_source_files),
                            is_clean_baseline=False,
                            target_lines_by_file=(
                                on_demand_target_lines
                                if impact.recall_confidence == "ON_DEMAND_LOCAL"
                                else None
                            ),
                        )
                except Exception as exc:
                    logger.debug("Skipped on-demand test-file coverage refresh: %s", exc)

            # 3. Baseline RTS execution + Incremental Coverage
            if impact.fallback_full_run or impact.selected_tests:
                use_cov_context = True
                cov_timeout: int | None = None
                if impact.recall_confidence == "ON_DEMAND_LOCAL" and baseline_targets:
                    whole_file_targets = [t for t in baseline_targets if "::" not in t]
                    rem_budget = (deadline - time.monotonic()) if deadline is not None else None
                    if len(whole_file_targets) >= 2 or (
                        rem_budget is not None and rem_budget < 18.0
                    ):
                        use_cov_context = False
                    if rem_budget is not None:
                        ratio = 0.55 if use_cov_context else 0.7
                        floor = 8 if use_cov_context else 5
                        cov_timeout = max(
                            floor,
                            min(effective_config.sandbox_timeout_sec, int(rem_budget * ratio)),
                        )
                baseline_out = await sandbox.run_pytest_async(
                    tests=baseline_targets,
                    collect_coverage=True,
                    cov_target=effective_config.src_dir,
                    cov_context=use_cov_context,
                    timeout_sec=cov_timeout,
                )
                if (
                    impact.recall_confidence == "ON_DEMAND_LOCAL"
                    and use_cov_context
                    and baseline_out.result.timed_out
                    and (deadline is None or (deadline - time.monotonic()) > 5.0)
                ):
                    use_cov_context = False
                    retry_timeout: int | None = None
                    if deadline is not None:
                        retry_rem = deadline - time.monotonic()
                        retry_timeout = max(
                            5,
                            min(effective_config.sandbox_timeout_sec, int(retry_rem * 0.7)),
                        )
                    baseline_out = await sandbox.run_pytest_async(
                        tests=baseline_targets,
                        collect_coverage=True,
                        cov_target=effective_config.src_dir,
                        cov_context=False,
                        timeout_sec=retry_timeout,
                    )
                if baseline_out.test_durations_ms:
                    index_store.upsert_test_durations_ms(baseline_out.test_durations_ms)
                executed_tests_count = max(
                    baseline_out.result.passed_count + baseline_out.result.failed_count,
                    len(baseline_targets) if baseline_targets else 0,
                )
                if baseline_out.result.exit_code != 0 and baseline_out.result.exit_code != 5:
                    baseline_passed = False
                    for fail in baseline_out.raw_failures:
                        suspected_bugs.append(
                            FailureDiagnosis(
                                category=FailureCategory.ASSERTION_MISMATCH,
                                failed_test_name=fail.get("test_name", "<baseline>"),
                                error_summary=fail.get("message", "Baseline test failed"),
                                traceback_tail=fail.get("traceback", "")[-1500:],
                                repairable=False,
                                suspected_source_bug=True,
                                reason="Existing regression test failed on PR changes.",
                            )
                        )
                if baseline_out.coverage_data_path is not None:
                    inc_cov = compute_incremental_coverage(
                        cov_file=baseline_out.coverage_data_path,
                        repo_root=repo_path,
                        file_diffs=file_diffs,
                    )
                    try:
                        head_sha: str | None = None
                        if clean_tree and baseline_targets is None and baseline_passed:
                            head_proc = subprocess.run(
                                ["git", "rev-parse", "HEAD"],
                                cwd=repo_path,
                                capture_output=True,
                                text=True,
                                encoding="utf-8",
                                errors="replace",
                            )
                            head_sha = (
                                head_proc.stdout.strip() if head_proc.returncode == 0 else None
                            )
                        if use_cov_context:
                            is_clean_baseline = bool(
                                clean_tree and baseline_targets is None and baseline_passed
                            )
                            index_store.update_from_coverage_file(
                                cov_file=baseline_out.coverage_data_path,
                                updated_test_files=(stale_test_files if baseline_passed else None),
                                dirty_source_files=([] if clean_tree else changed_source_files),
                                is_clean_baseline=is_clean_baseline,
                                head_commit=head_sha,
                                target_lines_by_file=(
                                    on_demand_target_lines
                                    if (
                                        impact.recall_confidence == "ON_DEMAND_LOCAL"
                                        and not is_clean_baseline
                                    )
                                    else None
                                ),
                            )
                        if (
                            use_cov_context
                            and clean_tree
                            and baseline_targets is None
                            and baseline_passed
                            and (coverage_index is None or impact.fallback_full_run)
                        ):
                            warmed_idx = CoverageMapIndex.build_from_coverage_file(
                                cov_file=baseline_out.coverage_data_path,
                                repo_root=repo_path,
                                all_tests=call_graph.get_all_test_node_ids(),
                                indexed_commit=head_sha or None,
                            )
                            if warmed_idx.line_to_tests:
                                warmed_idx.save(cov_cache)
                    except Exception as exc:
                        logger.debug("Skipped content-addressed coverage update: %s", exc)
                else:
                    inc_cov = IncrementalCoverageResult(line_coverage=None, branch_coverage=None)
            else:
                inc_cov = compute_incremental_coverage(
                    cov_file=repo_path / ".diffguard" / "__missing__.cov",
                    repo_root=repo_path,
                    file_diffs=file_diffs,
                )

            # 4. Diff-Level Byte-Offset AST Mutation Testing (with Stratified Sampling & Budget)
            generator = MutantGenerator(include_v15=effective_config.mutation_include_v15)
            all_mutants, skipped_eq = generator.generate_for_diffs(repo_path, file_diffs)
            total_candidates = len(all_mutants)
            was_sampled = (
                effective_config.max_mutants_per_run > 0
                and total_candidates > effective_config.max_mutants_per_run
            )
            mutants = select_stratified_mutants(all_mutants, effective_config.max_mutants_per_run)
            mutant_runner = MutantRunner(config=effective_config)

            if mutants:
                eff_line_routes: dict[str, dict[int, list[str]]] = {
                    fp: {int(ln): list(tids) for ln, tids in lm.items()}
                    for fp, lm in inc_cov.line_to_tests_by_file.items()
                }
                for fd in file_diffs:
                    if fd.is_test_file or fd.change_type == ChangeType.DELETED:
                        continue
                    cached_routes = index_store.lookup_file_coverage(fd, base_ref=base_lookup_ref)
                    if cached_routes:
                        merged_fp = eff_line_routes.setdefault(fd.file_path, {})
                        for ln, tids in cached_routes.items():
                            ln_int = int(ln)
                            existing_tids = merged_fp.setdefault(ln_int, [])
                            for tid in tids:
                                if tid not in existing_tids:
                                    existing_tids.append(tid)
                # Recompute uncovered lines/coverage when persisted IndexStore fills Turn 2+ gaps.
                if inc_cov.uncovered_lines_by_file and inc_cov.total_executable_changed_lines > 0:
                    updated_uncov: dict[str, list[int]] = {}
                    filled_count = 0
                    for fp, lines in inc_cov.uncovered_lines_by_file.items():
                        fp_routes = eff_line_routes.get(fp, {})
                        remaining_lines = [ln for ln in lines if ln not in fp_routes]
                        filled_count += len(lines) - len(remaining_lines)
                        if remaining_lines:
                            updated_uncov[fp] = remaining_lines
                    if filled_count > 0:
                        new_cov_lines = min(
                            inc_cov.total_executable_changed_lines,
                            inc_cov.covered_changed_lines + filled_count,
                        )
                        inc_cov = inc_cov.model_copy(
                            update={
                                "uncovered_lines_by_file": updated_uncov,
                                "covered_changed_lines": new_cov_lines,
                                "line_coverage": round(
                                    new_cov_lines / inc_cov.total_executable_changed_lines,
                                    4,
                                ),
                            }
                        )
                stored_durations = index_store.get_test_durations_ms()

                remaining_budget: float | None = None
                if deadline is not None:
                    remaining_budget = deadline - time.monotonic()
                    if remaining_budget <= 0:
                        truncated = True
                if not truncated:
                    mut_selected_tests: list[str] | None = (
                        [] if impact.recall_confidence == "NO_COVERAGE" else baseline_targets
                    )
                    mutation_summary = await mutant_runner.run_async(
                        mutants=mutants,
                        sandbox=sandbox,
                        selected_tests=mut_selected_tests,
                        skipped_equivalent_count=skipped_eq,
                        total_candidates=total_candidates,
                        sampled=was_sampled,
                        uncovered_lines_by_file=inc_cov.uncovered_lines_by_file,
                        line_to_tests_by_file=eff_line_routes,
                        test_durations_ms=stored_durations,
                        time_budget_sec=remaining_budget,
                        progress_callback=progress_callback,
                    )
                    truncated = bool(mutation_summary.truncated)

            hook_fallback_count = max(
                int(getattr(sandbox, "hook_fallback_count", 0) or 0),
                mutation_summary.hook_fallback_count if mutation_summary is not None else 0,
            )

        # 5. Honest Deterministic Gate Verdict
        gate_status, gate_reasons = evaluator.evaluate(
            baseline_passed=baseline_passed,
            incremental_line_coverage=inc_cov.line_coverage,
            incremental_branch_coverage=inc_cov.branch_coverage,
            mutation_summary=mutation_summary,
            suspected_bugs=suspected_bugs,
            changed_files=changed_source_files,
            untracked_non_py_files=untracked_non_py_files,
            executed_tests_count=executed_tests_count,
            recall_confidence=impact.recall_confidence,
            deletion_audit_warnings=deletion_audit_warnings,
            truncated=truncated,
        )

        verdict = GateVerdict(
            run_id=run_id,
            status=gate_status,
            impact=impact,
            recall_confidence=impact.recall_confidence,
            truncated=truncated,
            incremental_line_coverage=inc_cov.line_coverage,
            incremental_branch_coverage=inc_cov.branch_coverage,
            uncovered_lines_by_file=inc_cov.uncovered_lines_by_file,
            untracked_non_py_files=untracked_non_py_files,
            deletion_audit_warnings=deletion_audit_warnings,
            hook_fallback_count=hook_fallback_count,
            mutation_summary=mutation_summary,
            suspected_bugs=suspected_bugs,
            summary_reasons=gate_reasons,
        )

        if run_config.report_out_path is not None:
            md = render_markdown_report(verdict)
            run_config.report_out_path.parent.mkdir(parents=True, exist_ok=True)
            run_config.report_out_path.write_text(md, encoding="utf-8")

        return verdict
