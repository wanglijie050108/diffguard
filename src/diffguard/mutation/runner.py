"""Concurrent incremental mutation runner with pytest `-x` fail-fast."""

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from diffguard.config import DiffGuardConfig
from diffguard.models.mutation import Mutant, MutantStatus, MutationSummary
from diffguard.mutation.generator import GeneratedMutant
from diffguard.sandbox.runner import BaseSandboxRunner
from diffguard.utils import normalize_repo_path

logger = logging.getLogger(__name__)


def _prioritize_line_tests(source_file: str, tests: list[str]) -> list[str]:
    """Order direct unit tests matching `test_<stem>.py` first so `pytest -x` kills fastest."""
    stem = Path(source_file).stem
    preferred_names = {f"test_{stem}.py", f"{stem}_test.py"}
    return sorted(
        tests,
        key=lambda tid: (0 if Path(tid.split("::", 1)[0]).name in preferred_names else 1, tid),
    )


class MutantRunner:
    """并发变异测试执行器：行级覆盖精确路由 + 未覆盖行 0ms 短路 + `pytest -x` 快速失败。"""

    def __init__(self, config: DiffGuardConfig | None = None) -> None:
        self.config = config or DiffGuardConfig()

    def run(
        self,
        mutants: list[GeneratedMutant],
        sandbox: BaseSandboxRunner,
        selected_tests: list[str] | None = None,
        extra_test_files: dict[str, str] | None = None,
        skipped_equivalent_count: int = 0,
        total_candidates: int | None = None,
        sampled: bool = False,
        uncovered_lines_by_file: dict[str, list[int]] | None = None,
        line_to_tests_by_file: dict[str, dict[int, list[str]]] | None = None,
        allow_line_routing: bool = True,
        allow_uncovered_shortcut: bool = True,
    ) -> MutationSummary:
        """Execute generated mutants concurrently and aggregate `MutationSummary`."""
        eff_candidates = total_candidates if total_candidates is not None else len(mutants)
        if not mutants:
            return MutationSummary(
                total_generated=0,
                total_candidates=eff_candidates,
                sampled=sampled,
                killed=0,
                survived=0,
                no_coverage=0,
                unsafe_skipped=0,
                timeout_killed=0,
                skipped=skipped_equivalent_count,
                hook_fallback_count=0,
                mutation_score=None,
                covered_mutation_score=None,
                survived_mutants=[],
                no_coverage_mutants=[],
                unsafe_warnings=[],
            )

        test_targets: list[str] | None
        if selected_tests is None:
            test_targets = None
        else:
            test_targets = list(selected_tests)
            if extra_test_files:
                for extra_path in extra_test_files:
                    if extra_path not in test_targets:
                        test_targets.append(extra_path)
            if not test_targets:
                test_targets = None

        uncovered_sets: dict[str, set[int]] = {
            normalize_repo_path(fp): set(lines)
            for fp, lines in (uncovered_lines_by_file or {}).items()
        }
        norm_line_routes: dict[str, dict[int, list[str]]] = (
            {
                normalize_repo_path(fp): {
                    int(ln): _prioritize_line_tests(fp, tids) for ln, tids in line_map.items()
                }
                for fp, line_map in (line_to_tests_by_file or {}).items()
            }
            if allow_line_routing
            else {}
        )

        is_local_sandbox = bool(getattr(sandbox, "is_local", False))
        state_lock = threading.Lock()
        unsafe_warnings: list[str] = []
        hook_fallbacks = [0]

        def _evaluate_one(item: GeneratedMutant) -> Mutant:
            m = item.mutant
            norm_fp = normalize_repo_path(m.file_path)

            # P1-2: Pre-execution check for narrow destructive calls in local sandbox mode
            if is_local_sandbox and item.unsafe_side_effects:
                eff_desc = ", ".join(item.unsafe_side_effects)
                warn_msg = (
                    f"{m.file_path}:{m.line_no} ({eff_desc}): high-risk destructive call "
                    "in local sandbox mode; consider `sandbox_mode='docker'` or "
                    "`--skip-unsafe-local`."
                )
                logger.warning("DiffGuard unsafe local mutation warning: %s", warn_msg)
                with state_lock:
                    if warn_msg not in unsafe_warnings:
                        unsafe_warnings.append(warn_msg)
                if self.config.skip_unsafe_local:
                    return m.model_copy(
                        update={
                            "status": MutantStatus.UNSAFE_SKIPPED,
                            "duration_ms": 0,
                            "unsafe_side_effect_reasons": list(item.unsafe_side_effects),
                        }
                    )

            # P0-3: Fast path 1 — uncovered non-import-time lines cannot be killed (0ms NO_COVERAGE)
            if (
                allow_uncovered_shortcut
                and not extra_test_files
                and not item.is_import_time
                and m.line_no in uncovered_sets.get(norm_fp, set())
            ):
                base_hint = m.kill_hint
                hint = (
                    f"No test executed line {m.line_no}. "
                    f"Add a test reaching this path first, then: {base_hint}"
                    if base_hint
                    else f"No test executed line {m.line_no}. Add a test reaching this path."
                )
                return m.model_copy(
                    update={
                        "status": MutantStatus.NO_COVERAGE,
                        "duration_ms": 0,
                        "kill_hint": hint,
                    }
                )

            # Validate syntax before launching sandbox
            try:
                compile(item.mutated_source, m.file_path, "exec")
            except SyntaxError:
                return m.model_copy(update={"status": MutantStatus.COMPILE_ERROR})

            # Fast path 2: Route mutant ONLY to the exact tests that executed `m.line_no`
            per_line_targets = norm_line_routes.get(norm_fp, {}).get(m.line_no)
            effective_targets: list[str] | None
            if per_line_targets:
                routed_list = list(per_line_targets)
                if extra_test_files:
                    for extra_path in extra_test_files:
                        if extra_path not in routed_list:
                            routed_list.append(extra_path)
                effective_targets = routed_list
            else:
                effective_targets = test_targets

            exec_out = sandbox.run_pytest(
                tests=effective_targets,
                extra_files=extra_test_files,
                file_overrides={m.file_path: item.mutated_source},
                collect_coverage=False,
                fail_fast=True,
                timeout_sec=self.config.sandbox_timeout_sec,
            )
            if getattr(exec_out, "hook_fallback_used", False):
                with state_lock:
                    hook_fallbacks[0] += 1
            res = exec_out.result

            if res.timed_out:
                return m.model_copy(
                    update={
                        "status": MutantStatus.TIMEOUT,
                        "duration_ms": res.duration_ms,
                    }
                )
            # pytest exit codes: 0=all passed, 1=test failures (KILLED),
            # 2=interrupted/import error (KILLED), 3=internal error,
            # 4=CLI usage/not found, 5=no tests collected
            if res.exit_code in (4, 5):
                no_cov_hint = (
                    f"No covering test ran line {m.line_no}. "
                    f"Add a test reaching this path first, then: {m.kill_hint}"
                    if m.kill_hint
                    else f"No covering test ran line {m.line_no}."
                )
                return m.model_copy(
                    update={
                        "status": MutantStatus.NO_COVERAGE,
                        "duration_ms": res.duration_ms,
                        "kill_hint": no_cov_hint,
                    }
                )
            if res.exit_code != 0:
                killing_test = (
                    exec_out.raw_failures[0]["test_name"]
                    if exec_out.raw_failures
                    else (effective_targets[0] if effective_targets else "<pytest>")
                )
                return m.model_copy(
                    update={
                        "status": MutantStatus.KILLED,
                        "killing_test": killing_test,
                        "duration_ms": res.duration_ms,
                    }
                )
            return m.model_copy(
                update={
                    "status": MutantStatus.SURVIVED,
                    "duration_ms": res.duration_ms,
                }
            )

        max_workers = max(1, min(self.config.mutation_workers, len(mutants)))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            evaluated: list[Mutant] = list(pool.map(_evaluate_one, mutants))

        killed = sum(1 for m in evaluated if m.status == MutantStatus.KILLED)
        timeout_killed = sum(1 for m in evaluated if m.status == MutantStatus.TIMEOUT)
        survived_list = [m for m in evaluated if m.status == MutantStatus.SURVIVED]
        no_cov_list = [m for m in evaluated if m.status == MutantStatus.NO_COVERAGE]
        survived = len(survived_list)
        no_coverage = len(no_cov_list)
        unsafe_skipped = sum(1 for m in evaluated if m.status == MutantStatus.UNSAFE_SKIPPED)
        compile_err = sum(1 for m in evaluated if m.status == MutantStatus.COMPILE_ERROR)

        # Keep `no_coverage` in the main denominator (Stryker/PITest style) to prevent inflating
        # score by leaving lines untested; compute `covered_mutation_score` separately.
        valid_total = killed + timeout_killed + survived + no_coverage
        score = round((killed + timeout_killed) / valid_total, 4) if valid_total > 0 else None
        covered_valid = killed + timeout_killed + survived
        covered_score = (
            round((killed + timeout_killed) / covered_valid, 4) if covered_valid > 0 else None
        )

        return MutationSummary(
            total_generated=len(evaluated),
            total_candidates=eff_candidates,
            sampled=sampled,
            killed=killed,
            survived=survived,
            no_coverage=no_coverage,
            unsafe_skipped=unsafe_skipped,
            timeout_killed=timeout_killed,
            skipped=skipped_equivalent_count + compile_err,
            hook_fallback_count=hook_fallbacks[0],
            mutation_score=score,
            covered_mutation_score=covered_score,
            survived_mutants=survived_list,
            no_coverage_mutants=no_cov_list,
            unsafe_warnings=sorted(unsafe_warnings),
        )
