"""End-to-end DiffGuard pipeline orchestrator."""

import logging
import subprocess
import uuid
from pathlib import Path

from diffguard.agent.llm_client import BaseLLMClient, OpenAILLMClient
from diffguard.agent.router import ModelRouter
from diffguard.agent.state_machine import ControlledHealingAgent
from diffguard.config import DiffGuardConfig
from diffguard.context.slicer import ASTContextSlicer
from diffguard.diff_engine.git_parser import (
    is_ignored_doc_path,
    parse_diff_text,
    run_git_diff,
)
from diffguard.diff_engine.symbol_locator import enrich_file_diffs
from diffguard.impact.call_graph import CallGraphEngine
from diffguard.impact.coverage_map import CoverageMapIndex
from diffguard.impact.index_store import IndexStore, is_working_tree_clean
from diffguard.impact.selector import ImpactSelector
from diffguard.models.diff import ChangeType, FileDiff
from diffguard.models.execution import FailureCategory, FailureDiagnosis
from diffguard.models.mutation import MutationSummary
from diffguard.models.pipeline import AgentStepTrace, GateStatus, GateVerdict, RunConfig
from diffguard.mutation.flaky_guard import FlakyGuard
from diffguard.mutation.generator import MutantGenerator, select_stratified_mutants
from diffguard.mutation.runner import MutantRunner
from diffguard.pipeline.gate import GateEvaluator
from diffguard.reporters.markdown import render_markdown_report
from diffguard.reporters.patch_exporter import export_test_patch, render_test_patch
from diffguard.sandbox.coverage_parser import (
    IncrementalCoverageResult,
    compute_incremental_coverage,
)
from diffguard.sandbox.runner import create_sandbox_runner
from diffguard.utils import detect_repo_src_dir, resolve_target_test_path

logger = logging.getLogger(__name__)


def _load_base_file_overrides(
    repo_path: Path,
    base_ref: str,
    file_diffs: list[FileDiff],
    *,
    working_tree: bool = False,
    staged: bool = False,
) -> dict[str, str]:
    """Read `base_ref` versions of modified Python source files for differential Oracle checks."""
    if not (repo_path / ".git").exists():
        return {}
    eff_base = base_ref or "HEAD"
    if (working_tree or staged) and eff_base == "HEAD~1":
        chk = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", "HEAD~1^{commit}"],
            cwd=repo_path,
            capture_output=True,
        )
        if chk.returncode != 0:
            eff_base = "HEAD"

    overrides: dict[str, str] = {}
    for fd in file_diffs:
        if (
            fd.is_test_file
            or fd.change_type != ChangeType.MODIFIED
            or not fd.file_path.endswith(".py")
        ):
            continue
        proc = subprocess.run(
            ["git", "show", f"{eff_base}:{fd.file_path}"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode == 0:
            overrides[fd.file_path] = proc.stdout
    return overrides


def _record_step_suspected_bugs(
    suspected_bugs: list[FailureDiagnosis],
    new_bugs: list[FailureDiagnosis],
    traces: list[AgentStepTrace],
    already_passed: bool,
) -> None:
    """Preserve PASS gates during optional reinforcement by keeping only true regressions."""
    if not already_passed:
        suspected_bugs.extend(new_bugs)
        return
    kept = [b for b in new_bugs if b.differential_verified is True]
    dropped = len(new_bugs) - len(kept)
    suspected_bugs.extend(kept)
    if dropped > 0:
        traces.append(
            AgentStepTrace(
                step_index=len(traces) + 1,
                state="SAFE_REINFORCEMENT_DISCARDED",
                model_used="gate_guard",
                note=(
                    f"Discarded {dropped} non-regression anomaly(ies) during optional "
                    "reinforcement to preserve PASS gate"
                ),
            )
        )


class PipelineOrchestrator:
    """串联 Diff -> RTS -> 沙箱基线 -> AI 受控自愈 -> 增量变异 -> 反 Flaky 的总控引擎。"""

    def __init__(
        self,
        config: DiffGuardConfig | None = None,
        llm_client: BaseLLMClient | None = None,
    ) -> None:
        self.config = config or DiffGuardConfig()
        self.llm_client = llm_client

    async def run(self, run_config: RunConfig) -> GateVerdict:
        repo_path = run_config.repo_path.resolve()
        run_id = uuid.uuid4().hex[:12]

        detected_src_dir = detect_repo_src_dir(repo_path, self.config.src_dir)
        effective_config = self.config.model_copy(
            update={
                "max_cost_usd_per_pr": run_config.budget_usd,
                "src_dir": detected_src_dir,
            }
        )

        # 1. Git Diff + AST Symbol Enrichment (committed range, staged index, or working tree)
        raw_diff = run_git_diff(
            repo_path,
            base=run_config.base_ref,
            head=run_config.head_ref,
            working_tree=run_config.working_tree,
            staged=run_config.staged,
        )
        file_diffs = enrich_file_diffs(
            repo_path,
            parse_diff_text(
                raw_diff,
                critical_file_globs=effective_config.critical_file_globs,
            ),
        )
        untracked_non_py_files = sorted(
            {
                fd.file_path
                for fd in file_diffs
                if not fd.file_path.endswith(".py")
                and not fd.is_critical_config
                and not is_ignored_doc_path(fd.file_path)
            }
        )

        # 2. Hybrid RTS (Static Call Graph + Dynamic Coverage Map with Hunk Base-Line Mapping)
        call_graph = CallGraphEngine()
        call_graph.build(repo_path)

        index_store = IndexStore(repo_path)
        clean_tree = (
            not run_config.working_tree
            and not run_config.staged
            and is_working_tree_clean(repo_path)
        )
        changed_test_files = [
            fd.file_path
            for fd in file_diffs
            if fd.is_test_file and fd.change_type != ChangeType.DELETED
        ]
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
            head_ref=run_config.head_ref,
            working_tree=run_config.working_tree,
            staged=run_config.staged,
            allow_static_cold_start=run_config.fast_static_only,
        )

        candidate_tests: dict[str, str] = {}
        accepted_tests: dict[str, str] = {}
        traces: list[AgentStepTrace] = []
        suspected_bugs: list[FailureDiagnosis] = []
        flaky_rejected_count = 0
        total_tokens = 0
        total_cost_usd = 0.0
        mutation_summary: MutationSummary | None = None
        baseline_passed = True
        changed_source_files = [
            fd.file_path
            for fd in file_diffs
            if not fd.is_test_file and fd.change_type != ChangeType.DELETED
        ]
        equivalent_claims: dict[str, str] = {}
        evaluator = GateEvaluator(config=effective_config)
        executed_tests_count = 0
        hook_fallback_count = 0

        with create_sandbox_runner(repo_path, effective_config) as sandbox:
            # 2.5 On-Demand incremental coverage refresh for changed test files (RFC P0-3)
            if stale_test_files and not impact.fallback_full_run:
                try:
                    test_cov_out = sandbox.run_pytest(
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
                baseline_out = sandbox.run_pytest(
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
                    # Content-addressed cache update: NEVER stamp dirty runs with HEAD SHA!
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
                # No tests selected for brand-new/untested code -> 0% incremental coverage
                inc_cov = compute_incremental_coverage(
                    cov_file=repo_path / ".diffguard" / "__missing__.cov",
                    repo_root=repo_path,
                    file_diffs=file_diffs,
                )

            # 4. Controlled Self-Healing AI Test Generation (when gaps exist and AI enabled)
            ai_active = (not run_config.no_ai) and (
                self.llm_client is not None or bool(effective_config.llm_api_key)
            )
            if not run_config.no_ai and not ai_active:
                logger.warning(
                    "LLM API key not set and no client injected; skipping AI generation stage."
                )

            router: ModelRouter | None = None
            agent: ControlledHealingAgent | None = None
            slicer: ASTContextSlicer | None = None
            context_by_source_file: dict[str, tuple[FileDiff, str]] = {}
            original_disk_tests: dict[str, str] = {}

            def _read_original_test(rel_test_path: str) -> str:
                if rel_test_path not in original_disk_tests:
                    abs_test = repo_path / rel_test_path
                    original_disk_tests[rel_test_path] = (
                        abs_test.read_text(encoding="utf-8", errors="replace")
                        if abs_test.is_file()
                        else ""
                    )
                return original_disk_tests[rel_test_path]

            if ai_active:
                client = self.llm_client or OpenAILLMClient(
                    config=effective_config,
                    cache_path=repo_path / ".diffguard" / "cache" / "llm_cache.json",
                )
                router = ModelRouter(llm_client=client, config=effective_config)
                agent = ControlledHealingAgent(router=router, config=effective_config)
                slicer = ASTContextSlicer(call_graph=call_graph)
                base_file_overrides = _load_base_file_overrides(
                    repo_path,
                    run_config.base_ref,
                    file_diffs,
                    working_tree=run_config.working_tree,
                    staged=run_config.staged,
                )

                target_diffs = [
                    fd
                    for fd in file_diffs
                    if not fd.is_test_file
                    and fd.change_type != ChangeType.DELETED
                    and fd.file_path.endswith(".py")
                    and (fd.file_path in inc_cov.uncovered_lines_by_file or fd.changed_symbols)
                ]

                for fd in target_diffs:
                    gen_test_path = resolve_target_test_path(
                        repo_path,
                        fd.file_path,
                        effective_config.src_dir,
                        selected_tests=impact.selected_tests,
                    )
                    context_by_source_file[fd.file_path] = (fd, gen_test_path)
                    disk_test_code = _read_original_test(gen_test_path)

                    uncovered = inc_cov.uncovered_lines_by_file.get(fd.file_path, [])
                    # Only invoke draft generation if there are uncovered changed lines
                    # or no existing tests cover this file
                    if not uncovered and (
                        inc_cov.line_coverage is not None and inc_cov.line_coverage >= 1.0
                    ):
                        continue

                    ctx = slicer.build_context(
                        repo_path=repo_path,
                        file_diff=fd,
                        diff_text=raw_diff,
                        token_budget=effective_config.context_token_budget,
                        uncovered_lines=uncovered,
                    )
                    base_existing_code = candidate_tests.get(gen_test_path, disk_test_code)
                    outcome = await agent.generate_and_heal(
                        context=ctx,
                        test_file_path=gen_test_path,
                        sandbox=sandbox,
                        base_file_overrides=base_file_overrides,
                        existing_test_code=base_existing_code,
                    )
                    traces.extend(outcome.traces)
                    suspected_bugs.extend(outcome.suspected_bugs)
                    if outcome.accepted and outcome.test_code:
                        candidate_tests[gen_test_path] = outcome.test_code

            # 5. Diff-Level Incremental AST Mutation Testing (with Stratified Sampling)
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
                base_lookup_ref = (
                    "HEAD"
                    if (run_config.working_tree or run_config.staged)
                    and run_config.base_ref in ("", "HEAD~1")
                    else (run_config.base_ref or "HEAD")
                )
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

                mutation_summary = mutant_runner.run(
                    mutants=mutants,
                    sandbox=sandbox,
                    selected_tests=baseline_targets,
                    extra_test_files=candidate_tests if candidate_tests else None,
                    skipped_equivalent_count=skipped_eq,
                    total_candidates=total_candidates,
                    sampled=was_sampled,
                    uncovered_lines_by_file=inc_cov.uncovered_lines_by_file,
                    line_to_tests_by_file=eff_line_routes,
                    test_durations_ms=stored_durations,
                )

                # 6. Mutation-Guided Reinforcement Loop
                pre_status, _ = evaluator.evaluate(
                    baseline_passed=baseline_passed,
                    incremental_line_coverage=inc_cov.line_coverage,
                    incremental_branch_coverage=inc_cov.branch_coverage,
                    mutation_summary=mutation_summary,
                    suspected_bugs=suspected_bugs,
                    changed_files=changed_source_files,
                )
                already_passed = pre_status == GateStatus.PASS
                max_rounds = (
                    min(1, effective_config.max_mutation_rounds)
                    if already_passed
                    else effective_config.max_mutation_rounds
                )

                if (
                    ai_active
                    and agent is not None
                    and slicer is not None
                    and mutation_summary.survived_mutants
                    and max_rounds > 0
                ):
                    for _round in range(max_rounds):
                        if not mutation_summary.survived_mutants:
                            break
                        updated_any = False
                        # Group survived mutants by source file
                        by_file: dict[str, list] = {}
                        for m in mutation_summary.survived_mutants:
                            by_file.setdefault(m.file_path, []).append(m)

                        for src_file, surv_list in by_file.items():
                            fd_pair = context_by_source_file.get(src_file)
                            if fd_pair is None:
                                matching = [f for f in file_diffs if f.file_path == src_file]
                                if not matching:
                                    continue
                                fd = matching[0]
                                gen_path = resolve_target_test_path(
                                    repo_path,
                                    src_file,
                                    effective_config.src_dir,
                                    selected_tests=impact.selected_tests,
                                )
                            else:
                                fd, gen_path = fd_pair

                            disk_code = _read_original_test(gen_path)
                            existing_code = candidate_tests.get(gen_path, disk_code)
                            if not existing_code:
                                # Nothing generated or present on disk yet -> run generate_and_heal
                                ctx = slicer.build_context(
                                    repo_path=repo_path,
                                    file_diff=fd,
                                    diff_text=raw_diff,
                                    token_budget=effective_config.context_token_budget,
                                )
                                outcome = await agent.generate_and_heal(
                                    context=ctx,
                                    test_file_path=gen_path,
                                    sandbox=sandbox,
                                    base_file_overrides=base_file_overrides,
                                    existing_test_code=disk_code,
                                )
                                traces.extend(outcome.traces)
                                _record_step_suspected_bugs(
                                    suspected_bugs=suspected_bugs,
                                    new_bugs=outcome.suspected_bugs,
                                    traces=traces,
                                    already_passed=already_passed,
                                )
                                if outcome.accepted and outcome.test_code:
                                    candidate_tests[gen_path] = outcome.test_code
                                    updated_any = True
                                continue

                            ctx = slicer.build_context(
                                repo_path=repo_path,
                                file_diff=fd,
                                diff_text=raw_diff,
                                token_budget=effective_config.context_token_budget,
                            )
                            reinforce_out = await agent.reinforce_for_mutants(
                                context=ctx,
                                current_test_code=existing_code,
                                test_file_path=gen_path,
                                survived_mutants=surv_list,
                                sandbox=sandbox,
                                base_file_overrides=base_file_overrides,
                                original_disk_test_code=disk_code,
                            )
                            traces.extend(reinforce_out.traces)
                            equivalent_claims.update(reinforce_out.equivalent_claims)
                            _record_step_suspected_bugs(
                                suspected_bugs=suspected_bugs,
                                new_bugs=reinforce_out.suspected_bugs,
                                traces=traces,
                                already_passed=already_passed,
                            )
                            if reinforce_out.accepted and reinforce_out.test_code:
                                candidate_tests[gen_path] = reinforce_out.test_code
                                updated_any = True

                        if not updated_any:
                            break
                        mutation_summary = mutant_runner.run(
                            mutants=mutants,
                            sandbox=sandbox,
                            selected_tests=baseline_targets,
                            extra_test_files=candidate_tests if candidate_tests else None,
                            skipped_equivalent_count=skipped_eq,
                            total_candidates=total_candidates,
                            sampled=was_sampled,
                            uncovered_lines_by_file=inc_cov.uncovered_lines_by_file,
                            line_to_tests_by_file=eff_line_routes,
                            test_durations_ms=stored_durations,
                        )

                    if equivalent_claims:
                        for m in mutation_summary.survived_mutants:
                            if m.mutant_id in equivalent_claims:
                                m.suspected_equivalent_reason = equivalent_claims[m.mutant_id]

            # 7. Anti-Flaky Guard (pytest-randomly 3x, co-scheduled with companion tests)
            flaky_guard = FlakyGuard(config=effective_config)
            for test_path, test_code in candidate_tests.items():
                flaky_res = flaky_guard.verify(
                    test_path,
                    test_code,
                    sandbox,
                    companion_tests=baseline_targets,
                )
                if flaky_res.passed:
                    accepted_tests[test_path] = test_code
                else:
                    flaky_rejected_count += 1
                    traces.append(
                        AgentStepTrace(
                            step_index=len(traces) + 1,
                            state="FLAKY_REJECTED",
                            model_used="pytest-randomly",
                            sandbox_exit_code=1,
                            note=flaky_res.detail[:180],
                        )
                    )

            # 8. Final incremental coverage with accepted AI tests included
            if accepted_tests:
                final_targets: list[str] | None = (
                    None
                    if (baseline_targets is None and impact.fallback_full_run)
                    else list(baseline_targets or []) + list(accepted_tests.keys())
                )
                final_out = sandbox.run_pytest(
                    tests=final_targets,
                    extra_files=accepted_tests,
                    collect_coverage=True,
                    cov_target=effective_config.src_dir,
                )
                if final_out.coverage_data_path is not None:
                    inc_cov = compute_incremental_coverage(
                        cov_file=final_out.coverage_data_path,
                        repo_root=repo_path,
                        file_diffs=file_diffs,
                    )
                executed_tests_count = max(
                    executed_tests_count,
                    final_out.result.passed_count + final_out.result.failed_count,
                )

            if router is not None:
                total_tokens = router.total_tokens
                total_cost_usd = router.total_cost_usd

            hook_fallback_count = max(
                int(getattr(sandbox, "hook_fallback_count", 0) or 0),
                mutation_summary.hook_fallback_count if mutation_summary is not None else 0,
            )

        # 9. Gate Verdict + Reporters
        gate_status, gate_reasons = evaluator.evaluate(
            baseline_passed=baseline_passed,
            incremental_line_coverage=inc_cov.line_coverage,
            incremental_branch_coverage=inc_cov.branch_coverage,
            mutation_summary=mutation_summary,
            suspected_bugs=suspected_bugs,
            changed_files=changed_source_files,
            untracked_non_py_files=untracked_non_py_files,
            executed_tests_count=executed_tests_count,
        )

        exported_patches: list[Path] = []
        generated_patch_content = (
            (render_test_patch(accepted_tests, repo_root=repo_path) or None)
            if accepted_tests
            else None
        )
        if run_config.export_patch_path and generated_patch_content:
            patch_path = export_test_patch(
                accepted_tests,
                run_config.export_patch_path,
                repo_root=repo_path,
            )
            exported_patches.append(patch_path)

        applied_test_files: list[str] = []
        if run_config.apply_changes and accepted_tests:
            for rel_path, test_content in sorted(accepted_tests.items()):
                dest = (repo_path / rel_path).resolve()
                if not dest.is_relative_to(repo_path):
                    raise ValueError(f"Refusing to apply test outside repo root: {rel_path}")
                if dest.is_file():
                    prev = dest.read_text(encoding="utf-8", errors="replace")
                    if prev == test_content:
                        continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(test_content, encoding="utf-8")
                applied_test_files.append(rel_path)

        verdict = GateVerdict(
            run_id=run_id,
            status=gate_status,
            impact=impact,
            incremental_line_coverage=inc_cov.line_coverage,
            incremental_branch_coverage=inc_cov.branch_coverage,
            uncovered_lines_by_file=inc_cov.uncovered_lines_by_file,
            untracked_non_py_files=untracked_non_py_files,
            hook_fallback_count=hook_fallback_count,
            mutation_summary=mutation_summary,
            accepted_test_patches=exported_patches,
            applied_test_files=applied_test_files,
            generated_patch_content=generated_patch_content,
            flaky_rejected_count=flaky_rejected_count,
            suspected_bugs=suspected_bugs,
            total_tokens=total_tokens,
            total_cost_usd=total_cost_usd,
            traces=traces,
            summary_reasons=gate_reasons,
        )

        if run_config.report_out_path is not None:
            md = render_markdown_report(verdict)
            run_config.report_out_path.parent.mkdir(parents=True, exist_ok=True)
            run_config.report_out_path.write_text(md, encoding="utf-8")

        return verdict
