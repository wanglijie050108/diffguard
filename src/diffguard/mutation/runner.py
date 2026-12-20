"""Concurrent incremental mutation runner with 7-level verdict adjudication & top-15 routing."""

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from diffguard.config import DiffGuardConfig
from diffguard.models.mutation import Mutant, MutantStatus, MutationSummary
from diffguard.mutation.generator import GeneratedMutant
from diffguard.sandbox.runner import BaseSandboxRunner
from diffguard.utils import normalize_repo_path

logger = logging.getLogger(__name__)

_MAX_ROUTED_TESTS = 15
_SLOW_TEST_MS_THRESHOLD = 3000
_DEFAULT_TEST_DURATION_MS = 500


def classify_mutant_outcome(
    exit_code: int,
    *,
    timed_out: bool = False,
    audit_violations: list[dict[str, Any]] | None = None,
    hook_hit: bool = True,
    has_file_override: bool = True,
) -> MutantStatus:
    """Apply the Frozen v2.0 RFC 7-level verdict precedence (first match wins).

    1. `audit_violation.jsonl` non-empty -> `UNSAFE_LOCAL`
    2. Timed out -> `TIMEOUT`
    3. `exit_code in (2, 3, 4)` -> `INVALID` (never `KILLED`)
    4. `exit_code == 5` -> `NO_TESTS`
    5. `hook_hit` missing (with file override) -> `HOOK_MISSED` (never `SURVIVED`)
    6. `exit_code == 1` -> `KILLED`
    7. `exit_code == 0` -> `SURVIVED`
    8. Any other unexpected non-zero exit code -> `INVALID`
    """
    if audit_violations:
        return MutantStatus.UNSAFE_LOCAL
    if timed_out:
        return MutantStatus.TIMEOUT
    if exit_code not in (0, 1, 5):
        return MutantStatus.INVALID
    if exit_code == 5:
        return MutantStatus.NO_TESTS
    if has_file_override and not hook_hit:
        return MutantStatus.HOOK_MISSED
    if exit_code == 1:
        return MutantStatus.KILLED
    return MutantStatus.SURVIVED


def _prioritize_and_cap_tests(
    source_file: str,
    tests: list[str],
    test_durations_ms: dict[str, int] | None = None,
    max_tests: int = _MAX_ROUTED_TESTS,
) -> list[str]:
    """Order by file affinity (`test_<stem>.py`) and historical duration, keeping fastest <=15."""
    unique_tests = list(dict.fromkeys(tests))
    if not unique_tests:
        return []

    durations = test_durations_ms or {}
    stem = Path(source_file).stem
    preferred_names = {f"test_{stem}.py", f"{stem}_test.py"}

    fast_tests = [
        tid
        for tid in unique_tests
        if durations.get(tid, _DEFAULT_TEST_DURATION_MS) <= _SLOW_TEST_MS_THRESHOLD
    ]
    candidates = fast_tests if fast_tests else unique_tests
    ranked = sorted(
        candidates,
        key=lambda tid: (
            0 if Path(tid.split("::", 1)[0]).name in preferred_names else 1,
            durations.get(tid, _DEFAULT_TEST_DURATION_MS),
            tid,
        ),
    )
    return ranked[:max_tests] if max_tests > 0 else ranked


class MutantRunner:
    """并发变异测试执行器：多行并集行级路由 + Top-15 快速排序 + 严格 7 级裁决。"""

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
        test_durations_ms: dict[str, int] | None = None,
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
                no_tests=0,
                unsafe_local=0,
                unsafe_skipped=0,
                invalid=0,
                hook_missed=0,
                timeout_count=0,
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
                normalize_repo_path(fp): {int(ln): list(tids) for ln, tids in line_map.items()}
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
            end_ln = m.end_line if m.end_line and m.end_line >= m.line_no else m.line_no
            line_span = range(m.line_no, end_ln + 1)

            # Pre-execution check for narrow destructive calls in local sandbox mode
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

            # Fast path 1 — uncovered non-import-time mutant span cannot be killed (0ms)
            fp_uncov = uncovered_sets.get(norm_fp, set())
            if (
                allow_uncovered_shortcut
                and not extra_test_files
                and not item.is_import_time
                and fp_uncov
                and all(ln in fp_uncov for ln in line_span)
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
                return m.model_copy(update={"status": MutantStatus.SKIPPED_SYNTAX})

            # Fast path 2: Union of covering tests across `[line_no, end_line]`, top-15 fastest
            fp_routes = norm_line_routes.get(norm_fp, {})
            unioned_tests: list[str] = []
            seen_tests: set[str] = set()
            for ln in line_span:
                for tid in fp_routes.get(ln, ()):
                    if tid not in seen_tests:
                        seen_tests.add(tid)
                        unioned_tests.append(tid)

            effective_targets: list[str] | None
            if unioned_tests:
                routed_list = list(unioned_tests)
                if extra_test_files:
                    for extra_path in extra_test_files:
                        if extra_path not in routed_list:
                            routed_list.append(extra_path)
                effective_targets = _prioritize_and_cap_tests(
                    m.file_path, routed_list, test_durations_ms=test_durations_ms
                )
            elif test_targets is not None:
                effective_targets = _prioritize_and_cap_tests(
                    m.file_path, test_targets, test_durations_ms=test_durations_ms
                )
            else:
                effective_targets = None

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
            raw_violations = getattr(exec_out, "audit_violations", None)
            violations = raw_violations if isinstance(raw_violations, list) else []
            hook_hit_val = getattr(exec_out, "hook_hit", True)
            hook_hit = True if not isinstance(hook_hit_val, bool) else hook_hit_val

            verdict = classify_mutant_outcome(
                res.exit_code,
                timed_out=bool(res.timed_out),
                audit_violations=violations,
                hook_hit=hook_hit,
                has_file_override=True,
            )

            if verdict == MutantStatus.UNSAFE_LOCAL:
                detail = ", ".join(str(v.get("event", "unknown")) for v in violations[:3])
                warn_msg = (
                    f"{m.file_path}:{m.line_no} (audit-ro: {detail}): "
                    "blocked filesystem/subprocess write in local zero-copy sandbox."
                )
                with state_lock:
                    if warn_msg not in unsafe_warnings:
                        unsafe_warnings.append(warn_msg)
                return m.model_copy(
                    update={
                        "status": MutantStatus.UNSAFE_LOCAL,
                        "duration_ms": res.duration_ms,
                        "unsafe_side_effect_reasons": [
                            str(v.get("event", "audit")) for v in violations
                        ],
                    }
                )
            if verdict == MutantStatus.NO_TESTS:
                no_test_hint = (
                    f"No covering test ran line {m.line_no}. "
                    f"Add a test reaching this path first, then: {m.kill_hint}"
                    if m.kill_hint
                    else f"No covering test ran line {m.line_no}."
                )
                return m.model_copy(
                    update={
                        "status": MutantStatus.NO_TESTS,
                        "duration_ms": res.duration_ms,
                        "kill_hint": no_test_hint,
                    }
                )
            if verdict == MutantStatus.KILLED:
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
                    "status": verdict,
                    "duration_ms": res.duration_ms,
                }
            )

        max_workers = max(1, min(self.config.mutation_workers, len(mutants)))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            evaluated: list[Mutant] = list(pool.map(_evaluate_one, mutants))

        killed = sum(1 for m in evaluated if m.status == MutantStatus.KILLED)
        survived_list = [m for m in evaluated if m.status == MutantStatus.SURVIVED]
        no_cov_list = [m for m in evaluated if m.status == MutantStatus.NO_COVERAGE]
        survived = len(survived_list)
        no_coverage = len(no_cov_list)
        no_tests = sum(1 for m in evaluated if m.status == MutantStatus.NO_TESTS)
        unsafe_local = sum(1 for m in evaluated if m.status == MutantStatus.UNSAFE_LOCAL)
        unsafe_skipped = sum(1 for m in evaluated if m.status == MutantStatus.UNSAFE_SKIPPED)
        invalid = sum(1 for m in evaluated if m.status == MutantStatus.INVALID)
        hook_missed = sum(1 for m in evaluated if m.status == MutantStatus.HOOK_MISSED)
        timeout_count = sum(1 for m in evaluated if m.status == MutantStatus.TIMEOUT)
        skipped_syntax = sum(
            1
            for m in evaluated
            if m.status in (MutantStatus.SKIPPED_SYNTAX, MutantStatus.COMPILE_ERROR)
        )

        # Frozen v2.0 RFC honest score: ONLY KILLED and SURVIVED enter covered_mutation_score.
        covered_valid = killed + survived
        covered_score = round(killed / covered_valid, 4) if covered_valid > 0 else None
        valid_total = killed + survived + no_coverage
        score = round(killed / valid_total, 4) if valid_total > 0 else None

        return MutationSummary(
            total_generated=len(evaluated),
            total_candidates=eff_candidates,
            sampled=sampled,
            killed=killed,
            survived=survived,
            no_coverage=no_coverage,
            no_tests=no_tests,
            unsafe_local=unsafe_local,
            unsafe_skipped=unsafe_skipped,
            invalid=invalid,
            hook_missed=hook_missed,
            timeout_count=timeout_count,
            timeout_killed=0,
            skipped=skipped_equivalent_count + skipped_syntax,
            hook_fallback_count=hook_fallbacks[0],
            mutation_score=score,
            covered_mutation_score=covered_score,
            survived_mutants=survived_list,
            no_coverage_mutants=no_cov_list,
            unsafe_warnings=sorted(unsafe_warnings),
        )
