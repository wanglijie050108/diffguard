"""Equal-budget 3-arm (Arm A / B / C) benchmark harness for DiffGuard v2.0.

Arms (identical model, temperature=0, max_turns=3, 180s cap):
  - Arm A: Native pytest + generic self-review prompt.
  - Arm B: pytest --cov (diff line/branch) + structured boundary checklist.
  - Arm C: diffguard_mutation_hints + diffguard_check_diff via DiffGuardMCPServer.

Supports --dry-run (0 LLM API calls), --resume, atomic JSON checkpointing, and
hard --max-budget-usd enforcement before every LLM request.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.analyze_v2_results import (  # noqa: E402
    DEFAULT_RESULTS_CSV,
    DEFAULT_SUMMARY_JSON,
    write_outputs,
)
from diffguard.config import DiffGuardConfig  # noqa: E402
from diffguard.mcp.server import DiffGuardMCPServer  # noqa: E402
from diffguard.sandbox.runner import prepare_isolated_coveragerc  # noqa: E402

DEFAULT_TASKS_FILE = REPO_ROOT / "benchmarks" / "v2_tasks.json"
DEFAULT_RUNS_DIR = REPO_ROOT / "benchmarks" / "results" / "v2_runs"
REPOS_DIR = REPO_ROOT / "benchmarks" / "repos"

CODE_BLOCK_RE = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)

# Conservative USD pricing per 1M tokens (input, output) for budget guarding.
MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "deepseek-chat": (0.27, 1.10),
    "deepseek-reasoner": (0.55, 2.19),
    "gpt-4o": (2.50, 10.00),
    "gpt-4o-mini": (0.15, 0.60),
}
DEFAULT_PRICING = (0.50, 2.00)


def _load_dotenv(dotenv_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not dotenv_path.is_file():
        return values
    for raw in dotenv_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        values[key.strip()] = val.strip().strip('"').strip("'")
    return values


def _estimate_cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    in_price, out_price = MODEL_PRICING_PER_1M.get(model, DEFAULT_PRICING)
    return (prompt_tokens / 1_000_000.0) * in_price + (completion_tokens / 1_000_000.0) * out_price


def _run(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str] | None = None,
    timeout: int = 90,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _build_py_env(work_dir: Path, tmp_sub: Path) -> dict[str, str]:
    env = os.environ.copy()
    py_paths: list[str] = []
    if (work_dir / "src").is_dir():
        py_paths.append(str(work_dir / "src"))
    py_paths.append(str(work_dir))
    existing = env.get("PYTHONPATH", "")
    if existing:
        py_paths.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(py_paths)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    tmp_sub.mkdir(parents=True, exist_ok=True)
    env["TEMP"] = str(tmp_sub)
    env["TMP"] = str(tmp_sub)
    env["TMPDIR"] = str(tmp_sub)
    return env


def _cleanup_task_workspace(task: dict[str, Any], work_dir: Path) -> None:
    if task["kind"] == "oss":
        repo_path = REPOS_DIR / str(task["repo"])
        if work_dir.exists():
            _run(["git", "worktree", "remove", "--force", str(work_dir)], cwd=repo_path, timeout=30)
            if work_dir.exists():
                shutil.rmtree(work_dir, ignore_errors=True)
        _run(["git", "worktree", "prune"], cwd=repo_path, timeout=20)
    else:
        if work_dir.exists():
            shutil.rmtree(work_dir, ignore_errors=True)


def _is_test_asset_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("./")
    return (
        norm.startswith("tests/")
        or norm.startswith("test/")
        or "/tests/" in norm
        or "/test/" in norm
    )


def _file_exists_at(work_dir: Path, rev: str, rel_path: str) -> bool:
    res = _run(["git", "cat-file", "-e", f"{rev}:{rel_path}"], cwd=work_dir, timeout=15)
    return res.returncode == 0


def _revert_commit_test_assets(
    work_dir: Path,
    sha: str,
    extra_test_files: list[str] | None = None,
) -> None:
    """Revert ALL test files and test assets touched by `sha` back to `<sha>~1`."""
    res = _run(["git", "diff", "--name-status", f"{sha}~1", sha], cwd=work_dir, timeout=30)
    if res.returncode != 0:
        raise RuntimeError(f"git diff --name-status failed: {res.stderr.strip()}")
    to_checkout: set[str] = {p.replace("\\", "/") for p in (extra_test_files or ())}
    to_remove: set[str] = set()
    for raw_line in res.stdout.splitlines():
        parts = raw_line.split("\t")
        if len(parts) < 2:
            continue
        status = parts[0].strip()
        if status.startswith(("R", "C")) and len(parts) >= 3:
            old_p = parts[1].replace("\\", "/")
            new_p = parts[2].replace("\\", "/")
            if _is_test_asset_path(new_p):
                to_remove.add(new_p)
            if status.startswith("R") and _is_test_asset_path(old_p):
                to_checkout.add(old_p)
        else:
            p = parts[1].replace("\\", "/")
            if not _is_test_asset_path(p):
                continue
            if status.startswith("A"):
                to_remove.add(p)
            else:
                to_checkout.add(p)

    for rel in sorted(to_remove):
        target = work_dir / rel
        if target.is_file() or target.is_symlink():
            target.unlink()
        elif target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        cur = target.parent
        while cur != work_dir and cur.is_dir():
            try:
                cur.rmdir()
            except OSError:
                break
            cur = cur.parent

    for rel in sorted(to_checkout):
        if _file_exists_at(work_dir, f"{sha}~1", rel):
            co = _run(["git", "checkout", f"{sha}~1", "--", rel], cwd=work_dir, timeout=30)
            if co.returncode != 0:
                raise RuntimeError(f"git checkout parent test asset failed for {rel}: {co.stderr}")


def _materialize_workspace(task: dict[str, Any], work_dir: Path) -> Path:
    """Create an isolated repo where source changes appear as uncommitted working-tree diff."""
    _cleanup_task_workspace(task, work_dir)
    if task["kind"] == "oss":
        repo_path = REPOS_DIR / str(task["repo"])
        sha = str(task["commit_sha"])
        res = _run(
            ["git", "worktree", "add", "--detach", str(work_dir), sha],
            cwd=repo_path,
            timeout=90,
        )
        if res.returncode != 0:
            raise RuntimeError(f"git worktree add failed: {res.stderr.strip()}")
        # Revert ALL test files & test assets touched by the fix commit so nothing leaks.
        _revert_commit_test_assets(work_dir, sha, extra_test_files=list(task["target_test_files"]))
        # Reset index to C~1 so source diff (C~1 -> C) is a live uncommitted working-tree diff.
        rst = _run(["git", "reset", "--mixed", f"{sha}~1"], cwd=work_dir, timeout=30)
        if rst.returncode != 0:
            raise RuntimeError(f"git reset --mixed failed: {rst.stderr}")
        return work_dir

    # Private module: create a fresh git repo with app_base committed as HEAD, then write app.py.
    mod_dir = REPO_ROOT / str(task["module_dir"])
    (work_dir / "src").mkdir(parents=True, exist_ok=True)
    (work_dir / "tests").mkdir(parents=True, exist_ok=True)
    shutil.copy2(mod_dir / "src" / "app_base.py", work_dir / "src" / "app.py")
    shutil.copy2(mod_dir / "tests" / "test_app.py", work_dir / "tests" / "test_app.py")
    for cmd in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "bench@diffguard.local"],
        ["git", "config", "user.name", "DiffGuard Benchmark"],
        ["git", "add", "."],
        ["git", "commit", "-q", "-m", "baseline"],
    ):
        r = _run(cmd, cwd=work_dir, timeout=30)
        if r.returncode != 0:
            raise RuntimeError(f"git init private repo failed ({cmd}): {r.stderr}")
    shutil.copy2(mod_dir / "src" / "app.py", work_dir / "src" / "app.py")
    return work_dir


def _extract_source_diff(task: dict[str, Any], work_dir: Path) -> str:
    src_files = list(task["changed_src_files"])
    res = _run(["git", "diff", "--", *src_files], cwd=work_dir, timeout=30)
    diff_text = res.stdout.strip()
    if len(diff_text) > 12000:
        diff_text = diff_text[:12000] + "\n... (diff truncated)"
    return diff_text


def _extract_added_lines_by_file(diff_text: str) -> dict[str, set[int]]:
    added: dict[str, set[int]] = {}
    current_file: str | None = None
    new_line = 0
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
            added.setdefault(current_file, set())
        elif line.startswith("@@ "):
            m = re.search(r"\+(\d+)", line)
            new_line = int(m.group(1)) if m else 0
        elif current_file is None:
            continue
        elif line.startswith("+") and not line.startswith("+++"):
            added[current_file].add(new_line)
            new_line += 1
        elif line.startswith("-") and not line.startswith("---"):
            continue
        elif line.startswith(" "):
            new_line += 1
    return added


def _run_pytest_plain(
    task: dict[str, Any],
    work_dir: Path,
    tmp_sub: Path,
    label: str,
    timeout: int = 90,
) -> tuple[int, str]:
    env = _build_py_env(work_dir, tmp_sub)
    bt = tmp_sub / f"bt_{label}"
    pc = tmp_sub / f"pc_{label}"
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "-o",
        f"cache_dir={pc}",
        "--basetemp",
        str(bt),
        "--no-cov",
        "--randomly-dont-reorganize",
        *list(task.get("pytest_extra_args", [])),
        "-q",
        "--tb=short",
        *list(task["target_test_files"]),
    ]
    try:
        res = _run(cmd, cwd=work_dir, env=env, timeout=timeout)
        out = (res.stdout + "\n" + res.stderr).strip()
        return res.returncode, out[-2500:]
    except subprocess.TimeoutExpired:
        return 124, f"pytest timed out after {timeout}s"


def _build_arm_b_cov_cmd(
    task: dict[str, Any],
    tmp_sub: Path,
    cov_json: Path,
    cov_rc: Path | None = None,
) -> list[str]:
    bt = tmp_sub / "bt_arm_b"
    pc = tmp_sub / "pc_arm_b"
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "-o",
        f"cache_dir={pc}",
        "--basetemp",
        str(bt),
        "--randomly-dont-reorganize",
        *list(task.get("pytest_extra_args", [])),
        f"--cov={task['src_dir']}",
        "--cov-branch",
        "--cov-fail-under=0",
        f"--cov-report=json:{cov_json}",
        "-q",
        "--tb=short",
    ]
    if cov_rc is not None:
        cmd.append(f"--cov-config={cov_rc}")
    cmd.extend(list(task["target_test_files"]))
    return cmd


def _run_arm_b_cov(
    task: dict[str, Any],
    work_dir: Path,
    tmp_sub: Path,
    added_lines: dict[str, set[int]],
    timeout: int = 90,
) -> tuple[int, str]:
    env = _build_py_env(work_dir, tmp_sub)
    cov_json = tmp_sub / "cov_arm_b.json"
    cov_file = tmp_sub / ".coverage_arm_b"
    cov_rc = prepare_isolated_coveragerc(work_dir, tmp_sub)
    env["COVERAGE_FILE"] = str(cov_file)
    env["COVERAGE_RCFILE"] = str(cov_rc)
    cmd = _build_arm_b_cov_cmd(task, tmp_sub, cov_json, cov_rc=cov_rc)
    try:
        res = _run(cmd, cwd=work_dir, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, f"pytest --cov timed out after {timeout}s"

    lines = [f"PYTEST_EXIT_CODE: {res.returncode}"]

    if cov_json.is_file():
        data = json.loads(cov_json.read_text(encoding="utf-8"))
        files = data.get("files", {})
        uncovered_report: list[str] = []
        for rel_fp, expected_lines in sorted(added_lines.items()):
            if not expected_lines:
                continue
            norm_rel = rel_fp.replace("\\", "/")
            matched_entry = None
            for k, v in files.items():
                if k.replace("\\", "/").endswith(norm_rel):
                    matched_entry = v
                    break
            if matched_entry is None:
                continue
            missing = sorted(expected_lines & set(matched_entry.get("missing_lines", [])))
            partial = [
                pair
                for pair in matched_entry.get("missing_branches", [])
                if pair and pair[0] in expected_lines
            ]
            if missing or partial:
                uncovered_report.append(
                    f"- {norm_rel}: missing_lines={missing}, missing_branches={partial[:8]}"
                )
        if uncovered_report:
            lines.append("DIFF_COVERAGE_GAPS:")
            lines.extend(uncovered_report)
        else:
            lines.append("DIFF_COVERAGE_GAPS: none (all added diff lines/branches hit)")
    lines.append(
        "BOUNDARY_CHECKLIST: Verify exact thresholds (< vs <=, > vs >=), empty/None inputs, "
        "boolean combinations (and vs or), off-by-one counts, and error/edge statuses."
    )
    tail = (res.stdout + "\n" + res.stderr).strip()[-600:]
    if tail:
        lines.append("PYTEST_OUTPUT_TAIL:")
        lines.append(tail)
    return res.returncode, "\n".join(lines)


def _format_arm_c_hints(
    payload: dict[str, Any],
    *,
    protocol_target_test_file: str | None = None,
) -> str:
    src_files = payload.get("changed_source_files") or []
    target_tests = {
        f.get("file_path"): f.get("recommended_test_file") for f in src_files if f.get("file_path")
    }
    symbols: list[str] = []
    for f in src_files:
        for sym in f.get("changed_symbols") or []:
            if sym not in symbols:
                symbols.append(str(sym))
    hints = (payload.get("mutation_checkpoints") or [])[:15]
    alerts = payload.get("deleted_logic_alerts") or []
    total_candidates = int(payload.get("total_candidate_mutants") or 0)
    lines = ["DIFFGUARD_MUTATION_HINTS:"]
    if not protocol_target_test_file:
        lines.append(f"TARGET_TEST_FILES: {target_tests}")
    lines.extend(
        [
            f"CHANGED_SYMBOLS: {symbols[:12]}",
            f"TOTAL_CANDIDATES: {total_candidates}",
        ]
    )
    if payload.get("mutation_status"):
        lines.append(f"MUTATION_STATUS: {payload.get('mutation_status')}")
    if payload.get("semantic_blind_spot_hint"):
        lines.append(f"SEMANTIC_BLIND_SPOT_HINT: {payload.get('semantic_blind_spot_hint')}")
    if total_candidates == 0 and not alerts:
        lines.append(
            "BLIND_SPOT_WARNING: 未验证行为差异（盲区）— 0 candidate AST mutants and 0 "
            "deleted-logic alerts; add direct behavioral boundary assertions."
        )
    for h in hints:
        lines.append(
            f"- {h.get('file_path')}:{h.get('line_no')} [{h.get('operator')}] "
            f"`{h.get('original_code')}` -> `{h.get('mutated_code')}` | "
            f"KILL_HINT: {h.get('kill_hint', '')}"
        )
    if alerts:
        lines.append("DELETED_LOGIC_ALERTS:")
        for a in alerts:
            lines.append(
                f"- {a.get('file')}:{a.get('line')} [{a.get('kind')}] "
                f"`{a.get('removed_snippet', '')}` | HINT: {a.get('hint', '')}"
            )
    return "\n".join(lines)


def _format_arm_c_check(payload: dict[str, Any]) -> str:
    ms = payload.get("mutation") or {}
    alerts = payload.get("deleted_logic_alerts") or []
    was_truncated = bool(payload.get("truncated")) or bool(ms.get("truncated"))
    lines = [
        f"DIFFGUARD_STATUS: {payload.get('gate_status') or payload.get('verdict')}",
        f"EXECUTION_SCOPE: {payload.get('execution_scope') or 'UNKNOWN'}",
    ]
    if payload.get("unrun_scope_note"):
        lines.append(f"UNRUN_SCOPE_NOTE: {payload.get('unrun_scope_note')}")
    lines.extend(
        [
            f"RECALL_CONFIDENCE: {payload.get('recall_confidence')}",
            f"TRUNCATED: {was_truncated}",
            f"MUTATION_STATUS: {payload.get('mutation_status') or 'UNKNOWN'}",
            f"INCREMENTAL_COVERAGE: line={payload.get('incremental_line_coverage')}, "
            f"branch={payload.get('incremental_branch_coverage')}",
        ]
    )
    if payload.get("semantic_blind_spot_hint"):
        lines.append(f"SEMANTIC_BLIND_SPOT_HINT: {payload.get('semantic_blind_spot_hint')}")
    if ms:
        lines.append(
            f"MUTATION_SUMMARY: score={ms.get('mutation_score')}, "
            f"covered_only={ms.get('covered_mutation_score')}, "
            f"killed={ms.get('killed')}, survived={ms.get('survived')}, "
            f"no_coverage={ms.get('no_coverage')}"
        )
    elif was_truncated:
        lines.append("MUTATION_SUMMARY: TRUNCATED (incomplete within time budget)")
    elif not alerts:
        lines.append(
            "MUTATION_SUMMARY: UNVERIFIED_BLIND_SPOT (未验证行为差异（盲区）: 0 candidate AST "
            "mutants and 0 deleted-logic alerts; add direct behavioral assertions)"
        )
    else:
        lines.append(
            "MUTATION_SUMMARY: NO_APPLICABLE_MUTANTS (0 AST candidates; review "
            "DELETED_LOGIC_ALERTS below)"
        )
    unc = payload.get("uncovered_lines_by_file") or {}
    if unc:
        lines.append(f"UNCOVERED_LINES: {unc}")
    if alerts:
        lines.append("DELETED_LOGIC_ALERTS:")
        for a in alerts:
            lines.append(
                f"- {a.get('file')}:{a.get('line')} [{a.get('kind')}] "
                f"`{a.get('removed_snippet', '')}` | HINT: {a.get('hint', '')}"
            )
    if payload.get("repair_context"):
        lines.append(f"REPAIR_CONTEXT:\n{payload.get('repair_context')}")
    for m in (ms.get("survived_mutants") or [])[:10]:
        lines.append(
            f"- SURVIVED {m.get('file_path')}:{m.get('line_no')} [{m.get('operator')}]: "
            f"`{m.get('original_code')}` -> `{m.get('mutated_code')}` | "
            f"KILL_HINT: {m.get('kill_hint', '')}"
        )
    for m in (ms.get("no_coverage_mutants") or [])[:8]:
        lines.append(
            f"- NO_COVERAGE {m.get('file_path')}:{m.get('line_no')} [{m.get('operator')}]: "
            f"KILL_HINT: {m.get('kill_hint', '')}"
        )
    test_exemplars = payload.get("test_exemplars") or []
    if test_exemplars:
        note = payload.get("test_exemplars_note", "")
        if note:
            lines.append(f"TEST_EXEMPLARS_NOTE: {note}")
        lines.append("TEST_EXEMPLARS:")
        for ex in test_exemplars:
            lines.append(f"# {ex.get('test_node_id')}\n{ex.get('code', '')}")
    else:
        exemplars = payload.get("exemplars") or []
        if exemplars:
            ex_ids = [e.get("test_node_id") for e in exemplars[:5] if e.get("test_node_id")]
            lines.append(f"EXEMPLARS: {ex_ids}")
    return "\n".join(lines)


async def _run_arm_c_hints(
    work_dir: Path,
    *,
    protocol_target_test_file: str | None = None,
) -> str:
    server = DiffGuardMCPServer(
        default_repo_path=work_dir,
        config=DiffGuardConfig(target_python=sys.executable),
    )
    args: dict[str, Any] = {"repo_path": str(work_dir), "working_tree": True, "max_mutants": 20}
    if protocol_target_test_file:
        args["target_test_files"] = [protocol_target_test_file]
    payload = await server.call_tool_async("diffguard_mutation_hints", args)
    return _format_arm_c_hints(payload, protocol_target_test_file=protocol_target_test_file)


async def _run_arm_c_check(work_dir: Path) -> tuple[str, bool, dict[str, Any]]:
    server = DiffGuardMCPServer(
        default_repo_path=work_dir,
        config=DiffGuardConfig(target_python=sys.executable),
    )
    payload = await server.call_tool_async(
        "diffguard_check_diff",
        {
            "repo_path": str(work_dir),
            "working_tree": True,
            "max_mutants": 12,
            "time_budget_sec": 30,
        },
    )
    was_truncated = bool(payload.get("truncated")) or bool(
        (payload.get("mutation") or {}).get("truncated")
    )
    baseline_failures = list(payload.get("baseline_failures") or [])
    baseline_passed = bool(payload.get("baseline_passed", True)) and not bool(baseline_failures)
    repair_ctx = str(payload.get("repair_context") or "")
    mut_status = str(payload.get("mutation_status") or "")
    exec_scope = str(payload.get("execution_scope") or "UNKNOWN")
    gate_status = str(payload.get("gate_status") or payload.get("verdict") or "")
    alerts = list(payload.get("deleted_logic_alerts") or [])
    reasons = [str(r) for r in (payload.get("summary_reasons") or [])]
    baseline_timed_out = bool(was_truncated and not baseline_passed)
    unverified_blind_spot = bool(
        baseline_passed
        and not was_truncated
        and mut_status == "NO_APPLICABLE_MUTANTS"
        and len(alerts) == 0
    )
    ex_list = payload.get("test_exemplars") or []
    meta: dict[str, Any] = {
        "baseline_passed": baseline_passed,
        "baseline_timed_out": baseline_timed_out,
        "baseline_failures": baseline_failures,
        "summary_reasons": reasons,
        "gate_status": gate_status,
        "execution_scope": exec_scope,
        "mutation_status": mut_status,
        "unverified_blind_spot": unverified_blind_spot,
        "repair_context": repair_ctx,
        "repair_context_triggered": bool(repair_ctx),
        "repair_context_chars": len(repair_ctx),
        "cov_context_used": payload.get("cov_context_used"),
        "cached_killed_total": int(payload.get("cached_killed_total", 0) or 0),
        "exemplars_chars": sum(len(str(e.get("code", ""))) for e in ex_list),
        "deleted_logic_alerts_count": len(alerts),
    }
    return _format_arm_c_check(payload), was_truncated, meta


def _decide_arm_c_turn(
    chk_text: str,
    was_trunc: bool,
    turn_meta: dict[str, Any],
) -> tuple[bool, int, str, str]:
    """Return `(should_rollback, turn_rc, feedback, rollback_reason_preview)` for Arm C."""
    del was_trunc
    if not turn_meta.get("baseline_passed", True):
        turn_rc = 124 if turn_meta.get("baseline_timed_out") else 1
        details: list[str] = []
        for fail in turn_meta.get("baseline_failures") or ():
            tname = str(fail.get("test_name") or "<baseline>")
            msg = str(fail.get("error_summary") or "")
            tb = str(fail.get("traceback_tail") or "")
            part = f"- {tname}: {msg}".strip()
            if tb:
                part += f"\n{tb[-600:]}"
            details.append(part)
        if not details:
            reasons = [str(r) for r in (turn_meta.get("summary_reasons") or ())]
            details = reasons or ["Baseline verification failed or timed out."]
        fb_lines = [
            f"Appended test failed baseline verification (exit_code={turn_rc}):",
            "\n".join(details),
        ]
        repair_ctx = str(turn_meta.get("repair_context") or "")
        if repair_ctx:
            fb_lines.append(f"REPAIR_CONTEXT:\n{repair_ctx}")
        fb_lines.append(
            "Appended test failed baseline verification and was rolled back. "
            "Fix the test and resubmit one valid fenced ```python block, or reply DONE."
        )
        preview = details[0][:240]
        return True, turn_rc, "\n".join(fb_lines), preview
    return (
        False,
        0,
        f"{chk_text}\n\nKill remaining mutants/gaps or reply DONE.",
        "",
    )


def _apply_test_snippet(test_path: Path, response_text: str) -> tuple[bool, str, str]:
    """Append fenced Python code block to target test file if valid Python syntax."""
    if response_text.strip().upper() == "DONE":
        return False, "done", ""
    matches = CODE_BLOCK_RE.findall(response_text)
    if not matches:
        return False, "no_code_block", ""
    snippet = matches[-1].strip()
    if not snippet:
        return False, "empty_code_block", ""
    original = test_path.read_text(encoding="utf-8")
    candidate = original.rstrip() + "\n\n\n" + snippet + "\n"
    try:
        ast.parse(candidate, filename=str(test_path))
    except SyntaxError as exc:
        return False, f"syntax_error: {exc.msg} at line {exc.lineno}", original
    test_path.write_text(candidate, encoding="utf-8")
    return True, "applied", original


_GT_PLUGIN_RUNNER = (
    "import json, pathlib, pytest, sys\n"
    "out_path = pathlib.Path(sys.argv[1])\n"
    "args = sys.argv[2:]\n"
    "class _GTNodePlugin:\n"
    "    def __init__(self):\n"
    "        self.collected = []\n"
    "        self.collection_errors = []\n"
    "        self.nodes = {}\n"
    "    def pytest_collection_modifyitems(self, items):\n"
    "        self.collected = [it.nodeid for it in items]\n"
    "    def pytest_collectreport(self, report):\n"
    "        if report.outcome == 'failed':\n"
    "            self.collection_errors.append(str(report.longrepr)[:300])\n"
    "    def pytest_runtest_logreport(self, report):\n"
    "        ent = self.nodes.setdefault(report.nodeid, {})\n"
    "        outcome = report.outcome\n"
    "        if hasattr(report, 'wasxfail'):\n"
    "            outcome = 'xfailed' if report.skipped else (\n"
    "                'xpassed' if report.passed else outcome\n"
    "            )\n"
    "        ent[report.when] = outcome\n"
    "        if outcome == 'failed':\n"
    "            ent[f'{report.when}_error'] = str(report.longrepr)[:300]\n"
    "plug = _GTNodePlugin()\n"
    "rc = int(pytest.main(args, plugins=[plug]))\n"
    "out_path.write_text(json.dumps({\n"
    "    'exit_code': rc,\n"
    "    'collected': plug.collected,\n"
    "    'collection_errors': plug.collection_errors,\n"
    "    'nodes': plug.nodes,\n"
    "}), encoding='utf-8')\n"
)


def _run_pytest_node_report(
    task: dict[str, Any],
    work_dir: Path,
    tmp_sub: Path,
    label: str,
    *,
    timeout: int = 90,
    collect_only: bool = False,
) -> dict[str, Any]:
    """Run pytest via an inline node-level plugin without passing `--basetemp`."""
    env = _build_py_env(work_dir, tmp_sub)
    pc = tmp_sub / f"pc_{label}"
    out_json = tmp_sub / f"gt_{label}.json"
    pytest_args = [
        "-o",
        f"cache_dir={pc}",
        "--no-cov",
        "--randomly-dont-reorganize",
        *list(task.get("pytest_extra_args", [])),
        "-q",
        "--tb=short",
    ]
    if collect_only:
        pytest_args.append("--collect-only")
    pytest_args.extend(list(task["target_test_files"]))
    cmd = [sys.executable, "-c", _GT_PLUGIN_RUNNER, str(out_json), *pytest_args]
    try:
        res = _run(cmd, cwd=work_dir, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {
            "exit_code": 124,
            "timed_out": True,
            "collected": [],
            "collection_errors": [],
            "nodes": {},
        }
    if out_json.is_file():
        data = json.loads(out_json.read_text(encoding="utf-8"))
        data["timed_out"] = False
        return data
    return {
        "exit_code": res.returncode,
        "timed_out": False,
        "collected": [],
        "collection_errors": (
            [(res.stdout + "\n" + res.stderr).strip()[-300:]] if res.returncode == 2 else []
        ),
        "nodes": {},
    }


def _collect_original_nodeids(task: dict[str, Any], work_dir: Path, tmp_sub: Path) -> set[str]:
    rep = _run_pytest_node_report(task, work_dir, tmp_sub, "orig_collect", collect_only=True)
    return set(rep.get("collected") or ())


def _evaluate_ground_truth(
    task: dict[str, Any],
    work_dir: Path,
    tmp_sub: Path,
    original_nodeids: set[str] | None = None,
) -> dict[str, Any]:
    """Evaluate ground truth strictly at nodeid level (fixed pass + added call-phase fail)."""
    fixed_rep = _run_pytest_node_report(task, work_dir, tmp_sub, "gt_fixed")
    rc_fixed = int(fixed_rep["exit_code"])
    fixed_passed = (
        rc_fixed == 0 and not fixed_rep["timed_out"] and not fixed_rep["collection_errors"]
    )

    if task["kind"] == "oss":
        for sf in task["changed_src_files"]:
            exists = _run(["git", "cat-file", "-e", f"HEAD:{sf}"], cwd=work_dir, timeout=15)
            if exists.returncode == 0:
                _run(["git", "checkout", "HEAD", "--", sf], cwd=work_dir, timeout=30)
            else:
                added_src = work_dir / sf
                if added_src.exists():
                    added_src.unlink()
    else:
        mod_dir = REPO_ROOT / str(task["module_dir"])
        shutil.copy2(mod_dir / "src" / "app_buggy.py", work_dir / "src" / "app.py")

    buggy_rep = _run_pytest_node_report(task, work_dir, tmp_sub, "gt_buggy")
    rc_buggy = int(buggy_rep["exit_code"])

    orig_set = set(original_nodeids or ())
    orig_base = {n.split("[", 1)[0] for n in orig_set}
    fixed_nodes: dict[str, dict[str, Any]] = dict(fixed_rep.get("nodes") or {})
    buggy_nodes: dict[str, dict[str, Any]] = dict(buggy_rep.get("nodes") or {})

    added_nodeids = sorted(
        nid for nid in fixed_nodes if nid not in orig_set and nid.split("[", 1)[0] not in orig_base
    )
    caught_nodeids: list[str] = []
    setup_error_nodeids: list[str] = []
    teardown_error_nodeids: list[str] = []
    skipped_or_xfailed_nodeids: list[str] = []

    buggy_run_valid = (
        rc_buggy not in (5, 124)
        and not buggy_rep["timed_out"]
        and not buggy_rep["collection_errors"]
    )
    if fixed_passed and buggy_run_valid:
        for nid in added_nodeids:
            fn = fixed_nodes.get(nid) or {}
            bn = buggy_nodes.get(nid) or {}
            if not (
                fn.get("setup") == "passed"
                and fn.get("call") == "passed"
                and fn.get("teardown") in (None, "passed")
            ):
                continue
            b_setup, b_call, b_td = bn.get("setup"), bn.get("call"), bn.get("teardown")
            if b_setup == "failed":
                setup_error_nodeids.append(nid)
            elif b_setup in ("skipped", "xfailed") or b_call in ("skipped", "xfailed"):
                skipped_or_xfailed_nodeids.append(nid)
            elif b_setup == "passed" and b_call == "failed":
                caught_nodeids.append(nid)
            elif b_setup == "passed" and b_call == "passed" and b_td == "failed":
                teardown_error_nodeids.append(nid)

    bug_caught = bool(fixed_passed and caught_nodeids)
    if bug_caught:
        category = "caught_call_failure"
    elif not fixed_passed:
        category = "fixed_failed"
    elif not added_nodeids:
        category = "no_added_nodeids"
    elif buggy_rep["timed_out"] or rc_buggy == 124:
        category = "timeout"
    elif buggy_rep["collection_errors"] or rc_buggy == 2:
        category = "collection_error"
    elif rc_buggy == 5:
        category = "no_tests_collected"
    elif setup_error_nodeids:
        category = "setup_error"
    elif skipped_or_xfailed_nodeids:
        category = "skipped_or_xfail"
    elif teardown_error_nodeids:
        category = "teardown_error"
    else:
        category = "passed_on_buggy"

    return {
        "bug_caught": bug_caught,
        "fixed_passed": fixed_passed,
        "fixed_exit_code": rc_fixed,
        "buggy_exit_code": rc_buggy,
        "gt_failure_category": category,
        "added_nodeids_count": len(added_nodeids),
        "caught_nodeids_count": len(caught_nodeids),
        "gt_detail": {
            "caught_nodeids": caught_nodeids[:20],
            "setup_error_nodeids": setup_error_nodeids[:20],
            "teardown_error_nodeids": teardown_error_nodeids[:20],
            "skipped_or_xfailed_nodeids": skipped_or_xfailed_nodeids[:20],
            "collection_errors": list(buggy_rep.get("collection_errors") or ())[:5],
        },
    }


def _call_chat_completion(
    client: httpx.Client,
    base_url: str,
    api_key: str,
    model: str,
    temperature: float,
    messages: list[dict[str, str]],
    timeout_sec: float,
) -> tuple[str, int, int]:
    url = base_url.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    body = {
        "model": model,
        "temperature": temperature,
        "messages": messages,
    }
    resp = client.post(url, headers=headers, json=body, timeout=timeout_sec)
    resp.raise_for_status()
    data = resp.json()
    content = str(data["choices"][0]["message"]["content"] or "")
    usage = data.get("usage") or {}
    return content, int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0))


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


async def _run_single(
    task: dict[str, Any],
    arm: str,
    rep: int,
    *,
    dry_run: bool,
    model: str,
    base_url: str,
    api_key: str,
    temperature: float,
    max_turns: int,
    timeout_sec: int,
    tmp_root: Path,
    budget_state: dict[str, float],
    max_budget_usd: float,
    http_client: httpx.Client | None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    work_dir = tmp_root / f"ws_{task['task_id']}_{arm}_r{rep}"
    tmp_sub = tmp_root / f"tmp_{task['task_id']}_{arm}_r{rep}"
    prompt_tokens = 0
    completion_tokens = 0
    cost_usd = 0.0
    turns_used = 0
    timed_out = False
    truncated_count = 0
    tool_elapsed_sec = 0.0
    llm_elapsed_sec = 0.0
    initial_prompt_chars = 0
    prompt_chars_total = 0
    turn_logs: list[dict[str, Any]] = []
    rejected_snippets_count = 0
    arm_prompt_summary = {
        "A": "native_pytest_generic_self_review",
        "B": "pytest_cov_diff_gaps_boundary_checklist",
        "C": "diffguard_mcp_mutation_hints_and_check_diff",
    }.get(arm, "unknown")
    error = ""
    diagnostics_preview = ""
    fixed_passed = False
    bug_caught = False
    rc_fixed = -1
    rc_buggy = -1
    gt_failure_category = ""
    added_nodeids_count = 0
    caught_nodeids_count = 0
    gt_detail: dict[str, Any] = {}

    try:
        _materialize_workspace(task, work_dir)
        original_nodeids = _collect_original_nodeids(task, work_dir, tmp_sub)
        diff_text = _extract_source_diff(task, work_dir)
        added_lines = _extract_added_lines_by_file(diff_text)
        target_rel = str(task["target_test_files"][0])
        target_path = work_dir / target_rel
        test_content = target_path.read_text(encoding="utf-8", errors="replace")
        if len(test_content) > 10000:
            test_content = test_content[-10000:]

        if dry_run:
            # Exercise real Arm A/B/C diagnostics with 0 LLM API calls.
            t_tool = time.perf_counter()
            if arm == "A":
                rc_dry, diagnostics_preview = _run_pytest_plain(task, work_dir, tmp_sub, "dry_a")
                if rc_dry == 124:
                    timed_out = True
            elif arm == "B":
                rc_dry, diagnostics_preview = _run_arm_b_cov(task, work_dir, tmp_sub, added_lines)
                if rc_dry == 124:
                    timed_out = True
            elif arm == "C":
                h = await _run_arm_c_hints(work_dir, protocol_target_test_file=target_rel)
                c, was_trunc, meta = await _run_arm_c_check(work_dir)
                if was_trunc:
                    truncated_count += 1
                diagnostics_preview = h + "\n---\n" + c
                turn_logs.append(
                    {
                        "turn": 0,
                        "pytest_rc": 0 if meta["baseline_passed"] else 1,
                        "baseline_passed": meta["baseline_passed"],
                        "rolled_back": False,
                        "rollback_reason_preview": "",
                        "tool_elapsed_sec": round(time.perf_counter() - t_tool, 3),
                        "gate_status": meta["gate_status"],
                        "execution_scope": meta["execution_scope"],
                        "mutation_status": meta["mutation_status"],
                        "unverified_blind_spot": meta["unverified_blind_spot"],
                        "repair_context_triggered": meta["repair_context_triggered"],
                        "repair_context_chars": meta["repair_context_chars"],
                        "cov_context_used": meta["cov_context_used"],
                        "cached_killed_total": meta["cached_killed_total"],
                        "exemplars_chars": meta["exemplars_chars"],
                        "deleted_logic_alerts_count": meta["deleted_logic_alerts_count"],
                    }
                )
            else:
                raise ValueError(f"Unknown arm: {arm}")
            tool_elapsed_sec += time.perf_counter() - t_tool
            if arm in ("A", "B"):
                turn_logs.append(
                    {
                        "turn": 0,
                        "pytest_rc": rc_dry,
                        "baseline_passed": rc_dry == 0,
                        "rolled_back": False,
                        "rollback_reason_preview": "",
                        "tool_elapsed_sec": round(tool_elapsed_sec, 3),
                        "gate_status": "",
                        "execution_scope": "TARGET_TEST_FILES",
                        "mutation_status": "",
                        "unverified_blind_spot": False,
                        "repair_context_triggered": False,
                        "repair_context_chars": 0,
                        "cov_context_used": False if arm == "B" else None,
                        "cached_killed_total": 0,
                        "exemplars_chars": 0,
                        "deleted_logic_alerts_count": 0,
                    }
                )
            gt = _evaluate_ground_truth(task, work_dir, tmp_sub, original_nodeids=original_nodeids)
            bug_caught = bool(gt["bug_caught"])
            fixed_passed = bool(gt["fixed_passed"])
            rc_fixed = int(gt["fixed_exit_code"])
            rc_buggy = int(gt["buggy_exit_code"])
            gt_failure_category = str(gt["gt_failure_category"])
            added_nodeids_count = int(gt["added_nodeids_count"])
            caught_nodeids_count = int(gt["caught_nodeids_count"])
            gt_detail = dict(gt["gt_detail"])
            turns_used = 0
        else:
            assert http_client is not None
            arm_intro = ""
            if arm == "C":
                t_tool = time.perf_counter()
                arm_intro = (
                    await _run_arm_c_hints(work_dir, protocol_target_test_file=target_rel) + "\n\n"
                )
                tool_elapsed_sec += time.perf_counter() - t_tool
            elif arm == "B":
                arm_intro = (
                    "Review diff line/branch coverage feedback carefully and check boundary "
                    "conditions, None/empty inputs, boolean combinations, and error branches.\n\n"
                )
            else:
                arm_intro = (
                    "Write thorough regression unit tests covering the changed behavior.\n\n"
                )

            system_prompt = (
                "You are a senior Python engineer adding regression tests to an existing pytest "
                "file. Respond with a single fenced ```python block containing ONLY new test "
                "functions (plus any needed imports) to append to the target test file. "
                "Do not modify or weaken existing tests. If tests are already complete, reply DONE."
            )
            user_prompt = (
                f"Target test file to append tests to: `{target_rel}`\n\n"
                f"Source diff:\n```diff\n{diff_text}\n```\n\n"
                f"{arm_intro}"
                f"Existing test file (tail):\n```python\n{test_content}\n```\n"
            )
            initial_prompt_chars = len(system_prompt) + len(user_prompt)
            prompt_chars_total = initial_prompt_chars
            messages: list[dict[str, str]] = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ]

            for turn in range(1, max_turns + 1):
                remaining_sec = timeout_sec - (time.perf_counter() - t0)
                if remaining_sec <= 5.0:
                    timed_out = True
                    error = "wall_timeout"
                    break
                if budget_state["spent_usd"] >= max_budget_usd:
                    error = "budget_exceeded"
                    break

                turns_used = turn
                t_llm = time.perf_counter()
                reply, p_tok, c_tok = _call_chat_completion(
                    http_client,
                    base_url=base_url,
                    api_key=api_key,
                    model=model,
                    temperature=temperature,
                    messages=messages,
                    timeout_sec=min(60.0, remaining_sec),
                )
                llm_elapsed_sec += time.perf_counter() - t_llm
                prompt_tokens += p_tok
                completion_tokens += c_tok
                delta_cost = _estimate_cost_usd(model, p_tok, c_tok)
                cost_usd += delta_cost
                budget_state["spent_usd"] += delta_cost
                messages.append({"role": "assistant", "content": reply})

                applied, status, backup = _apply_test_snippet(target_path, reply)
                if status == "done":
                    break
                if not applied:
                    rejected_snippets_count += 1
                    feedback = (
                        f"Your response was not applied ({status}). "
                        "Provide one valid fenced ```python block or reply DONE."
                    )
                    prompt_chars_total += len(feedback)
                    messages.append({"role": "user", "content": feedback})
                    continue

                t_tool = time.perf_counter()
                turn_rc = -1
                turn_baseline_passed = True
                rolled_back = False
                rollback_reason_preview = ""
                turn_meta: dict[str, Any] = {
                    "gate_status": "",
                    "execution_scope": "TARGET_TEST_FILES",
                    "mutation_status": "",
                    "unverified_blind_spot": False,
                    "repair_context_triggered": False,
                    "repair_context_chars": 0,
                    "cov_context_used": False if arm == "B" else None,
                    "cached_killed_total": 0,
                    "exemplars_chars": 0,
                    "deleted_logic_alerts_count": 0,
                }
                if arm == "A":
                    rc, out = _run_pytest_plain(task, work_dir, tmp_sub, f"turn{turn}_a")
                    turn_rc = rc
                    turn_baseline_passed = rc == 0
                    if rc == 124:
                        timed_out = True
                    diagnostics_preview = out[:600]
                    if rc != 0:
                        target_path.write_text(backup, encoding="utf-8")
                        rolled_back = True
                        rollback_reason_preview = out[:240]
                    feedback = (
                        f"pytest exit_code={rc}:\n{out}\n\n"
                        "Self-review: if any test failed, fix your appended test; otherwise add "
                        "missing regression assertions or reply DONE."
                    )
                elif arm == "B":
                    rc, out = _run_arm_b_cov(task, work_dir, tmp_sub, added_lines)
                    turn_rc = rc
                    turn_baseline_passed = rc == 0
                    if rc == 124:
                        timed_out = True
                    diagnostics_preview = out[:600]
                    if rc != 0:
                        target_path.write_text(backup, encoding="utf-8")
                        rolled_back = True
                        rollback_reason_preview = out[:240]
                    feedback = f"{out}\n\nAddress remaining gaps or reply DONE."
                else:
                    chk, was_trunc, turn_meta = await _run_arm_c_check(work_dir)
                    if was_trunc:
                        truncated_count += 1
                    if turn_meta.get("baseline_timed_out"):
                        timed_out = True
                    should_rb, turn_rc, feedback, rollback_reason_preview = _decide_arm_c_turn(
                        chk, was_trunc, turn_meta
                    )
                    turn_baseline_passed = bool(turn_meta["baseline_passed"])
                    if should_rb:
                        target_path.write_text(backup, encoding="utf-8")
                        rolled_back = True
                    diagnostics_preview = feedback[:600]
                turn_tool_elapsed = time.perf_counter() - t_tool
                tool_elapsed_sec += turn_tool_elapsed
                turn_logs.append(
                    {
                        "turn": turn,
                        "pytest_rc": turn_rc,
                        "baseline_passed": turn_baseline_passed,
                        "rolled_back": rolled_back,
                        "rollback_reason_preview": rollback_reason_preview,
                        "tool_elapsed_sec": round(turn_tool_elapsed, 3),
                        "gate_status": turn_meta["gate_status"],
                        "execution_scope": turn_meta["execution_scope"],
                        "mutation_status": turn_meta["mutation_status"],
                        "unverified_blind_spot": turn_meta["unverified_blind_spot"],
                        "repair_context_triggered": turn_meta["repair_context_triggered"],
                        "repair_context_chars": turn_meta["repair_context_chars"],
                        "cov_context_used": turn_meta["cov_context_used"],
                        "cached_killed_total": turn_meta["cached_killed_total"],
                        "exemplars_chars": turn_meta["exemplars_chars"],
                        "deleted_logic_alerts_count": turn_meta["deleted_logic_alerts_count"],
                    }
                )

                prompt_chars_total += len(feedback)
                messages.append({"role": "user", "content": feedback})

            gt = _evaluate_ground_truth(task, work_dir, tmp_sub, original_nodeids=original_nodeids)
            bug_caught = bool(gt["bug_caught"])
            fixed_passed = bool(gt["fixed_passed"])
            rc_fixed = int(gt["fixed_exit_code"])
            rc_buggy = int(gt["buggy_exit_code"])
            gt_failure_category = str(gt["gt_failure_category"])
            added_nodeids_count = int(gt["added_nodeids_count"])
            caught_nodeids_count = int(gt["caught_nodeids_count"])
            gt_detail = dict(gt["gt_detail"])
    except Exception as exc:
        if "timeout" in type(exc).__name__.lower() or "timeout" in str(exc).lower():
            timed_out = True
        error = f"{type(exc).__name__}: {exc}"
    finally:
        _cleanup_task_workspace(task, work_dir)
        shutil.rmtree(tmp_sub, ignore_errors=True)

    wall_elapsed_sec = round(time.perf_counter() - t0, 3)
    if arm != "C":
        run_execution_scope = "TARGET_TEST_FILES"
    else:
        scopes = [
            str(t.get("execution_scope") or "") for t in turn_logs if t.get("execution_scope")
        ]
        if "FAST_ADDED_NODEIDS" in scopes:
            run_execution_scope = "FAST_ADDED_NODEIDS"
        elif scopes:
            run_execution_scope = scopes[-1]
        else:
            run_execution_scope = "NONE"
    return {
        "task_id": task["task_id"],
        "kind": task["kind"],
        "repo": task["repo"],
        "arm": arm,
        "rep": rep,
        "dry_run": dry_run,
        "model": "dry-run" if dry_run else model,
        "temperature": temperature,
        "patch_strategy": "append_only_ast_validated",
        "arm_prompt_summary": arm_prompt_summary,
        "execution_scope": run_execution_scope,
        "rollback_count": sum(1 for t in turn_logs if t.get("rolled_back")),
        "rejected_snippets_count": rejected_snippets_count,
        "repair_context_triggered_count": sum(
            1 for t in turn_logs if t.get("repair_context_triggered")
        ),
        "unverified_blind_spot": any(bool(t.get("unverified_blind_spot")) for t in turn_logs),
        "initial_prompt_chars": initial_prompt_chars,
        "prompt_chars_total": prompt_chars_total,
        "bug_caught": bug_caught,
        "fixed_passed": fixed_passed,
        "fixed_exit_code": rc_fixed,
        "buggy_exit_code": rc_buggy,
        "gt_failure_category": gt_failure_category,
        "added_nodeids_count": added_nodeids_count,
        "caught_nodeids_count": caught_nodeids_count,
        "gt_detail": gt_detail,
        "turns_used": turns_used,
        "turns_completed": turns_used,
        "timed_out": timed_out,
        "truncated_count": truncated_count,
        "elapsed_sec": wall_elapsed_sec,
        "wall_elapsed_sec": wall_elapsed_sec,
        "tool_elapsed_sec": round(tool_elapsed_sec, 3),
        "llm_elapsed_sec": round(llm_elapsed_sec, 3),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "cost_usd": round(cost_usd, 6),
        "retried": False,
        "attempts_count": 1,
        "turn_logs": turn_logs,
        "diagnostics_preview": diagnostics_preview[:1000],
        "error": error,
    }


def _attempt_snapshot(rec: dict[str, Any], attempt_num: int) -> dict[str, Any]:
    return {
        "attempt": attempt_num,
        "error": rec.get("error", ""),
        "turns_used": int(rec.get("turns_used", 0)),
        "prompt_tokens": int(rec.get("prompt_tokens", 0)),
        "completion_tokens": int(rec.get("completion_tokens", 0)),
        "total_tokens": int(rec.get("total_tokens", 0)),
        "cost_usd": round(float(rec.get("cost_usd", 0.0)), 6),
        "wall_elapsed_sec": round(
            float(rec.get("wall_elapsed_sec", rec.get("elapsed_sec", 0.0))), 3
        ),
        "tool_elapsed_sec": round(float(rec.get("tool_elapsed_sec", 0.0)), 3),
        "llm_elapsed_sec": round(float(rec.get("llm_elapsed_sec", 0.0)), 3),
        "truncated_count": int(rec.get("truncated_count", 0)),
    }


def _merge_retry_records(first: dict[str, Any], retry: dict[str, Any]) -> dict[str, Any]:
    """Preserve retry outcome while cumulatively accounting tokens, cost, and elapsed time."""
    merged = dict(retry)
    p_tok = int(first.get("prompt_tokens", 0)) + int(retry.get("prompt_tokens", 0))
    c_tok = int(first.get("completion_tokens", 0)) + int(retry.get("completion_tokens", 0))
    wall = round(
        float(first.get("wall_elapsed_sec", first.get("elapsed_sec", 0.0)))
        + float(retry.get("wall_elapsed_sec", retry.get("elapsed_sec", 0.0))),
        3,
    )
    tool_s = round(
        float(first.get("tool_elapsed_sec", 0.0)) + float(retry.get("tool_elapsed_sec", 0.0)),
        3,
    )
    llm_s = round(
        float(first.get("llm_elapsed_sec", 0.0)) + float(retry.get("llm_elapsed_sec", 0.0)),
        3,
    )
    cost = round(float(first.get("cost_usd", 0.0)) + float(retry.get("cost_usd", 0.0)), 6)
    merged.update(
        {
            "prompt_tokens": p_tok,
            "completion_tokens": c_tok,
            "total_tokens": p_tok + c_tok,
            "cost_usd": cost,
            "elapsed_sec": wall,
            "wall_elapsed_sec": wall,
            "tool_elapsed_sec": tool_s,
            "llm_elapsed_sec": llm_s,
            "truncated_count": int(first.get("truncated_count", 0))
            + int(retry.get("truncated_count", 0)),
            "retried": True,
            "attempts_count": 2,
            "attempts": [_attempt_snapshot(first, 1), _attempt_snapshot(retry, 2)],
        }
    )
    return merged


def _build_schedule(
    tasks: list[dict[str, Any]],
    arms: list[str],
    *,
    dry_run: bool,
    only_rep1: bool = False,
) -> list[tuple[dict[str, Any], str, int]]:
    schedule: list[tuple[dict[str, Any], str, int]] = []
    for task in tasks:
        reps = 1 if (dry_run or only_rep1 or not task.get("variance_sample")) else 3
        for arm in arms:
            for rep in range(1, reps + 1):
                schedule.append((task, arm, rep))
    return schedule


async def _main_async(args: argparse.Namespace) -> int:
    dotenv = _load_dotenv(REPO_ROOT / ".env")
    api_key = os.environ.get(args.api_key_env) or dotenv.get(args.api_key_env, "")
    base_url = (
        args.base_url
        or os.environ.get("DIFFGUARD_LLM_BASE_URL")
        or dotenv.get("DIFFGUARD_LLM_BASE_URL", "https://api.deepseek.com/v1")
    )
    model = (
        args.model
        or os.environ.get("DIFFGUARD_TIER1_MODEL")
        or dotenv.get("DIFFGUARD_TIER1_MODEL", "deepseek-chat")
    )

    if not args.dry_run and not api_key:
        print(f"ERROR: Missing API key in env or .env ({args.api_key_env})", file=sys.stderr)
        return 2

    manifest = json.loads(args.tasks_file.read_text(encoding="utf-8"))
    tasks: list[dict[str, Any]] = list(manifest["tasks"])
    if args.only_oss:
        tasks = [t for t in tasks if t.get("kind") == "oss"]
    if args.task_ids:
        wanted = {x.strip() for x in args.task_ids.split(",") if x.strip()}
        tasks = [t for t in tasks if t["task_id"] in wanted]
    if args.limit is not None:
        tasks = tasks[: args.limit]

    arms = [a.strip().upper() for a in args.arms.split(",") if a.strip()]
    schedule = _build_schedule(tasks, arms, dry_run=args.dry_run, only_rep1=args.only_rep1)
    print(
        f"PLAN: tasks={len(tasks)} arms={arms} total_runs={len(schedule)} "
        f"dry_run={args.dry_run} model={model}"
    )

    tmp_root: Path = args.tmp_dir.resolve()
    tmp_root.mkdir(parents=True, exist_ok=True)
    args.output_dir.mkdir(parents=True, exist_ok=True)

    budget_state = {"spent_usd": 0.0}
    completed_records: list[dict[str, Any]] = []
    http_client = None if args.dry_run else httpx.Client()

    try:
        for idx, (task, arm, rep) in enumerate(schedule, start=1):
            out_path = args.output_dir / f"{task['task_id']}__{arm}__r{rep}.json"
            if args.resume and out_path.is_file():
                rec = json.loads(out_path.read_text(encoding="utf-8"))
                completed_records.append(rec)
                budget_state["spent_usd"] += float(rec.get("cost_usd", 0.0))
                print(f"[{idx}/{len(schedule)}] SKIP (resume) {out_path.name}")
                continue

            if not args.dry_run and budget_state["spent_usd"] >= args.max_budget_usd:
                print(
                    f"BUDGET STOP: spent=${budget_state['spent_usd']:.4f} "
                    f">= max=${args.max_budget_usd:.4f}"
                )
                break

            rec = await _run_single(
                task,
                arm,
                rep,
                dry_run=args.dry_run,
                model=model,
                base_url=base_url,
                api_key=api_key,
                temperature=args.temperature,
                max_turns=args.max_turns,
                timeout_sec=args.timeout_sec,
                tmp_root=tmp_root,
                budget_state=budget_state,
                max_budget_usd=args.max_budget_usd,
                http_client=http_client,
            )
            if (
                not args.dry_run
                and "ReadTimeout" in (rec.get("error") or "")
                and budget_state["spent_usd"] < args.max_budget_usd
            ):
                print(
                    f"[{idx}/{len(schedule)}] {task['task_id']} arm={arm} "
                    "transient ReadTimeout -> retrying once"
                )
                first_rec = rec
                retry_rec = await _run_single(
                    task,
                    arm,
                    rep,
                    dry_run=args.dry_run,
                    model=model,
                    base_url=base_url,
                    api_key=api_key,
                    temperature=args.temperature,
                    max_turns=args.max_turns,
                    timeout_sec=args.timeout_sec,
                    tmp_root=tmp_root,
                    budget_state=budget_state,
                    max_budget_usd=args.max_budget_usd,
                    http_client=http_client,
                )
                rec = _merge_retry_records(first_rec, retry_rec)
            _atomic_write_json(out_path, rec)
            completed_records.append(rec)
            print(
                f"[{idx}/{len(schedule)}] {task['task_id']} arm={arm} r={rep} "
                f"caught={rec['bug_caught']} fixed={rec['fixed_passed']} "
                f"t={rec['elapsed_sec']}s err={rec['error'] or 'none'}"
            )
    finally:
        if http_client is not None:
            http_client.close()
        try:
            from diffguard.sandbox.warm_worker import close_shared_warm_pool

            close_shared_warm_pool()
        except Exception:
            pass
        shutil.rmtree(tmp_root, ignore_errors=True)

    if not args.dry_run:
        if args.output_dir.resolve() != DEFAULT_RUNS_DIR.resolve():
            summary_out = args.summary_json or (args.output_dir.parent / "summary.json")
            results_out = args.results_csv or (args.output_dir.parent / "results.csv")
        else:
            summary_out = args.summary_json or DEFAULT_SUMMARY_JSON
            results_out = args.results_csv or DEFAULT_RESULTS_CSV
        write_outputs(completed_records, summary_out, results_out)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tasks-file", type=Path, default=DEFAULT_TASKS_FILE)
    parser.add_argument("--model", type=str, default="")
    parser.add_argument("--base-url", type=str, default="")
    parser.add_argument("--api-key-env", type=str, default="DIFFGUARD_LLM_API_KEY")
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--max-turns", type=int, default=3)
    parser.add_argument("--timeout-sec", type=int, default=180)
    parser.add_argument("--max-budget-usd", type=float, default=10.0)
    parser.add_argument("--arms", type=str, default="A,B,C")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--task-ids", type=str, default="")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--only-rep1", action="store_true")
    parser.add_argument("--only-oss", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_RUNS_DIR)
    parser.add_argument("--summary-json", type=Path, default=None)
    parser.add_argument("--results-csv", type=Path, default=None)
    parser.add_argument("--tmp-dir", type=Path, default=REPO_ROOT.parent / "_dg_bench_tmp")
    args = parser.parse_args()
    return asyncio.run(_main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
