"""End-to-end deterministic DiffGuard verification pipeline orchestrator."""

import ast
import asyncio
import hashlib
import logging
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

from diffguard.config import DiffGuardConfig
from diffguard.diff_engine.context import DiffContext
from diffguard.diff_engine.deleted_logic import detect_deleted_logic_alerts
from diffguard.impact.call_graph import CallGraphEngine
from diffguard.impact.coverage_map import CoverageMapIndex
from diffguard.impact.index_store import (
    IndexStore,
    file_sha256,
    is_working_tree_clean,
)
from diffguard.impact.selector import ImpactSelector
from diffguard.models.diff import ChangeType
from diffguard.models.execution import FailureCategory, FailureDiagnosis
from diffguard.models.graph import ImpactResult, SelectionReason
from diffguard.models.mutation import Mutant, MutantStatus, MutationSummary
from diffguard.models.pipeline import GateVerdict, RunConfig
from diffguard.mutation.generator import (
    GeneratedMutant,
    MutantGenerator,
    select_stratified_mutants,
)
from diffguard.mutation.runner import MutantRunner, _aggregate_summary
from diffguard.pipeline.gate import GateEvaluator
from diffguard.reporters.markdown import render_markdown_report
from diffguard.sandbox.coverage_parser import (
    IncrementalCoverageResult,
    compute_incremental_coverage,
    get_executable_changed_lines,
)
from diffguard.sandbox.runner import create_sandbox_runner, probe_target_pytest_plugins
from diffguard.utils import normalize_repo_path, resolve_target_python

logger = logging.getLogger(__name__)


_COLD_COV_CONTEXT_MAX_LINES = 1000
_COLD_COV_CONTEXT_MAX_TEST_FUNCS = 60
_COLD_COV_CONTEXT_MAX_PARAM_CASES = 120
_COLD_COV_CONTEXT_MAX_HIST_TESTS = 200
_DISABLE_ENV_VALUES = frozenset({"1", "true", "yes"})


@dataclass
class _FastNodeidAnalysis:
    eligible: bool = False
    nodeids: list[str] = field(default_factory=list)
    test_files: list[str] = field(default_factory=list)
    total_test_funcs: int = 0
    has_unrun_tests: bool = False


def _is_fixture_decorated(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in node.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if isinstance(target, ast.Name) and target.id == "fixture":
            return True
        if isinstance(target, ast.Attribute) and target.attr == "fixture":
            return True
    return False


def _collect_test_func_spans(
    source_text: str,
    norm_path: str,
) -> tuple[list[tuple[int, int, str]], int] | None:
    """Return `([(start_ln, end_ln, nodeid), ...], total_test_funcs)` or None on SyntaxError."""
    try:
        tree = ast.parse(source_text, filename=norm_path)
    except SyntaxError:
        return None
    spans: list[tuple[int, int, str]] = []
    for stmt in tree.body:
        if (
            isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
            and stmt.name.startswith("test_")
            and not _is_fixture_decorated(stmt)
        ):
            start = (
                min(d.lineno for d in stmt.decorator_list) if stmt.decorator_list else stmt.lineno
            )
            end = int(stmt.end_lineno or stmt.lineno)
            spans.append((start, end, f"{norm_path}::{stmt.name}"))
        elif isinstance(stmt, ast.ClassDef):
            for sub in stmt.body:
                if (
                    isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and sub.name.startswith("test_")
                    and not _is_fixture_decorated(sub)
                ):
                    start = (
                        min(d.lineno for d in sub.decorator_list)
                        if sub.decorator_list
                        else sub.lineno
                    )
                    end = int(sub.end_lineno or sub.lineno)
                    spans.append((start, end, f"{norm_path}::{stmt.name}::{sub.name}"))
    return spans, len(spans)


def _fixture_name_alias(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    for dec in node.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        is_fix = (isinstance(target, ast.Name) and target.id == "fixture") or (
            isinstance(target, ast.Attribute) and target.attr == "fixture"
        )
        if is_fix and isinstance(dec, ast.Call):
            for kw in dec.keywords:
                if (
                    kw.arg == "name"
                    and isinstance(kw.value, ast.Constant)
                    and isinstance(kw.value.value, str)
                ):
                    return kw.value.value
    return None


def _extract_safe_added_import_lines(
    source_text: str,
    added_lines: list[int],
) -> tuple[set[int], bool]:
    """Return `(safe_import_lines, ok)` allowing pure added non-wildcard test imports.

    Rejects wildcard imports (`from x import *`), partially added/modified import statements,
    and imports that shadow existing top-level symbols, fixtures, or different import targets.
    """
    added_set = set(added_lines)
    if not added_set:
        return set(), True
    try:
        tree = ast.parse(source_text)
    except SyntaxError:
        return set(), False

    lines = source_text.splitlines()
    non_import_bindings: set[str] = set()
    existing_imports: dict[str, set[tuple[str, str, int, str]]] = {}
    touched_imports: list[ast.Import | ast.ImportFrom] = []

    for stmt in tree.body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            end_ln = int(stmt.end_lineno or stmt.lineno)
            stmt_range = set(range(stmt.lineno, end_ln + 1))
            if stmt_range & added_set:
                touched_imports.append(stmt)
            else:
                for alias in stmt.names:
                    if alias.name == "*":
                        continue
                    if isinstance(stmt, ast.Import):
                        bound = alias.asname or alias.name.split(".", 1)[0]
                        sig = ("import", alias.name, 0, alias.name)
                    else:
                        bound = alias.asname or alias.name
                        sig = ("from", stmt.module or "", stmt.level, alias.name)
                    existing_imports.setdefault(bound, set()).add(sig)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            non_import_bindings.add(stmt.name)
            alias_name = _fixture_name_alias(stmt)
            if alias_name:
                non_import_bindings.add(alias_name)
        elif isinstance(stmt, ast.ClassDef):
            non_import_bindings.add(stmt.name)
        elif isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                for node in ast.walk(tgt):
                    if isinstance(node, ast.Name):
                        non_import_bindings.add(node.id)
        elif isinstance(stmt, (ast.AnnAssign, ast.AugAssign)):
            for node in ast.walk(stmt.target):
                if isinstance(node, ast.Name):
                    non_import_bindings.add(node.id)

    safe_lines: set[int] = set()
    for stmt in touched_imports:
        end_ln = int(stmt.end_lineno or stmt.lineno)
        for ln in range(stmt.lineno, end_ln + 1):
            if 1 <= ln <= len(lines):
                stripped = lines[ln - 1].strip()
                if stripped and not stripped.startswith("#") and ln not in added_set:
                    return set(), False
        for alias in stmt.names:
            if alias.name == "*":
                return set(), False
            if isinstance(stmt, ast.Import):
                bound = alias.asname or alias.name.split(".", 1)[0]
                sig = ("import", alias.name, 0, alias.name)
            else:
                bound = alias.asname or alias.name
                sig = ("from", stmt.module or "", stmt.level, alias.name)
            if bound in non_import_bindings:
                return set(), False
            prev_sigs = existing_imports.get(bound)
            if prev_sigs is not None and sig not in prev_sigs:
                return set(), False
        safe_lines.update(range(stmt.lineno, end_ln + 1))

    return safe_lines, True


def _lines_strictly_inside_spans(
    source_text: str,
    line_nos: list[int],
    spans: list[tuple[int, int, str]],
    allowed_extra_lines: set[int] | None = None,
) -> tuple[bool, set[str]]:
    lines = source_text.splitlines()
    hit_nodeids: set[str] = set()
    for ln in line_nos:
        if not (1 <= ln <= len(lines)):
            return False, set()
        stripped = lines[ln - 1].strip()
        if not stripped or stripped.startswith("#"):
            continue
        if allowed_extra_lines and ln in allowed_extra_lines:
            continue
        matched = [nid for start, end, nid in spans if start <= ln <= end]
        if not matched:
            return False, set()
        hit_nodeids.update(matched)
    return True, hit_nodeids


def _analyze_fast_added_nodeids(
    repo_path: Path,
    ctx: DiffContext,
    base_lookup_ref: str,
) -> _FastNodeidAnalysis:
    """Check if diff qualifies for the exact-nodeid fast path (pure deterministic AST)."""
    if os.environ.get("DIFFGUARD_DISABLE_FAST_PATH", "").strip().lower() in _DISABLE_ENV_VALUES:
        return _FastNodeidAnalysis()
    if ctx.pure_deletion_files:
        return _FastNodeidAnalysis()
    if any(fd.is_critical_config for fd in ctx.file_diffs):
        return _FastNodeidAnalysis()
    if any(not fd.is_test_file and fd.has_module_level_changes for fd in ctx.file_diffs):
        return _FastNodeidAnalysis()
    if not ctx.changed_test_files:
        return _FastNodeidAnalysis()

    test_files: list[str] = []
    nodeids: list[str] = []
    seen_nids: set[str] = set()
    total_funcs = 0

    test_diffs_by_path: dict[str, Any] = {
        normalize_repo_path(fd.file_path): fd for fd in ctx.file_diffs if fd.is_test_file
    }

    for tf in sorted({normalize_repo_path(p) for p in ctx.changed_test_files}):
        if not _is_runnable_test_file(tf):
            return _FastNodeidAnalysis()
        abs_path = repo_path / tf
        fd = test_diffs_by_path.get(tf)
        if fd is None or fd.change_type == ChangeType.DELETED or not abs_path.is_file():
            return _FastNodeidAnalysis()
        if fd.has_module_level_changes:
            return _FastNodeidAnalysis()

        curr_text = abs_path.read_text(encoding="utf-8", errors="replace")
        parsed = _collect_test_func_spans(curr_text, tf)
        if parsed is None:
            return _FastNodeidAnalysis()
        spans, file_total = parsed
        total_funcs += file_total

        if fd.added_lines:
            safe_import_lines, imports_ok = _extract_safe_added_import_lines(
                curr_text, fd.added_lines
            )
            if not imports_ok:
                return _FastNodeidAnalysis()
            ok_add, hit_add = _lines_strictly_inside_spans(
                curr_text,
                fd.added_lines,
                spans,
                allowed_extra_lines=safe_import_lines,
            )
            if not ok_add:
                return _FastNodeidAnalysis()
            for nid in sorted(hit_add):
                if nid not in seen_nids:
                    seen_nids.add(nid)
                    nodeids.append(nid)

        if fd.deleted_lines and fd.change_type != ChangeType.ADDED:
            if not (repo_path / ".git").exists():
                return _FastNodeidAnalysis()
            proc = subprocess.run(
                ["git", "show", f"{base_lookup_ref}:{tf}"],
                cwd=repo_path,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if proc.returncode != 0:
                return _FastNodeidAnalysis()
            old_parsed = _collect_test_func_spans(proc.stdout, tf)
            if old_parsed is None:
                return _FastNodeidAnalysis()
            ok_del, _ = _lines_strictly_inside_spans(proc.stdout, fd.deleted_lines, old_parsed[0])
            if not ok_del:
                return _FastNodeidAnalysis()

        test_files.append(tf)

    if not nodeids:
        return _FastNodeidAnalysis()

    return _FastNodeidAnalysis(
        eligible=True,
        nodeids=nodeids,
        test_files=test_files,
        total_test_funcs=total_funcs,
        has_unrun_tests=total_funcs > len(nodeids),
    )


def _make_fast_run_dir(repo_path: Path) -> Path:
    """Create a writable temp dir outside the repo when possible, else `.diffguard/tmp`."""
    try:
        sys_tmp = Path(tempfile.gettempdir()).resolve()
        if not sys_tmp.is_relative_to(repo_path.resolve()):
            d = sys_tmp / f"diffguard_fast_{uuid.uuid4().hex[:10]}"
            d.mkdir(parents=True, exist_ok=True)
            probe = d / ".write_probe"
            probe.write_text("", encoding="utf-8")
            probe.unlink(missing_ok=True)
            return d
    except OSError:
        pass
    fallback = repo_path.resolve() / ".diffguard" / "tmp" / f"fast_{uuid.uuid4().hex[:10]}"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


async def _run_fast_single_session(
    *,
    repo_path: Path,
    ctx: DiffContext,
    effective_config: DiffGuardConfig,
    fast_analysis: _FastNodeidAnalysis,
    remaining_fn: Callable[[], float | None],
    warm_pool: Any | None,
    progress_callback: Callable[[int, int, str], Awaitable[None]] | None,
) -> dict[str, Any] | None:
    """Run baseline + sys.monitoring + Mutant Schemata in one disposable worker session.

    Returns a dict with results, or `None` to fall back to the standard sandbox path.
    """
    from diffguard.mutation.schemata import build_schemata_plan
    from diffguard.sandbox.warm_worker import run_disposable_worker_once

    target_python = resolve_target_python(
        repo_path, configured_python=effective_config.target_python
    )
    plugins = probe_target_pytest_plugins(target_python)
    if not plugins.get("has_monitoring"):
        return None

    generator = MutantGenerator(include_v15=effective_config.mutation_include_v15)
    all_mutants, skipped_eq = generator.generate_for_diffs(repo_path, ctx.file_diffs)
    total_candidates = len(all_mutants)
    was_sampled = (
        effective_config.max_mutants_per_run > 0
        and total_candidates > effective_config.max_mutants_per_run
    )
    mutants = select_stratified_mutants(all_mutants, effective_config.max_mutants_per_run)
    schemata_plan = build_schemata_plan(repo_path, mutants, test_files=fast_analysis.test_files)

    resolved_root = repo_path.resolve()
    exec_changed_abs: dict[str, list[int]] = {}
    rel_by_abs: dict[str, str] = {}
    for fd in ctx.file_diffs:
        if (
            fd.is_test_file
            or fd.change_type == ChangeType.DELETED
            or not fd.file_path.endswith(".py")
            or not fd.added_lines
        ):
            continue
        rel = normalize_repo_path(fd.file_path)
        abs_p = (resolved_root / rel).resolve()
        exec_lines = get_executable_changed_lines(abs_p, fd.added_lines)
        if exec_lines:
            abs_str = str(abs_p)
            exec_changed_abs[abs_str] = exec_lines
            rel_by_abs[abs_str] = rel

    rem_before = remaining_fn()
    if rem_before is not None and rem_before <= 0:
        return {
            "truncated": True,
            "truncation_reason": (
                "TIME_BUDGET_TRUNCATED: time budget expired before fast-path execution could run."
            ),
            "baseline_passed": False,
            "suspected_bugs": [],
            "executed_tests_count": 0,
            "inc_cov": IncrementalCoverageResult(line_coverage=None, branch_coverage=None),
            "mutation_summary": None,
            "hook_fallback_count": 0,
        }

    run_dir = _make_fast_run_dir(repo_path)
    try:
        cache_dir = run_dir / "pytest_cache"
        run_tmp = run_dir / "tmp"
        cache_dir.mkdir(parents=True, exist_ok=True)
        run_tmp.mkdir(parents=True, exist_ok=True)

        pytest_args: list[str] = [
            "-o",
            f"cache_dir={cache_dir}",
            "-W",
            "ignore::pytest.PytestDeprecationWarning",
            "--tb=no",
            "-q",
        ]
        if plugins.get("pytest_randomly"):
            pytest_args.append("--randomly-dont-reorganize")
        if plugins.get("pytest_cov"):
            pytest_args.append("--no-cov")
        pytest_args.extend(fast_analysis.nodeids)

        py_paths: list[str] = []
        if (resolved_root / "src").is_dir():
            py_paths.append(str(resolved_root / "src"))
        py_paths.append(str(resolved_root))

        mutant_meta = [
            {
                "index": entry.index,
                "file_abs": entry.target_abs,
                "line_span": entry.line_span,
            }
            for entry in schemata_plan.entries
        ]
        worker_timeout = (
            min(float(effective_config.sandbox_timeout_sec), max(0.05, rem_before))
            if rem_before is not None
            else float(effective_config.sandbox_timeout_sec)
        )
        batch_budget = (
            max(0.05, worker_timeout * 0.85) if (rem_before is not None and mutant_meta) else None
        )

        payload: dict[str, Any] = {
            "cwd": str(resolved_root),
            "pythonpath": py_paths,
            "run_tmp": str(run_tmp),
            "pytest_args": pytest_args,
            "file_overrides": schemata_plan.file_overrides,
            "target_lines_by_file": exec_changed_abs,
            "line_maps_by_file": schemata_plan.line_maps_by_abs,
            "exec_changed_by_file": exec_changed_abs,
            "mutant_meta": mutant_meta,
            "batch_budget_sec": batch_budget,
        }

        if warm_pool is not None:
            raw_res, timed_out = await warm_pool.execute_task(
                target_python, payload, worker_timeout, replenish=True
            )
        else:
            raw_res, timed_out = await asyncio.to_thread(
                run_disposable_worker_once, target_python, payload, worker_timeout
            )
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)

    if raw_res is None:
        if timed_out:
            rem_after = remaining_fn()
            if rem_after is not None and rem_after <= 0.1:
                return {
                    "truncated": True,
                    "truncation_reason": (
                        "TIME_BUDGET_TRUNCATED: fast-path worker exceeded remaining time budget."
                    ),
                    "baseline_passed": False,
                    "suspected_bugs": [],
                    "executed_tests_count": 0,
                    "inc_cov": IncrementalCoverageResult(line_coverage=None, branch_coverage=None),
                    "mutation_summary": None,
                    "hook_fallback_count": 0,
                }
            # Batch watchdog timed out before returning: fall back to independent processes.
            return None
        return None

    pytest_rc = int(raw_res.get("pytest_exit_code", 2))
    if pytest_rc not in (0, 1, 5):
        return None

    # Compute incremental line coverage from sys.monitoring hits (branch_coverage honestly None).
    raw_hits = raw_res.get("hit_lines_by_file") or {}
    total_exec = 0
    total_cov = 0
    uncov_by_file: dict[str, list[int]] = {}
    cov_by_file: dict[str, list[int]] = {}
    for abs_str, exec_lines in exec_changed_abs.items():
        rel = rel_by_abs[abs_str]
        hit_set = {int(x) for x in (raw_hits.get(abs_str) or ())}
        present = sorted(ln for ln in exec_lines if ln in hit_set)
        missing = sorted(ln for ln in exec_lines if ln not in hit_set)
        total_exec += len(exec_lines)
        total_cov += len(present)
        if present:
            cov_by_file[rel] = present
        if missing:
            uncov_by_file[rel] = missing

    inc_cov = IncrementalCoverageResult(
        line_coverage=(round(total_cov / total_exec, 4) if total_exec > 0 else None),
        branch_coverage=None,
        total_executable_changed_lines=total_exec,
        covered_changed_lines=total_cov,
        uncovered_lines_by_file=uncov_by_file,
        covered_lines_by_file=cov_by_file,
    )

    baseline_passed = bool(raw_res.get("baseline_passed", False))
    executed_tests_count = max(
        int(raw_res.get("executed_tests_count", 0)),
        len(fast_analysis.nodeids),
    )
    suspected_bugs: list[FailureDiagnosis] = []
    if not baseline_passed and int(raw_res.get("baseline_exit_code", 1)) != 5:
        for fail in raw_res.get("baseline_failures") or ():
            suspected_bugs.append(
                FailureDiagnosis(
                    category=FailureCategory.ASSERTION_MISMATCH,
                    failed_test_name=str(fail.get("test_name", "<baseline>")),
                    error_summary=str(fail.get("message", "Baseline test failed")),
                    traceback_tail=str(fail.get("traceback", ""))[-1500:],
                    repairable=False,
                    suspected_source_bug=True,
                    reason="Existing regression test failed on PR changes.",
                )
            )

    evaluated_mutants: list[Mutant] = []
    fallback_queue: list[GeneratedMutant] = list(schemata_plan.fallback_mutants)
    abort_reason = raw_res.get("schemata_abort_reason")
    mut_by_idx = {entry.index: entry.generated for entry in schemata_plan.entries}
    seen_indices: set[int] = set()

    if abort_reason is not None or not baseline_passed:
        if baseline_passed:
            fallback_queue.extend(entry.generated for entry in schemata_plan.entries)
        else:
            # Skip all fallback mutation runs when baseline already failed.
            fallback_queue = []
    else:
        for mr in raw_res.get("mutant_results") or ():
            m_idx = int(mr["index"])
            gm = mut_by_idx.get(m_idx)
            if gm is None:
                continue
            seen_indices.add(m_idx)
            st = str(mr.get("status", "unevaluated"))
            if st == "unevaluated":
                fallback_queue.append(gm)
                continue
            m = gm.mutant
            if st == "no_coverage":
                hint = (
                    f"No test executed line {m.line_no}. "
                    f"Add a test reaching this path first, then: {m.kill_hint}"
                    if m.kill_hint
                    else f"No test executed line {m.line_no}."
                )
                evaluated_mutants.append(
                    m.model_copy(
                        update={
                            "status": MutantStatus.NO_COVERAGE,
                            "duration_ms": 0,
                            "kill_hint": hint,
                        }
                    )
                )
            elif st == "killed":
                evaluated_mutants.append(
                    m.model_copy(
                        update={
                            "status": MutantStatus.KILLED,
                            "killing_test": mr.get("killing_test"),
                            "duration_ms": int(mr.get("duration_ms", 0)),
                        }
                    )
                )
            elif st == "hook_missed":
                evaluated_mutants.append(
                    m.model_copy(
                        update={
                            "status": MutantStatus.HOOK_MISSED,
                            "duration_ms": int(mr.get("duration_ms", 0)),
                        }
                    )
                )
            else:
                evaluated_mutants.append(
                    m.model_copy(
                        update={
                            "status": MutantStatus.SURVIVED,
                            "duration_ms": int(mr.get("duration_ms", 0)),
                        }
                    )
                )
        for entry in schemata_plan.entries:
            if entry.index not in seen_indices:
                fallback_queue.append(entry.generated)

    truncated = False
    truncation_reason: str | None = None
    hook_fallback_count = 0
    unsafe_warnings: list[str] = []

    if fallback_queue:
        rem_fb = remaining_fn()
        if rem_fb is not None and rem_fb <= 0:
            truncated = True
            truncation_reason = (
                "TIME_BUDGET_TRUNCATED: time budget expired before fallback mutants could run."
            )
        else:
            mutant_runner = MutantRunner(config=effective_config)
            with create_sandbox_runner(repo_path, effective_config) as sandbox:
                fb_summary = await mutant_runner.run_async(
                    mutants=fallback_queue,
                    sandbox=sandbox,
                    selected_tests=fast_analysis.nodeids,
                    skipped_equivalent_count=0,
                    total_candidates=len(fallback_queue),
                    sampled=False,
                    uncovered_lines_by_file=inc_cov.uncovered_lines_by_file,
                    line_to_tests_by_file={},
                    time_budget_sec=rem_fb,
                    progress_callback=progress_callback,
                    priority_test_nodeids=fast_analysis.nodeids,
                )
                hook_fallback_count = max(
                    int(getattr(sandbox, "hook_fallback_count", 0) or 0),
                    fb_summary.hook_fallback_count,
                )
                unsafe_warnings.extend(fb_summary.unsafe_warnings)
                if fb_summary.truncated:
                    truncated = True
                # Reconstruct full Mutant list from runner's last evaluation.
                # Runner summary stores only survived/no_coverage lists, so read `_last_evaluated`.
                fb_eval = getattr(mutant_runner, "_last_evaluated", None)
                if isinstance(fb_eval, list):
                    evaluated_mutants.extend(fb_eval)
                else:
                    # Fallback safety if mocked in tests
                    return {
                        "truncated": truncated,
                        "truncation_reason": truncation_reason,
                        "baseline_passed": baseline_passed,
                        "suspected_bugs": suspected_bugs,
                        "executed_tests_count": executed_tests_count,
                        "inc_cov": inc_cov,
                        "mutation_summary": fb_summary,
                        "hook_fallback_count": hook_fallback_count,
                    }

    mutation_summary: MutationSummary | None = None
    if mutants and baseline_passed:
        mutation_summary = _aggregate_summary(
            evaluated_mutants,
            eff_candidates=total_candidates,
            sampled=was_sampled,
            skipped_equivalent_count=skipped_eq,
            hook_fallbacks=hook_fallback_count,
            unsafe_warnings=unsafe_warnings,
            truncated=truncated,
            cached_killed_total=0,
        )

    return {
        "truncated": truncated,
        "truncation_reason": truncation_reason,
        "baseline_passed": baseline_passed,
        "suspected_bugs": suspected_bugs,
        "executed_tests_count": executed_tests_count,
        "inc_cov": inc_cov,
        "mutation_summary": mutation_summary,
        "hook_fallback_count": hook_fallback_count,
    }


def _is_runnable_test_file(rel_path: str) -> bool:
    """Return True iff `rel_path` is a runnable pytest module (`test_*.py` / `*_test.py`)."""
    name = Path(normalize_repo_path(rel_path)).name
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _extract_diff_test_nodeids(repo_path: Path, ctx: DiffContext) -> list[str]:
    """Extract deduplicated added/modified test function/method nodeids from `ctx`."""
    nodeids: list[str] = []
    seen: set[str] = set()
    for fd in ctx.file_diffs:
        if (
            not fd.is_test_file
            or fd.change_type == ChangeType.DELETED
            or not fd.added_lines
            or not _is_runnable_test_file(fd.file_path)
        ):
            continue
        norm_path = normalize_repo_path(fd.file_path)
        abs_path = repo_path / norm_path
        if not abs_path.is_file():
            continue
        try:
            tree = ast.parse(
                abs_path.read_text(encoding="utf-8", errors="replace"),
                filename=norm_path,
            )
        except (OSError, SyntaxError):
            continue

        added_set = set(fd.added_lines)

        def _overlaps(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
            start = (
                min(d.lineno for d in node.decorator_list) if node.decorator_list else node.lineno
            )
            end = node.end_lineno or node.lineno
            return any(start <= ln <= end for ln in added_set)

        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name.startswith(
                "test_"
            ):
                if _overlaps(stmt):
                    nid = f"{norm_path}::{stmt.name}"
                    if nid not in seen:
                        seen.add(nid)
                        nodeids.append(nid)
            elif isinstance(stmt, ast.ClassDef):
                for sub in stmt.body:
                    if (
                        isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and sub.name.startswith("test_")
                        and _overlaps(sub)
                    ):
                        nid = f"{norm_path}::{stmt.name}::{sub.name}"
                        if nid not in seen:
                            seen.add(nid)
                            nodeids.append(nid)
    return nodeids


def _count_parametrize_cases_on_func(node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    total = 0
    for dec in node.decorator_list:
        if not isinstance(dec, ast.Call):
            continue
        func_name = ""
        if isinstance(dec.func, ast.Attribute):
            func_name = dec.func.attr
        elif isinstance(dec.func, ast.Name):
            func_name = dec.func.id
        if func_name != "parametrize":
            continue
        argvals: ast.expr | None = None
        if len(dec.args) >= 2:
            argvals = dec.args[1]
        else:
            for kw in dec.keywords:
                if kw.arg == "argvalues":
                    argvals = kw.value
                    break
        if isinstance(argvals, (ast.List, ast.Tuple, ast.Set)):
            total += len(argvals.elts)
        else:
            total += 10
    return total


def _estimate_test_targets_scale(
    repo_path: Path,
    whole_file_targets: list[str],
    index_store: IndexStore,
) -> tuple[int, int, int, int]:
    """Return `(total_lines, test_func_count, parametrize_cases_est, historical_test_count)`."""
    total_lines = 0
    test_func_count = 0
    parametrize_cases = 0
    for rel in whole_file_targets:
        norm = normalize_repo_path(rel)
        abs_path = repo_path / norm
        if not abs_path.is_file():
            continue
        try:
            text = abs_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        total_lines += len(text.splitlines())
        try:
            tree = ast.parse(text, filename=norm)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
                "test_"
            ):
                test_func_count += 1
                parametrize_cases += _count_parametrize_cases_on_func(node)
    historical_count = index_store.count_test_metrics_for_files(whole_file_targets)
    return total_lines, test_func_count, parametrize_cases, historical_count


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
        deadline: float | None = None,
        warm_pool: Any | None = None,
    ) -> GateVerdict:
        if deadline is None and run_config.time_budget_sec is not None:
            deadline = time.monotonic() + run_config.time_budget_sec

        def _remaining() -> float | None:
            return (deadline - time.monotonic()) if deadline is not None else None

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
        evaluator = GateEvaluator(config=effective_config)

        # Fail closed honestly if entry budget already expired before CallGraph / RTS / pytest.
        rem_entry = _remaining()
        if rem_entry is not None and rem_entry <= 0:
            trunc_reason = (
                "TIME_BUDGET_TRUNCATED: time budget expired before baseline tests "
                "and mutation testing could run."
            )
            empty_impact = ImpactResult(
                selected_tests=[],
                selection_reasons=[],
                total_tests_in_repo=0,
                fallback_full_run=False,
                fallback_reason=trunc_reason,
                recall_confidence="ON_DEMAND_LOCAL"
                if run_config.on_demand_coverage
                else "LOW_STATIC_ONLY",
                reduction_ratio=0.0,
            )
            gate_status, gate_reasons = evaluator.evaluate(
                baseline_passed=True,
                incremental_line_coverage=None,
                incremental_branch_coverage=None,
                mutation_summary=None,
                suspected_bugs=[],
                changed_files=changed_source_files,
                untracked_non_py_files=untracked_non_py_files,
                executed_tests_count=0,
                recall_confidence=empty_impact.recall_confidence,
                truncated=True,
                truncation_reason=trunc_reason,
            )
            verdict = GateVerdict(
                run_id=run_id,
                status=gate_status,
                impact=empty_impact,
                baseline_passed=False,
                recall_confidence=empty_impact.recall_confidence,
                truncated=True,
                incremental_line_coverage=None,
                incremental_branch_coverage=None,
                untracked_non_py_files=untracked_non_py_files,
                cached_killed_total=0,
                summary_reasons=gate_reasons,
            )
            if run_config.report_out_path is not None:
                md = render_markdown_report(verdict)
                run_config.report_out_path.parent.mkdir(parents=True, exist_ok=True)
                run_config.report_out_path.write_text(md, encoding="utf-8")
            return verdict

        # 2. Fast exact-nodeid path & CallGraph cold-build bypass
        base_lookup_ref = (
            "HEAD"
            if (ctx.working_tree or ctx.staged) and ctx.base_ref in ("", "HEAD~1")
            else (ctx.base_ref or "HEAD")
        )
        has_structural_fallback = any(fd.is_critical_config for fd in file_diffs) or any(
            not fd.is_test_file and fd.has_module_level_changes for fd in file_diffs
        )
        fast_analysis = (
            _analyze_fast_added_nodeids(repo_path, ctx, base_lookup_ref)
            if (run_config.on_demand_coverage and not run_config.static_only)
            else _FastNodeidAnalysis()
        )
        if fast_analysis.eligible:
            unrun_count = max(0, fast_analysis.total_test_funcs - len(fast_analysis.nodeids))
            unrun_note: str | None = (
                f"Executed {len(fast_analysis.nodeids)} added/modified test node(s) in "
                f"{', '.join(fast_analysis.test_files)}; skipped {unrun_count} unmodified "
                "test function(s) in the target file(s) and full-repo regression suite."
                if fast_analysis.has_unrun_tests
                else None
            )
            fast_scope_reason: str | None = unrun_note
            fast_res = await _run_fast_single_session(
                repo_path=repo_path,
                ctx=ctx,
                effective_config=effective_config,
                fast_analysis=fast_analysis,
                remaining_fn=_remaining,
                warm_pool=warm_pool,
                progress_callback=progress_callback,
            )
            if fast_res is not None:
                total_t = max(fast_analysis.total_test_funcs, len(fast_analysis.nodeids))
                red_ratio = (
                    max(0.0, min(1.0, 1.0 - (len(fast_analysis.nodeids) / total_t)))
                    if total_t > 0
                    else 0.0
                )
                fast_impact = ImpactResult(
                    selected_tests=list(fast_analysis.nodeids),
                    selection_reasons=[
                        SelectionReason(
                            test_node_id=nid,
                            source="fast_added_nodeid",
                            matched_symbol=nid.split("::", 1)[0],
                            hop_distance=0,
                        )
                        for nid in fast_analysis.nodeids
                    ],
                    total_tests_in_repo=total_t,
                    fallback_full_run=False,
                    fallback_reason=fast_scope_reason,
                    recall_confidence="ON_DEMAND_LOCAL",
                    reduction_ratio=round(red_ratio, 4),
                )
                fast_inc_cov: IncrementalCoverageResult = fast_res["inc_cov"]
                fast_mut_summary: MutationSummary | None = fast_res["mutation_summary"]
                fast_bugs: list[FailureDiagnosis] = fast_res["suspected_bugs"]
                fast_truncated = bool(fast_res["truncated"])
                fast_status, fast_reasons = evaluator.evaluate(
                    baseline_passed=(
                        True
                        if (fast_truncated and not fast_bugs)
                        else bool(fast_res["baseline_passed"])
                    ),
                    incremental_line_coverage=fast_inc_cov.line_coverage,
                    incremental_branch_coverage=fast_inc_cov.branch_coverage,
                    mutation_summary=fast_mut_summary,
                    suspected_bugs=fast_bugs,
                    changed_files=changed_source_files,
                    untracked_non_py_files=untracked_non_py_files,
                    executed_tests_count=int(fast_res["executed_tests_count"]),
                    recall_confidence="ON_DEMAND_LOCAL",
                    truncated=fast_truncated,
                    truncation_reason=fast_res["truncation_reason"],
                    fast_scope_reason=fast_scope_reason,
                )
                fast_repair_context: str | None = None
                if not bool(fast_res["baseline_passed"]) and fast_bugs:
                    from diffguard.sandbox.error_context import build_repair_context

                    fast_repair_context = build_repair_context(
                        repo_path,
                        fast_bugs,
                        changed_source_files=changed_source_files,
                        src_dir=ctx.src_dir,
                    )
                fast_verdict = GateVerdict(
                    run_id=run_id,
                    status=fast_status,
                    impact=fast_impact,
                    baseline_passed=bool(fast_res["baseline_passed"]),
                    recall_confidence="ON_DEMAND_LOCAL",
                    execution_scope="FAST_ADDED_NODEIDS",
                    unrun_scope_note=unrun_note,
                    truncated=fast_truncated,
                    incremental_line_coverage=fast_inc_cov.line_coverage,
                    incremental_branch_coverage=fast_inc_cov.branch_coverage,
                    uncovered_lines_by_file=fast_inc_cov.uncovered_lines_by_file,
                    untracked_non_py_files=untracked_non_py_files,
                    deleted_logic_alerts=detect_deleted_logic_alerts(repo_path, ctx),
                    cov_context_used=False,
                    cached_killed_total=0,
                    hook_fallback_count=int(fast_res["hook_fallback_count"]),
                    mutation_summary=fast_mut_summary,
                    suspected_bugs=fast_bugs,
                    summary_reasons=fast_reasons,
                    repair_context=fast_repair_context,
                )
                if run_config.report_out_path is not None:
                    md = render_markdown_report(fast_verdict)
                    run_config.report_out_path.parent.mkdir(parents=True, exist_ok=True)
                    run_config.report_out_path.write_text(md, encoding="utf-8")
                return fast_verdict

        # SQLite CallGraph + Content-Addressed IndexStore + Hybrid RTS
        index_store = IndexStore(repo_path)
        clean_tree = not ctx.working_tree and not ctx.staged and is_working_tree_clean(repo_path)
        stale_test_files = index_store.detect_changed_test_files(changed_test_files)

        cov_cache = CoverageMapIndex.default_cache_path(repo_path)
        coverage_index = CoverageMapIndex.load(cov_cache) if cov_cache.is_file() else None

        runnable_changed_only = sorted(
            {
                norm
                for tf in changed_test_files
                if _is_runnable_test_file(norm := normalize_repo_path(tf))
                and (repo_path / norm).is_file()
            }
        )
        bypass_call_graph = bool(
            run_config.on_demand_coverage
            and not run_config.static_only
            and not has_structural_fallback
            and not ctx.pure_deletion_files
            and coverage_index is None
            and runnable_changed_only
        )
        fast_scope_reason_fallback: str | None = None
        unrun_note_fallback: str | None = None

        if bypass_call_graph:
            call_graph: CallGraphEngine | None = None
            od_targets = (
                list(fast_analysis.nodeids) if fast_analysis.eligible else runnable_changed_only
            )
            exec_scope_label = "FAST_ADDED_NODEIDS" if fast_analysis.eligible else "ON_DEMAND_LOCAL"
            if fast_analysis.eligible and fast_analysis.has_unrun_tests:
                unrun_cnt = max(0, fast_analysis.total_test_funcs - len(fast_analysis.nodeids))
                unrun_note_fallback = (
                    f"Executed {len(fast_analysis.nodeids)} added/modified test node(s) in "
                    f"{', '.join(fast_analysis.test_files)}; skipped {unrun_cnt} unmodified "
                    "test function(s) in the target file(s) and full-repo regression suite."
                )
                fast_scope_reason_fallback = unrun_note_fallback
            impact = ImpactResult(
                selected_tests=od_targets,
                selection_reasons=[
                    SelectionReason(
                        test_node_id=t,
                        source="fast_added_nodeid"
                        if fast_analysis.eligible
                        else "direct_test_diff",
                        matched_symbol=t.split("::", 1)[0],
                        hop_distance=0,
                    )
                    for t in od_targets
                ],
                total_tests_in_repo=max(fast_analysis.total_test_funcs, len(od_targets)),
                fallback_full_run=False,
                fallback_reason=fast_scope_reason_fallback,
                recall_confidence="ON_DEMAND_LOCAL",
                reduction_ratio=0.0,
            )
            structural_fallback_reason: str | None = None
            scope_degradation_reason: str | None = None
            has_cached_source_cov = False
        else:
            source_diff_hash = _compute_source_diff_hash(repo_path, ctx)
            call_graph = CallGraphEngine.load_or_build(repo_path, source_diff_hash=source_diff_hash)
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
            structural_fallback_reason = (
                impact.fallback_reason
                if (impact.fallback_full_run and has_structural_fallback)
                else None
            )
            scope_degradation_reason = None
            has_cached_source_cov = False
            exec_scope_label = "FULL" if impact.fallback_full_run else "ON_DEMAND_LOCAL"

        has_source_py_changes = any(
            not fd.is_test_file
            and fd.change_type != ChangeType.DELETED
            and fd.file_path.endswith(".py")
            for fd in file_diffs
        )
        if (
            not bypass_call_graph
            and call_graph is not None
            and run_config.on_demand_coverage
            and (impact.fallback_full_run or coverage_index is None)
        ):
            od_targets, od_reasons, has_cached_source_cov = _select_on_demand_targets(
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
                if structural_fallback_reason:
                    scope_degradation_reason = (
                        "Local on-demand mode skipped full-suite fallback despite: "
                        f"{structural_fallback_reason}"
                    )
                impact = ImpactResult(
                    selected_tests=od_targets,
                    selection_reasons=od_reasons,
                    total_tests_in_repo=total_t,
                    fallback_full_run=False,
                    fallback_reason=scope_degradation_reason,
                    recall_confidence="ON_DEMAND_LOCAL",
                    reduction_ratio=round(red_ratio, 4),
                )
                exec_scope_label = "ON_DEMAND_LOCAL"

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
        verdict_baseline_passed = True
        cov_context_used: bool | None = None
        cached_killed_total = 0
        deleted_logic_alerts = detect_deleted_logic_alerts(repo_path, ctx)
        executed_tests_count = 0
        hook_fallback_count = 0
        truncated = False
        truncation_reason: str | None = None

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
                rem_refresh = _remaining()
                if rem_refresh is not None and rem_refresh <= 0:
                    truncated = True
                    truncation_reason = (
                        "TIME_BUDGET_TRUNCATED: time budget expired before refreshing test "
                        "coverage."
                    )
                else:
                    refresh_timeout = (
                        min(
                            float(effective_config.sandbox_timeout_sec),
                            max(0.05, rem_refresh * 0.5),
                        )
                        if rem_refresh is not None
                        else None
                    )
                    try:
                        test_cov_out = await sandbox.run_pytest_async(
                            tests=refresh_test_files,
                            collect_coverage=True,
                            cov_target=effective_config.src_dir,
                            timeout_sec=refresh_timeout,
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
            inc_cov = IncrementalCoverageResult(line_coverage=None, branch_coverage=None)
            if truncated:
                pass
            elif impact.fallback_full_run or impact.selected_tests:
                rem_baseline = _remaining()
                if rem_baseline is not None and rem_baseline <= 0:
                    truncated = True
                    truncation_reason = (
                        "TIME_BUDGET_TRUNCATED: time budget expired before baseline tests "
                        "could run."
                    )
                else:
                    use_cov_context = True
                    cov_timeout: float | None = None
                    if impact.recall_confidence == "ON_DEMAND_LOCAL" and baseline_targets:
                        whole_file_targets = [t for t in baseline_targets if "::" not in t]
                        warm_source_cov = has_cached_source_cov
                        if not warm_source_cov:
                            warm_source_cov = any(
                                bool(index_store.lookup_file_coverage(fd, base_ref=base_lookup_ref))
                                for fd in file_diffs
                                if not fd.is_test_file
                                and fd.change_type != ChangeType.DELETED
                                and fd.file_path.endswith(".py")
                            )
                        cold_large_target = False
                        if whole_file_targets and not warm_source_cov:
                            total_lines, test_funcs, param_cases, hist_tests = (
                                _estimate_test_targets_scale(
                                    repo_path, whole_file_targets, index_store
                                )
                            )
                            cold_large_target = (
                                total_lines >= _COLD_COV_CONTEXT_MAX_LINES
                                or test_funcs >= _COLD_COV_CONTEXT_MAX_TEST_FUNCS
                                or param_cases >= _COLD_COV_CONTEXT_MAX_PARAM_CASES
                                or hist_tests >= _COLD_COV_CONTEXT_MAX_HIST_TESTS
                            )
                        if (
                            len(whole_file_targets) >= 2
                            or (rem_baseline is not None and rem_baseline < 18.0)
                            or warm_source_cov
                            or cold_large_target
                        ):
                            use_cov_context = False
                    if rem_baseline is not None:
                        ratio = 0.55 if use_cov_context else 0.7
                        cov_timeout = min(
                            float(effective_config.sandbox_timeout_sec),
                            max(0.05, rem_baseline * ratio),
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
                        and (deadline is None or (deadline - time.monotonic()) > 1.0)
                    ):
                        use_cov_context = False
                        retry_timeout: float | None = None
                        if deadline is not None:
                            retry_rem = deadline - time.monotonic()
                            retry_timeout = min(
                                float(effective_config.sandbox_timeout_sec),
                                max(0.05, retry_rem * 0.7),
                            )
                        baseline_out = await sandbox.run_pytest_async(
                            tests=baseline_targets,
                            collect_coverage=True,
                            cov_target=effective_config.src_dir,
                            cov_context=False,
                            timeout_sec=retry_timeout,
                        )
                    cov_context_used = bool(use_cov_context)
                    budget_expired_in_baseline = bool(
                        baseline_out.result.timed_out
                        and deadline is not None
                        and (
                            (
                                cov_timeout is not None
                                and cov_timeout < float(effective_config.sandbox_timeout_sec)
                            )
                            or time.monotonic() >= deadline
                        )
                    )
                    if budget_expired_in_baseline:
                        truncated = True
                        verdict_baseline_passed = False
                        truncation_reason = (
                            "TIME_BUDGET_TRUNCATED: baseline test execution exceeded remaining "
                            "time budget before completing."
                        )
                    else:
                        if baseline_out.test_durations_ms:
                            index_store.upsert_test_durations_ms(baseline_out.test_durations_ms)
                        executed_tests_count = max(
                            baseline_out.result.passed_count + baseline_out.result.failed_count,
                            len(baseline_targets) if baseline_targets else 0,
                        )
                        if (
                            baseline_out.result.exit_code != 0
                            and baseline_out.result.exit_code != 5
                        ):
                            baseline_passed = False
                            verdict_baseline_passed = False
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
                                        head_proc.stdout.strip()
                                        if head_proc.returncode == 0
                                        else None
                                    )
                                if use_cov_context:
                                    is_clean_baseline = bool(
                                        clean_tree and baseline_targets is None and baseline_passed
                                    )
                                    index_store.update_from_coverage_file(
                                        cov_file=baseline_out.coverage_data_path,
                                        updated_test_files=(
                                            stale_test_files if baseline_passed else None
                                        ),
                                        dirty_source_files=(
                                            [] if clean_tree else changed_source_files
                                        ),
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
                                    and call_graph is not None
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
                inc_cov = compute_incremental_coverage(
                    cov_file=repo_path / ".diffguard" / "__missing__.cov",
                    repo_root=repo_path,
                    file_diffs=file_diffs,
                )

            # 4. Diff-Level Byte-Offset AST Mutation Testing (with Stratified Sampling & Budget)
            rem_before_mut = _remaining()
            if not truncated and rem_before_mut is not None and rem_before_mut <= 0:
                truncated = True
                truncation_reason = (
                    "TIME_BUDGET_TRUNCATED: time budget expired before mutation testing could run."
                )

            if not truncated and baseline_passed:
                generator = MutantGenerator(include_v15=effective_config.mutation_include_v15)
                all_mutants, skipped_eq = generator.generate_for_diffs(repo_path, file_diffs)
                total_candidates = len(all_mutants)
                was_sampled = (
                    effective_config.max_mutants_per_run > 0
                    and total_candidates > effective_config.max_mutants_per_run
                )
                mutants = select_stratified_mutants(
                    all_mutants, effective_config.max_mutants_per_run
                )
                mutant_runner = MutantRunner(config=effective_config)

                if mutants:
                    eff_line_routes: dict[str, dict[int, list[str]]] = {
                        fp: {int(ln): list(tids) for ln, tids in lm.items()}
                        for fp, lm in inc_cov.line_to_tests_by_file.items()
                    }
                    # Historical IndexStore routes are ONLY used for test prioritization on lines
                    # already observed executed in the current run — never to backfill coverage or
                    # override current-run `uncovered_lines_by_file` / `NO_COVERAGE`.
                    for fd in file_diffs:
                        if fd.is_test_file or fd.change_type == ChangeType.DELETED:
                            continue
                        norm_fp = normalize_repo_path(fd.file_path)
                        curr_uncov = set(inc_cov.uncovered_lines_by_file.get(norm_fp, ()))
                        cached_routes = index_store.lookup_file_coverage(
                            fd, base_ref=base_lookup_ref
                        )
                        if cached_routes:
                            merged_fp = eff_line_routes.setdefault(fd.file_path, {})
                            for ln, tids in cached_routes.items():
                                ln_int = int(ln)
                                if ln_int in curr_uncov:
                                    continue
                                existing_tids = merged_fp.setdefault(ln_int, [])
                                for tid in tids:
                                    if tid not in existing_tids:
                                        existing_tids.append(tid)
                    stored_durations = index_store.get_test_durations_ms()
                    priority_test_nodeids = _extract_diff_test_nodeids(repo_path, ctx)

                    remaining_budget = _remaining()
                    if remaining_budget is not None and remaining_budget <= 0:
                        truncated = True
                        truncation_reason = (
                            "TIME_BUDGET_TRUNCATED: time budget expired before mutation testing "
                            "could run."
                        )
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
                            priority_test_nodeids=priority_test_nodeids,
                        )
                        if mutation_summary.truncated:
                            truncated = True
                        cached_killed_total = 0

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
            scope_degradation_reason=scope_degradation_reason,
            truncation_reason=truncation_reason,
            fast_scope_reason=fast_scope_reason_fallback,
        )

        repair_context: str | None = None
        if not baseline_passed and suspected_bugs:
            from diffguard.sandbox.error_context import build_repair_context

            repair_context = build_repair_context(
                repo_path,
                suspected_bugs,
                changed_source_files=changed_source_files,
                src_dir=ctx.src_dir,
            )
        verdict = GateVerdict(
            run_id=run_id,
            status=gate_status,
            impact=impact,
            baseline_passed=verdict_baseline_passed,
            recall_confidence=impact.recall_confidence,
            execution_scope=(
                "FAST_ADDED_NODEIDS"
                if exec_scope_label == "FAST_ADDED_NODEIDS"
                else ("FULL" if exec_scope_label == "FULL" else "ON_DEMAND_LOCAL")
            ),
            unrun_scope_note=unrun_note_fallback,
            truncated=truncated,
            incremental_line_coverage=inc_cov.line_coverage,
            incremental_branch_coverage=inc_cov.branch_coverage,
            uncovered_lines_by_file=inc_cov.uncovered_lines_by_file,
            untracked_non_py_files=untracked_non_py_files,
            deletion_audit_warnings=deletion_audit_warnings,
            deleted_logic_alerts=deleted_logic_alerts,
            cov_context_used=cov_context_used,
            cached_killed_total=cached_killed_total,
            hook_fallback_count=hook_fallback_count,
            mutation_summary=mutation_summary,
            suspected_bugs=suspected_bugs,
            summary_reasons=gate_reasons,
            repair_context=repair_context,
        )

        if run_config.report_out_path is not None:
            md = render_markdown_report(verdict)
            run_config.report_out_path.parent.mkdir(parents=True, exist_ok=True)
            run_config.report_out_path.write_text(md, encoding="utf-8")

        return verdict
