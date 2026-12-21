"""Concurrent incremental mutation runner with 7-level verdict adjudication & top-15 routing."""

import asyncio
import logging
import re
import threading
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from diffguard.config import DiffGuardConfig
from diffguard.impact.index_store import build_mutant_cache_key
from diffguard.models.mutation import Mutant, MutantStatus, MutationSummary
from diffguard.mutation.generator import GeneratedMutant
from diffguard.sandbox.runner import BaseSandboxRunner, SandboxExecutionOutput
from diffguard.utils import normalize_repo_path

logger = logging.getLogger(__name__)

_MAX_ROUTED_TESTS = 15
_SLOW_TEST_MS_THRESHOLD = 3000
_DEFAULT_TEST_DURATION_MS = 500


_COLLECTION_ERROR_MODULE_RE = re.compile(r"(?m)^ERROR\s+[^\s:]+\.py\b")
_FAILED_TEST_LINE_RE = re.compile(r"(?m)^FAILED\s+")


def _is_collection_error(exec_out: SandboxExecutionOutput) -> bool:
    """Return True when pytest aborted during collection with 0 passed tests."""
    if exec_out.result.passed_count > 0:
        return False
    for fail in exec_out.raw_failures:
        msg = str(fail.get("message", ""))
        tb = str(fail.get("traceback", ""))
        tname = str(fail.get("test_name", ""))
        if (
            "collection failure" in msg.lower()
            or tname == "<collection>"
            or "ImportError while importing test module" in msg
            or "ImportError while importing test module" in tb
            or "ModuleNotFoundError:" in msg
            or "ModuleNotFoundError:" in tb
        ):
            return True
    combined = f"{exec_out.result.stdout_tail}\n{exec_out.result.stderr_tail}"
    if (
        "during collection" in combined
        or "ERROR collecting " in combined
        or "ImportError while importing test module" in combined
        or "ModuleNotFoundError:" in combined
    ):
        return True
    if _COLLECTION_ERROR_MODULE_RE.search(combined) and not _FAILED_TEST_LINE_RE.search(combined):
        return True
    return False


def classify_mutant_outcome(
    exit_code: int,
    *,
    timed_out: bool = False,
    audit_violations: list[dict[str, Any]] | None = None,
    collection_error: bool = False,
    hook_hit: bool = True,
    has_file_override: bool = True,
) -> MutantStatus:
    """Apply the Frozen v2.0 RFC 7-level verdict precedence (first match wins).

    1. `audit_violation.jsonl` non-empty -> `UNSAFE_LOCAL`
    2. Timed out -> `TIMEOUT`
    3. `collection_error` or `exit_code in (2, 3, 4)` -> `INVALID` (never `KILLED`)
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
    if collection_error or exit_code not in (0, 1, 5):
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


def _empty_summary(eff_candidates: int, sampled: bool, skipped_eq: int) -> MutationSummary:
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
        skipped=skipped_eq,
        cached_killed_total=0,
        hook_fallback_count=0,
        truncated=False,
        mutation_score=None,
        covered_mutation_score=None,
        survived_mutants=[],
        no_coverage_mutants=[],
        unsafe_warnings=[],
    )


def _aggregate_summary(
    evaluated: list[Mutant],
    *,
    eff_candidates: int,
    sampled: bool,
    skipped_equivalent_count: int,
    hook_fallbacks: int,
    unsafe_warnings: list[str],
    truncated: bool = False,
    cached_killed_total: int = 0,
) -> MutationSummary:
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
        cached_killed_total=cached_killed_total,
        hook_fallback_count=hook_fallbacks,
        truncated=truncated,
        mutation_score=score,
        covered_mutation_score=covered_score,
        survived_mutants=survived_list,
        no_coverage_mutants=no_cov_list,
        unsafe_warnings=sorted(unsafe_warnings),
    )


def _prepend_priority_tests(
    effective_targets: list[str] | None,
    priority_test_nodeids: list[str] | None,
    max_tests: int = _MAX_ROUTED_TESTS,
) -> list[str] | None:
    """Prepend deduplicated diff-modified test nodeids ahead of routed targets."""
    if not priority_test_nodeids or effective_targets is None:
        return effective_targets
    priority = list(dict.fromkeys(priority_test_nodeids))
    priority_set = set(priority)
    merged = [*priority, *(t for t in effective_targets if t not in priority_set)]
    return merged[:max_tests] if max_tests > 0 else merged


def _lookup_cached_kill(
    item: GeneratedMutant,
    cached_killed_by_key: dict[str, str] | None,
) -> Mutant | None:
    if not cached_killed_by_key:
        return None
    m = item.mutant
    key = build_mutant_cache_key(
        m.file_path,
        m.line_no,
        m.end_line,
        m.operator_name,
        m.original_code,
        m.mutated_code,
    )
    killer = cached_killed_by_key.get(key)
    if killer is None:
        return None
    return m.model_copy(
        update={
            "status": MutantStatus.KILLED,
            "killing_test": killer,
            "duration_ms": 0,
        }
    )


class MutantRunner:
    """并发变异测试执行器：多行并集行级路由 + Top-15 快速排序 + 严格 7 级裁决。"""

    def __init__(self, config: DiffGuardConfig | None = None) -> None:
        self.config = config or DiffGuardConfig()
        self._last_newly_killed: list[Mutant] = []

    def _prepare_mutant(
        self,
        item: GeneratedMutant,
        *,
        is_local_sandbox: bool,
        uncovered_sets: dict[str, set[int]],
        norm_line_routes: dict[str, dict[int, list[str]]],
        test_targets: list[str] | None,
        extra_test_files: dict[str, str] | None,
        test_durations_ms: dict[str, int] | None,
        allow_uncovered_shortcut: bool,
        priority_test_nodeids: list[str] | None = None,
        cached_killed_by_key: dict[str, str] | None = None,
    ) -> tuple[Mutant | None, list[str] | None, str | None]:
        """Run preflight checks and test routing; returns `(short_circuit, targets, warn)`."""
        cached_hit = _lookup_cached_kill(item, cached_killed_by_key)
        if cached_hit is not None:
            return cached_hit, None, None

        m = item.mutant
        norm_fp = normalize_repo_path(m.file_path)
        end_ln = m.end_line if m.end_line and m.end_line >= m.line_no else m.line_no
        line_span = range(m.line_no, end_ln + 1)
        warn_msg: str | None = None

        if is_local_sandbox and item.unsafe_side_effects:
            eff_desc = ", ".join(item.unsafe_side_effects)
            warn_msg = (
                f"{m.file_path}:{m.line_no} ({eff_desc}): high-risk destructive call "
                "in local sandbox mode; consider `--policy=worktree` or "
                "`--skip-unsafe-local`."
            )
            logger.warning("DiffGuard unsafe local mutation warning: %s", warn_msg)
            if self.config.skip_unsafe_local:
                return (
                    m.model_copy(
                        update={
                            "status": MutantStatus.UNSAFE_SKIPPED,
                            "duration_ms": 0,
                            "unsafe_side_effect_reasons": list(item.unsafe_side_effects),
                        }
                    ),
                    None,
                    warn_msg,
                )

        if test_targets is not None and not test_targets and not extra_test_files:
            base_hint = m.kill_hint
            hint = (
                f"No related test ran line {m.line_no}. "
                f"Add a test reaching this path first, then: {base_hint}"
                if base_hint
                else f"No related test ran line {m.line_no}. Add a test reaching this path."
            )
            return (
                m.model_copy(
                    update={
                        "status": MutantStatus.NO_COVERAGE,
                        "duration_ms": 0,
                        "kill_hint": hint,
                    }
                ),
                None,
                warn_msg,
            )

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
            return (
                m.model_copy(
                    update={
                        "status": MutantStatus.NO_COVERAGE,
                        "duration_ms": 0,
                        "kill_hint": hint,
                    }
                ),
                None,
                warn_msg,
            )

        try:
            compile(item.mutated_source, m.file_path, "exec")
        except SyntaxError:
            return m.model_copy(update={"status": MutantStatus.SKIPPED_SYNTAX}), None, warn_msg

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

        effective_targets = _prepend_priority_tests(effective_targets, priority_test_nodeids)
        return None, effective_targets, warn_msg

    def _finalize_mutant(
        self,
        item: GeneratedMutant,
        exec_out: SandboxExecutionOutput,
        effective_targets: list[str] | None,
    ) -> tuple[Mutant, bool, str | None]:
        """Adjudicate sandbox execution into a `Mutant`, returning `(mutant, fallback, warn)`."""
        m = item.mutant
        fallback_used = bool(getattr(exec_out, "hook_fallback_used", False))
        res = exec_out.result
        raw_violations = getattr(exec_out, "audit_violations", None)
        violations = raw_violations if isinstance(raw_violations, list) else []
        hook_hit_val = getattr(exec_out, "hook_hit", True)
        hook_hit = True if not isinstance(hook_hit_val, bool) else hook_hit_val

        verdict = classify_mutant_outcome(
            res.exit_code,
            timed_out=bool(res.timed_out),
            audit_violations=violations,
            collection_error=_is_collection_error(exec_out),
            hook_hit=hook_hit,
            has_file_override=True,
        )

        if verdict == MutantStatus.UNSAFE_LOCAL:
            detail = ", ".join(str(v.get("event", "unknown")) for v in violations[:3])
            warn_msg = (
                f"{m.file_path}:{m.line_no} (audit-ro: {detail}): "
                "blocked filesystem/subprocess write in local zero-copy sandbox."
            )
            return (
                m.model_copy(
                    update={
                        "status": MutantStatus.UNSAFE_LOCAL,
                        "duration_ms": res.duration_ms,
                        "unsafe_side_effect_reasons": [
                            str(v.get("event", "audit")) for v in violations
                        ],
                    }
                ),
                fallback_used,
                warn_msg,
            )
        if verdict == MutantStatus.NO_TESTS:
            no_test_hint = (
                f"No covering test ran line {m.line_no}. "
                f"Add a test reaching this path first, then: {m.kill_hint}"
                if m.kill_hint
                else f"No covering test ran line {m.line_no}."
            )
            return (
                m.model_copy(
                    update={
                        "status": MutantStatus.NO_TESTS,
                        "duration_ms": res.duration_ms,
                        "kill_hint": no_test_hint,
                    }
                ),
                fallback_used,
                None,
            )
        if verdict == MutantStatus.KILLED:
            killing_test = (
                exec_out.raw_failures[0]["test_name"]
                if exec_out.raw_failures
                else (effective_targets[0] if effective_targets else "<pytest>")
            )
            return (
                m.model_copy(
                    update={
                        "status": MutantStatus.KILLED,
                        "killing_test": killing_test,
                        "duration_ms": res.duration_ms,
                    }
                ),
                fallback_used,
                None,
            )
        return (
            m.model_copy(update={"status": verdict, "duration_ms": res.duration_ms}),
            fallback_used,
            None,
        )

    def _build_routing_inputs(
        self,
        selected_tests: list[str] | None,
        extra_test_files: dict[str, str] | None,
        uncovered_lines_by_file: dict[str, list[int]] | None,
        line_to_tests_by_file: dict[str, dict[int, list[str]]] | None,
        allow_line_routing: bool,
    ) -> tuple[list[str] | None, dict[str, set[int]], dict[str, dict[int, list[str]]]]:
        test_targets: list[str] | None
        if selected_tests is None:
            test_targets = None
        else:
            test_targets = list(selected_tests)
            if extra_test_files:
                for extra_path in extra_test_files:
                    if extra_path not in test_targets:
                        test_targets.append(extra_path)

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
        return test_targets, uncovered_sets, norm_line_routes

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
        priority_test_nodeids: list[str] | None = None,
        cached_killed_by_key: dict[str, str] | None = None,
    ) -> MutationSummary:
        """Execute generated mutants concurrently (sync ThreadPool) and aggregate summary."""
        eff_candidates = total_candidates if total_candidates is not None else len(mutants)
        if not mutants:
            return _empty_summary(eff_candidates, sampled, skipped_equivalent_count)

        test_targets, uncovered_sets, norm_line_routes = self._build_routing_inputs(
            selected_tests,
            extra_test_files,
            uncovered_lines_by_file,
            line_to_tests_by_file,
            allow_line_routing,
        )
        is_local_sandbox = bool(getattr(sandbox, "is_local", False))
        state_lock = threading.Lock()
        unsafe_warnings: list[str] = []
        hook_fallbacks = [0]
        cached_killed_count = [0]
        self._last_newly_killed = []
        newly_killed_local: list[Mutant] = []

        def _evaluate_one(item: GeneratedMutant) -> Mutant:
            cached_hit = _lookup_cached_kill(item, cached_killed_by_key)
            if cached_hit is not None:
                with state_lock:
                    cached_killed_count[0] += 1
                return cached_hit

            short_circuit, effective_targets, warn_msg = self._prepare_mutant(
                item,
                is_local_sandbox=is_local_sandbox,
                uncovered_sets=uncovered_sets,
                norm_line_routes=norm_line_routes,
                test_targets=test_targets,
                extra_test_files=extra_test_files,
                test_durations_ms=test_durations_ms,
                allow_uncovered_shortcut=allow_uncovered_shortcut,
                priority_test_nodeids=priority_test_nodeids,
            )
            if warn_msg:
                with state_lock:
                    if warn_msg not in unsafe_warnings:
                        unsafe_warnings.append(warn_msg)
            if short_circuit is not None:
                return short_circuit

            exec_out = sandbox.run_pytest(
                tests=effective_targets,
                extra_files=extra_test_files,
                file_overrides={item.mutant.file_path: item.mutated_source},
                collect_coverage=False,
                fail_fast=True,
                timeout_sec=self.config.sandbox_timeout_sec,
            )
            mutant, fallback_used, final_warn = self._finalize_mutant(
                item, exec_out, effective_targets
            )
            with state_lock:
                if fallback_used:
                    hook_fallbacks[0] += 1
                if final_warn and final_warn not in unsafe_warnings:
                    unsafe_warnings.append(final_warn)
                if mutant.status == MutantStatus.KILLED:
                    newly_killed_local.append(mutant)
            return mutant

        max_workers = max(1, min(self.config.mutation_workers, len(mutants)))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            evaluated = list(pool.map(_evaluate_one, mutants))
        self._last_newly_killed = newly_killed_local

        return _aggregate_summary(
            evaluated,
            eff_candidates=eff_candidates,
            sampled=sampled,
            skipped_equivalent_count=skipped_equivalent_count,
            hook_fallbacks=hook_fallbacks[0],
            unsafe_warnings=unsafe_warnings,
            truncated=False,
            cached_killed_total=cached_killed_count[0],
        )

    async def run_async(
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
        time_budget_sec: float | None = None,
        progress_callback: Callable[[int, int, str], Awaitable[None]] | None = None,
        priority_test_nodeids: list[str] | None = None,
        cached_killed_by_key: dict[str, str] | None = None,
    ) -> MutationSummary:
        """Execute mutants concurrently on the active event loop with budget & progress."""
        eff_candidates = total_candidates if total_candidates is not None else len(mutants)
        if not mutants:
            return _empty_summary(eff_candidates, sampled, skipped_equivalent_count)

        test_targets, uncovered_sets, norm_line_routes = self._build_routing_inputs(
            selected_tests,
            extra_test_files,
            uncovered_lines_by_file,
            line_to_tests_by_file,
            allow_line_routing,
        )
        is_local_sandbox = bool(getattr(sandbox, "is_local", False))
        max_workers = max(1, min(self.config.mutation_workers, len(mutants)))
        sem = asyncio.Semaphore(max_workers)
        deadline = (time.monotonic() + time_budget_sec) if time_budget_sec is not None else None

        unsafe_warnings: list[str] = []
        hook_fallbacks = 0
        cached_killed_count = 0
        self._last_newly_killed = []
        newly_killed_async: list[Mutant] = []
        truncated = False
        evaluated: list[Mutant] = []
        completed = 0
        total = len(mutants)

        async def _eval_one(item: GeneratedMutant) -> Mutant | None:
            nonlocal hook_fallbacks, cached_killed_count, truncated
            cached_hit = _lookup_cached_kill(item, cached_killed_by_key)
            if cached_hit is not None:
                cached_killed_count += 1
                return cached_hit
            async with sem:
                short_circuit, effective_targets, warn_msg = self._prepare_mutant(
                    item,
                    is_local_sandbox=is_local_sandbox,
                    uncovered_sets=uncovered_sets,
                    norm_line_routes=norm_line_routes,
                    test_targets=test_targets,
                    extra_test_files=extra_test_files,
                    test_durations_ms=test_durations_ms,
                    allow_uncovered_shortcut=allow_uncovered_shortcut,
                    priority_test_nodeids=priority_test_nodeids,
                )
                if warn_msg and warn_msg not in unsafe_warnings:
                    unsafe_warnings.append(warn_msg)
                if short_circuit is not None:
                    return short_circuit

                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        truncated = True
                        return None
                    per_timeout = max(1, min(self.config.sandbox_timeout_sec, int(remaining) + 1))
                else:
                    per_timeout = self.config.sandbox_timeout_sec

                exec_out = await sandbox.run_pytest_async(
                    tests=effective_targets,
                    extra_files=extra_test_files,
                    file_overrides={item.mutant.file_path: item.mutated_source},
                    collect_coverage=False,
                    fail_fast=True,
                    timeout_sec=per_timeout,
                )
                mutant, fallback_used, final_warn = self._finalize_mutant(
                    item, exec_out, effective_targets
                )
                if fallback_used:
                    hook_fallbacks += 1
                if final_warn and final_warn not in unsafe_warnings:
                    unsafe_warnings.append(final_warn)
                if mutant.status == MutantStatus.KILLED:
                    newly_killed_async.append(mutant)
                return mutant

        tasks = [asyncio.create_task(_eval_one(item)) for item in mutants]
        try:
            for fut in asyncio.as_completed(tasks):
                result = await fut
                if result is None:
                    continue
                evaluated.append(result)
                completed += 1
                if progress_callback is not None:
                    msg = f"{result.file_path}:{result.line_no} -> {result.status.value}"
                    await progress_callback(completed, total, msg)
                if deadline is not None and time.monotonic() >= deadline:
                    truncated = True
                    for pending in tasks:
                        if not pending.done():
                            pending.cancel()
                    break
        finally:
            await asyncio.gather(*tasks, return_exceptions=True)

        self._last_newly_killed = newly_killed_async

        if len(evaluated) < total and deadline is not None and time.monotonic() >= deadline:
            truncated = True

        return _aggregate_summary(
            evaluated,
            eff_candidates=eff_candidates,
            sampled=sampled,
            skipped_equivalent_count=skipped_equivalent_count,
            hook_fallbacks=hook_fallbacks,
            unsafe_warnings=unsafe_warnings,
            truncated=truncated,
            cached_killed_total=cached_killed_count,
        )
