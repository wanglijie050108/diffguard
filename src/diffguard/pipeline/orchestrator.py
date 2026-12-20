"""End-to-end deterministic DiffGuard verification pipeline orchestrator."""

import logging
import subprocess
import time
from collections.abc import Awaitable, Callable
from uuid import uuid4

from diffguard.config import DiffGuardConfig
from diffguard.diff_engine.context import DiffContext
from diffguard.impact.call_graph import CallGraphEngine
from diffguard.impact.coverage_map import CoverageMapIndex
from diffguard.impact.index_store import IndexStore, is_working_tree_clean
from diffguard.impact.selector import ImpactSelector
from diffguard.models.diff import ChangeType
from diffguard.models.execution import FailureCategory, FailureDiagnosis
from diffguard.models.graph import SelectionReason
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

logger = logging.getLogger(__name__)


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
        call_graph = CallGraphEngine()
        call_graph.build(repo_path)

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

        # 2.2 Pure DeletionAudit: surface warnings & route baseline tests covering deleted lines
        base_lookup_ref = (
            "HEAD"
            if (ctx.working_tree or ctx.staged) and ctx.base_ref in ("", "HEAD~1")
            else (ctx.base_ref or "HEAD")
        )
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

        with create_sandbox_runner(repo_path, effective_config) as sandbox:
            # 2.5 On-Demand incremental coverage refresh for changed test files (RFC P0-3)
            if stale_test_files and not impact.fallback_full_run:
                try:
                    test_cov_out = await sandbox.run_pytest_async(
                        tests=stale_test_files,
                        collect_coverage=True,
                        cov_target=effective_config.src_dir,
                    )
                    if test_cov_out.test_durations_ms:
                        index_store.upsert_test_durations_ms(test_cov_out.test_durations_ms)
                    if test_cov_out.coverage_data_path is not None:
                        index_store.update_from_coverage_file(
                            cov_file=test_cov_out.coverage_data_path,
                            updated_test_files=stale_test_files,
                            dirty_source_files=([] if clean_tree else changed_source_files),
                            is_clean_baseline=False,
                        )
                except Exception as exc:
                    logger.debug("Skipped on-demand test-file coverage refresh: %s", exc)

            # 3. Baseline RTS execution + Incremental Coverage
            baseline_targets = (
                impact.selected_tests
                if (impact.selected_tests and not impact.fallback_full_run)
                else None
            )
            if impact.fallback_full_run or impact.selected_tests:
                baseline_out = await sandbox.run_pytest_async(
                    tests=baseline_targets,
                    collect_coverage=True,
                    cov_target=effective_config.src_dir,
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
                        index_store.update_from_coverage_file(
                            cov_file=baseline_out.coverage_data_path,
                            updated_test_files=(stale_test_files if baseline_passed else None),
                            dirty_source_files=([] if clean_tree else changed_source_files),
                            is_clean_baseline=bool(
                                clean_tree and baseline_targets is None and baseline_passed
                            ),
                            head_commit=head_sha,
                        )
                        if (
                            clean_tree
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
                    if fd.file_path not in eff_line_routes:
                        cached_routes = index_store.lookup_file_coverage(
                            fd, base_ref=base_lookup_ref
                        )
                        if cached_routes:
                            eff_line_routes[fd.file_path] = cached_routes
                stored_durations = index_store.get_test_durations_ms()

                remaining_budget: float | None = None
                if deadline is not None:
                    remaining_budget = deadline - time.monotonic()
                    if remaining_budget <= 0:
                        truncated = True
                if not truncated:
                    mutation_summary = await mutant_runner.run_async(
                        mutants=mutants,
                        sandbox=sandbox,
                        selected_tests=baseline_targets,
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
