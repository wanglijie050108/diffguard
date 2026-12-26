"""Fair, statistically powered multi-turn benchmark runner for DiffGuard v3.x.

Key methodological properties:
  - Common Random Numbers (`--shared-turn1`, default ON): Turn 1 draft is generated
    once per task (and optionally cached via `--turn1-cache`) and fed identically to
    every arm (`A`, `A_HEAD`, `C2`, optional `C1`), eliminating Turn-1 API lottery noise
    while keeping Turn 2..T error-correction 100% independent per arm.
  - Full symmetric multi-turn conversation history across all arms.
  - Non-crippled `pytest --tb=short` failure details (up to 700 chars, preserving `E `
    lines and assertion diffs) for Arms `A` and `A_HEAD`.
  - Direct real `DaemonPool.verify` + `format_delta_dsl` for Arm `C2` (and `C1`).
  - Symmetric strict node-level `call`-phase ground-truth scoring on retained passing tests.
  - Error-correction funnel tracking (`t1_caught`, `t1_weak_oracle`, `t1_new_failed` ->
    final `caught`).
  - Hard global USD/RMB budget ledger (`benchmarks/results/v3_stat_study/budget_ledger.json`).

Strictly standalone: never modifies historical scripts, manifests, or result directories.
"""

from __future__ import annotations

import argparse
import ast
import concurrent.futures
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from diffguard.daemon_pool import DaemonPool, _build_old_shadow_dir  # noqa: E402
from diffguard.diff_ast import analyze_repo_diff  # noqa: E402
from diffguard.slicer import build_micro_slice  # noqa: E402
from diffguard.verify_dsl import format_delta_dsl  # noqa: E402

REPOS_DIR = REPO_ROOT / "benchmarks" / "repos"
DEFAULT_DEV_TASKS = REPO_ROOT / "benchmarks" / "tasks_v3_dev.json"
DEFAULT_STUDY_DIR = REPO_ROOT / "benchmarks" / "results" / "v3_stat_study"
DEFAULT_LEDGER = DEFAULT_STUDY_DIR / "budget_ledger.json"
CODE_BLOCK_RE = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)

MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "deepseek-chat": (0.27, 1.10),
    "deepseek-reasoner": (0.55, 2.19),
    "gpt-4o": (2.50, 10.00),
    "gpt-4o-mini": (0.15, 0.60),
}
DEFAULT_PRICING = (0.27, 1.10)
USD_TO_RMB = 7.30

SYSTEM_PROMPT = (
    "You write minimal, high-signal pytest unit tests that verify the behavioral change "
    "in the git diff. Return ONE fenced ```python ... ``` block containing ONLY new "
    "helper/import lines (if needed) and new `def test_...()` functions to append to "
    "the target test file. Do not repeat existing tests. Do not weaken assertions."
)

_NODE_PLUGIN_RUNNER = (
    "import importlib.abc, importlib.util, json, pathlib, pytest, sys\n"
    "out_path = pathlib.Path(sys.argv[1])\n"
    "shadow_dir = sys.argv[2]\n"
    "args = sys.argv[3:]\n"
    "if shadow_dir:\n"
    "    root = pathlib.Path(shadow_dir).resolve()\n"
    "    class _SMF(importlib.abc.MetaPathFinder):\n"
    "        def find_spec(self, fullname, path=None, target=None):\n"
    "            parts = fullname.split('.')\n"
    "            pi = root.joinpath(*parts, '__init__.py')\n"
    "            if pi.is_file():\n"
    "                return importlib.util.spec_from_file_location("
    "fullname, pi, submodule_search_locations=[str(pi.parent)])\n"
    "            mf = root.joinpath(*parts).with_suffix('.py')\n"
    "            if mf.is_file():\n"
    "                return importlib.util.spec_from_file_location(fullname, mf)\n"
    "            return None\n"
    "    sys.path.insert(0, str(root))\n"
    "    sys.meta_path.insert(0, _SMF())\n"
    "class _P:\n"
    "    def __init__(self):\n"
    "        self.collected = []\n"
    "        self.col_errs = []\n"
    "        self.nodes = {}\n"
    "    def pytest_collection_modifyitems(self, items):\n"
    "        self.collected = [it.nodeid for it in items]\n"
    "    def pytest_collectreport(self, report):\n"
    "        if report.outcome == 'failed':\n"
    "            self.col_errs.append(str(report.longrepr)[:700])\n"
    "    def pytest_runtest_logreport(self, report):\n"
    "        e = self.nodes.setdefault(report.nodeid, {})\n"
    "        oc = report.outcome\n"
    "        if hasattr(report, 'wasxfail'):\n"
    "            oc = 'xfailed' if report.skipped else ('xpassed' if report.passed else oc)\n"
    "        e[report.when] = oc\n"
    "        if oc == 'failed':\n"
    "            e[f'{report.when}_error'] = str(report.longrepr)[:700]\n"
    "p = _P()\n"
    "rc = int(pytest.main(args, plugins=[p]))\n"
    "out_path.write_text(json.dumps({"
    "'exit_code': rc, 'collected': p.collected, 'collection_errors': p.col_errs, "
    "'nodes': p.nodes}), encoding='utf-8')\n"
)

_ledger_lock = threading.Lock()
_cache_lock = threading.Lock()
_print_lock = threading.Lock()


def _log(msg: str) -> None:
    with _print_lock:
        print(msg, flush=True)


def _load_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def _estimate_cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    in_p, out_p = MODEL_PRICING_PER_1M.get(model, DEFAULT_PRICING)
    return (prompt_tokens / 1_000_000.0) * in_p + (completion_tokens / 1_000_000.0) * out_p


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + f".{threading.get_ident()}.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp_path, path)


class BudgetLedger:
    """Thread-safe global + per-run budget ledger."""

    def __init__(
        self,
        ledger_path: Path,
        *,
        run_label: str,
        max_run_usd: float,
        global_budget_usd: float,
        dry_run: bool = False,
    ) -> None:
        self.path = ledger_path
        self.run_label = run_label
        self.max_run_usd = max_run_usd
        self.global_budget_usd = global_budget_usd
        self.dry_run = dry_run
        self.run_spent_usd = 0.0
        self.run_prompt_tokens = 0
        self.run_completion_tokens = 0
        self.run_cache_hit_tokens = 0
        with _ledger_lock:
            if not dry_run and ledger_path.is_file():
                data = json.loads(ledger_path.read_text(encoding="utf-8"))
                self.global_spent_usd = float(data.get("global_spent_usd", 0.0))
            else:
                self.global_spent_usd = 0.0

    def can_spend(self) -> tuple[bool, str]:
        if self.dry_run:
            return True, ""
        with _ledger_lock:
            if self.global_spent_usd >= self.global_budget_usd:
                return False, f"GLOBAL_BUDGET_CAP_REACHED:${self.global_spent_usd:.4f}"
            if self.run_spent_usd >= self.max_run_usd:
                return False, f"RUN_BUDGET_CAP_REACHED:${self.run_spent_usd:.4f}"
            return True, ""

    def record(
        self,
        *,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        cache_hit_tokens: int,
    ) -> float:
        cost = 0.0 if self.dry_run else _estimate_cost_usd(model, prompt_tokens, completion_tokens)
        if self.dry_run:
            return 0.0
        with _ledger_lock:
            data: dict[str, Any] = {"global_spent_usd": 0.0, "runs": {}}
            if self.path.is_file():
                try:
                    data = json.loads(self.path.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    pass
            self.run_spent_usd += cost
            self.run_prompt_tokens += prompt_tokens
            self.run_completion_tokens += completion_tokens
            self.run_cache_hit_tokens += cache_hit_tokens
            self.global_spent_usd = float(data.get("global_spent_usd", 0.0)) + cost
            data["global_spent_usd"] = round(self.global_spent_usd, 6)
            data["global_est_rmb_upper"] = round(self.global_spent_usd * USD_TO_RMB, 4)
            data["global_budget_usd"] = self.global_budget_usd
            runs = data.setdefault("runs", {})
            entry = runs.setdefault(
                self.run_label,
                {
                    "model": model,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "prompt_cache_hit_tokens": 0,
                    "est_uncached_usd": 0.0,
                    "est_rmb_upper": 0.0,
                },
            )
            entry["prompt_tokens"] = int(entry["prompt_tokens"]) + prompt_tokens
            entry["completion_tokens"] = int(entry["completion_tokens"]) + completion_tokens
            entry["prompt_cache_hit_tokens"] = (
                int(entry["prompt_cache_hit_tokens"]) + cache_hit_tokens
            )
            entry["est_uncached_usd"] = round(float(entry["est_uncached_usd"]) + cost, 6)
            entry["est_rmb_upper"] = round(float(entry["est_uncached_usd"]) * USD_TO_RMB, 4)
            _atomic_write_json(self.path, data)
        return cost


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


def _build_py_env(work_dir: Path, tmp_sub: Path, shadow_dir: Path | None = None) -> dict[str, str]:
    env = os.environ.copy()
    py_paths: list[str] = []
    if shadow_dir is not None:
        py_paths.append(str(shadow_dir))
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


def _materialize_oss_workspace(task: dict[str, Any], wt_root: Path, tag: str) -> Path:
    repo_path = REPOS_DIR / str(task["repo"])
    sha = str(task["commit_sha"])
    wt = wt_root / f"{task['task_id']}_{tag}_{threading.get_ident()}"
    if wt.exists():
        _run(["git", "worktree", "remove", "--force", str(wt)], cwd=repo_path, timeout=30)
        shutil.rmtree(wt, ignore_errors=True)
    add_res = _run(
        ["git", "worktree", "add", "--detach", str(wt), f"{sha}~1"], cwd=repo_path, timeout=60
    )
    if add_res.returncode != 0:
        raise RuntimeError(f"git worktree add failed for {task['task_id']}: {add_res.stderr[:240]}")
    for sf in task["changed_src_files"]:
        proc = subprocess.run(
            ["git", "show", f"{sha}:{sf}"], cwd=str(repo_path), capture_output=True, timeout=15
        )
        dst = wt / sf
        if proc.returncode == 0:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(proc.stdout)
        elif dst.exists():
            dst.unlink()
    return wt


def _cleanup_oss_workspace(task: dict[str, Any], work_dir: Path) -> None:
    repo_path = REPOS_DIR / str(task["repo"])
    if work_dir.exists():
        _run(["git", "worktree", "remove", "--force", str(work_dir)], cwd=repo_path, timeout=30)
        if work_dir.exists():
            shutil.rmtree(work_dir, ignore_errors=True)


def _run_pytest_nodes(
    task: dict[str, Any],
    work_dir: Path,
    tmp_sub: Path,
    label: str,
    *,
    targets: list[str] | None = None,
    shadow_dir: Path | None = None,
    collect_only: bool = False,
    timeout: int = 90,
) -> dict[str, Any]:
    env = _build_py_env(work_dir, tmp_sub, shadow_dir=shadow_dir)
    out_json = tmp_sub / f"pt_{label}.json"
    pc = tmp_sub / f"pc_{label}"
    args = [
        "-o",
        f"cache_dir={pc}",
        "--no-cov",
        "--randomly-dont-reorganize",
        "-W",
        "ignore::DeprecationWarning",
        *list(task.get("pytest_extra_args", [])),
        "-q",
        "--tb=short",
    ]
    if shadow_dir is not None:
        args.extend(["-o", "pythonpath="])
    if collect_only:
        args.append("--collect-only")
    args.extend(targets if targets is not None else list(task["target_test_files"]))
    cmd = [
        sys.executable,
        "-c",
        _NODE_PLUGIN_RUNNER,
        str(out_json),
        str(shadow_dir or ""),
        *args,
    ]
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
        data: dict[str, Any] = json.loads(out_json.read_text(encoding="utf-8"))
        data["timed_out"] = False
        return data
    return {
        "exit_code": res.returncode,
        "timed_out": False,
        "collected": [],
        "collection_errors": (
            [(res.stdout + "\n" + res.stderr).strip()[-700:]] if res.returncode == 2 else []
        ),
        "nodes": {},
    }


def _extract_code_block(text: str) -> str:
    matches = CODE_BLOCK_RE.findall(text)
    if matches:
        return str(matches[-1]).strip()
    return ""


def _split_candidate_block(snippet: str) -> tuple[list[str], list[tuple[str, str]], str]:
    """Split LLM snippet into (support_chunks, [(fn_name, fn_code)], error_msg)."""
    if not snippet.strip():
        return [], [], "SyntaxError: empty or missing ```python ... ``` code block"
    try:
        tree = ast.parse(snippet)
    except SyntaxError as exc:
        return [], [], f"SyntaxError: {exc.msg} at line {exc.lineno}"
    lines = snippet.splitlines()
    support: list[str] = []
    funcs: list[tuple[str, str]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
            "test_"
        ):
            start_l = min((d.lineno for d in node.decorator_list), default=node.lineno)
            end_l = int(node.end_lineno or node.lineno)
            funcs.append((node.name, "\n".join(lines[start_l - 1 : end_l])))
        else:
            start_l = int(getattr(node, "lineno", 1))
            end_l = int(getattr(node, "end_lineno", start_l) or start_l)
            support.append("\n".join(lines[start_l - 1 : end_l]))
    return support, funcs, ""


def _render_test_file(base_text: str, support: list[str], funcs: list[tuple[str, str]]) -> str:
    parts = [base_text.rstrip()]
    if support:
        parts.append("\n".join(support))
    for _name, code in funcs:
        parts.append(code)
    return "\n\n".join(parts) + "\n"


def _merge_funcs(
    existing: list[tuple[str, str]], new_funcs: list[tuple[str, str]]
) -> list[tuple[str, str]]:
    merged: dict[str, tuple[str, str]] = {n: (n, c) for n, c in existing}
    for n, c in new_funcs:
        merged[n] = (n, c)
    return list(merged.values())


def _merge_support(existing: list[str], new_sup: list[str]) -> list[str]:
    out = list(existing)
    for s in new_sup:
        if s not in out:
            out.append(s)
    return out


def _match_node_outcomes(
    rel_tf: str, func_names: list[str], nodes: dict[str, dict[str, Any]]
) -> tuple[list[str], list[str]]:
    """Classify each test function name as passing or failing based on pytest node outcomes."""
    base_name = Path(rel_tf).name
    passed: list[str] = []
    failed: list[str] = []
    for n in func_names:
        matched = [
            (nid, info)
            for nid, info in nodes.items()
            if nid.split("::", 1)[0].replace("\\", "/").endswith(base_name)
            and nid.split("::")[-1].split("[", 1)[0] == n
        ]
        if matched and all(
            info.get("setup") == "passed"
            and info.get("call") == "passed"
            and info.get("teardown") in (None, "passed")
            for _nid, info in matched
        ):
            passed.append(n)
        else:
            failed.append(n)
    return passed, failed


def _format_pytest_failure_rich(
    rel_tf: str,
    rep: dict[str, Any],
    max_chars: int = 700,
) -> str:
    """Format pytest failure preserving `E   ...` exception and assertion diff lines."""
    if rep.get("timed_out"):
        return "TIMEOUT: pytest run exceeded timeout"
    if rep.get("collection_errors"):
        col = " | ".join(str(c).strip() for c in rep["collection_errors"][:2])
        return f"COLLECTION_ERROR:\n{col[:max_chars]}"
    nodes: dict[str, dict[str, Any]] = dict(rep.get("nodes") or {})
    chunks: list[str] = []
    for nid, info in nodes.items():
        for ph in ("setup", "call", "teardown"):
            if info.get(ph) == "failed":
                raw = str(info.get(f"{ph}_error") or "").strip()
                # Prioritize the lines around the failure and all `E ` lines
                raw_lines = [ln.rstrip() for ln in raw.splitlines() if ln.strip()]
                e_lines = [ln for ln in raw_lines if ln.lstrip().startswith("E ")]
                ctx_lines = [ln for ln in raw_lines if not ln.lstrip().startswith("E ")][-4:]
                summary = "\n".join(ctx_lines + e_lines) if e_lines else "\n".join(raw_lines[-8:])
                chunks.append(f"FAILED {nid} [{ph}]:\n{summary}")
                break
        if len("\n---\n".join(chunks)) >= max_chars:
            break
    if not chunks:
        return "FAIL: test(s) failed or produced no outcome"
    text = "\n---\n".join(chunks)
    if len(text) > max_chars:
        text = text[: max_chars - 3].rstrip() + "..."
    return text


def _build_vanilla_prompt(task: dict[str, Any], work_dir: Path) -> str:
    """Minimal baseline prompt without AST micro-slice, 1-hop signatures, or test skeleton."""
    src_files = list(task["changed_src_files"])
    target_tf = str(task["target_test_files"][0])
    diff_proc = _run(["git", "diff", "-U2", "HEAD", "--", *src_files], cwd=work_dir, timeout=20)
    diff_txt = diff_proc.stdout[:2800]
    tf_path = work_dir / target_tf
    head_lines = (
        "\n".join(tf_path.read_text(encoding="utf-8", errors="replace").splitlines()[:40])
        if tf_path.is_file()
        else ""
    )
    return (
        f"Task: {task['task_id']} ({task.get('subject', '')})\n"
        f"Target test file: {target_tf}\n"
        f"Changed src files: {', '.join(src_files)}\n\n"
        f"## Git Diff (HEAD -> working tree)\n```diff\n{diff_txt}\n```\n\n"
        f"## Target Test File Header (first 40 lines)\n```python\n{head_lines}\n```\n\n"
        "Write focused pytest test function(s) that verify the diff behavior and edge cases."
    )


def _build_initial_prompt(task: dict[str, Any], work_dir: Path) -> str:
    src_files = list(task["changed_src_files"])
    target_tf = str(task["target_test_files"][0])
    diff_proc = _run(["git", "diff", "-U2", "HEAD", "--", *src_files], cwd=work_dir, timeout=20)
    diff_txt = diff_proc.stdout[:2800]
    sliced = build_micro_slice(work_dir, src_files, target_tf, base_ref="HEAD")
    return (
        f"Task: {task['task_id']} ({task.get('subject', '')})\n"
        f"Target test file: {target_tf}\n"
        f"Changed src files: {', '.join(src_files)}\n\n"
        f"## Git Diff (HEAD -> working tree)\n```diff\n{diff_txt}\n```\n\n"
        f"## AST Micro-Slice Context\n```python\n{sliced['text']}\n```\n\n"
        "Write focused pytest test function(s) that verify the diff behavior and edge cases."
    )


def _evaluate_ground_truth(
    task: dict[str, Any],
    work_dir: Path,
    tmp_sub: Path,
    original_nodeids: set[str],
    label_prefix: str = "gt",
) -> dict[str, Any]:
    fixed_rep = _run_pytest_nodes(task, work_dir, tmp_sub, f"{label_prefix}_fixed")
    rc_fixed = int(fixed_rep["exit_code"])
    fixed_passed = (
        rc_fixed == 0 and not fixed_rep["timed_out"] and not fixed_rep["collection_errors"]
    )
    shadow_old = tmp_sub / f"{label_prefix}_shadow_old"
    if shadow_old.exists():
        shutil.rmtree(shadow_old, ignore_errors=True)
    analysis = analyze_repo_diff(work_dir, base_ref="HEAD")
    _build_old_shadow_dir(work_dir, "HEAD", analysis.patches, shadow_old)
    buggy_rep = _run_pytest_nodes(
        task, work_dir, tmp_sub, f"{label_prefix}_buggy", shadow_dir=shadow_old
    )
    rc_buggy = int(buggy_rep["exit_code"])

    orig_base = {n.split("[", 1)[0] for n in original_nodeids}
    fixed_nodes = dict(fixed_rep.get("nodes") or {})
    buggy_nodes = dict(buggy_rep.get("nodes") or {})
    added_nodeids = sorted(
        nid
        for nid in fixed_nodes
        if nid not in original_nodeids and nid.split("[", 1)[0] not in orig_base
    )
    caught_nodeids: list[str] = []
    if fixed_passed and rc_buggy not in (5, 124) and not buggy_rep["collection_errors"]:
        for nid in added_nodeids:
            fn = fixed_nodes.get(nid) or {}
            bn = buggy_nodes.get(nid) or {}
            if (
                fn.get("setup") == "passed"
                and fn.get("call") == "passed"
                and fn.get("teardown") in (None, "passed")
                and bn.get("setup") == "passed"
                and bn.get("call") == "failed"
            ):
                caught_nodeids.append(nid)

    bug_caught = bool(fixed_passed and caught_nodeids)
    category = (
        "caught_call_failure"
        if bug_caught
        else ("fixed_failed" if not fixed_passed else "passed_on_buggy")
    )
    return {
        "bug_caught": bug_caught,
        "fixed_passed": fixed_passed,
        "added_nodeids_count": len(added_nodeids),
        "caught_nodeids_count": len(caught_nodeids),
        "gt_failure_category": category,
    }


def _call_llm(
    client: httpx.Client,
    base_url: str,
    api_key: str,
    model: str,
    temperature: float,
    messages: list[dict[str, str]],
    timeout_sec: float = 90.0,
) -> tuple[str, int, int, int]:
    url = base_url.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    body = {"model": model, "temperature": temperature, "messages": messages}
    backoffs = (2.0, 5.0, 10.0)
    last_exc: Exception | None = None
    for attempt in range(len(backoffs) + 1):
        try:
            resp = client.post(url, headers=headers, json=body, timeout=timeout_sec)
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < len(backoffs):
                time.sleep(backoffs[attempt])
                continue
            resp.raise_for_status()
            data = resp.json()
            content = str(data["choices"][0]["message"]["content"] or "")
            usage = data.get("usage") or {}
            return (
                content,
                int(usage.get("prompt_tokens", 0)),
                int(usage.get("completion_tokens", 0)),
                int(usage.get("prompt_cache_hit_tokens", 0)),
            )
        except (httpx.TimeoutException, httpx.ConnectError) as exc:
            last_exc = exc
            if attempt < len(backoffs):
                time.sleep(backoffs[attempt])
                continue
            raise
    assert last_exc is not None
    raise last_exc


def _mock_llm(turn: int, messages: list[dict[str, str]]) -> tuple[str, int, int, int]:
    if turn == 1:
        reply = "```python\ndef test_dry_weak_smoke():\n    assert 1 + 1 == 2\n```"
    else:
        reply = (
            "```python\n"
            "def test_dry_weak_smoke():\n"
            "    assert 1 + 1 == 2\n\n"
            "def test_dry_followup():\n"
            "    assert True\n"
            "```"
        )
    p_tok = sum(len(m["content"]) for m in messages) // 4
    c_tok = len(reply) // 4
    return reply, p_tok, c_tok, 0


def _load_turn1_cache(path: Path | None) -> dict[str, dict[str, Any]]:
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return dict(data) if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def _save_turn1_cache(path: Path | None, cache: dict[str, dict[str, Any]]) -> None:
    if path is None:
        return
    with _cache_lock:
        _atomic_write_json(path, cache)


def _get_or_gen_turn1(
    task: dict[str, Any],
    initial_prompt: str,
    *,
    dry_run: bool,
    model: str,
    base_url: str,
    api_key: str,
    temperature: float,
    ledger: BudgetLedger,
    cache: dict[str, dict[str, Any]],
    cache_path: Path | None,
    http_client: httpx.Client | None,
    t1_eval_cb: Any | None = None,
) -> dict[str, Any]:
    tid = str(task["task_id"])
    with _cache_lock:
        hit = cache.get(tid)
    if hit is not None and not dry_run:
        return dict(hit)
    msgs = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": initial_prompt},
    ]
    if dry_run:
        reply, p_tok, c_tok, ch_tok = _mock_llm(1, msgs)
        t_cost = 0.0
    else:
        ok, err_s = ledger.can_spend()
        if not ok:
            raise RuntimeError(err_s)
        assert http_client is not None
        reply, p_tok, c_tok, ch_tok = _call_llm(
            http_client, base_url, api_key, model, temperature, msgs
        )
        t_cost = ledger.record(
            model=model,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            cache_hit_tokens=ch_tok,
        )
    entry: dict[str, Any] = {
        "reply": reply,
        "prompt_tokens": p_tok,
        "completion_tokens": c_tok,
        "cache_hit_tokens": ch_tok,
        "cost_usd": round(t_cost, 6),
        "model": "mock-dry-run" if dry_run else model,
    }
    if t1_eval_cb is not None:
        entry["t1_eval"] = t1_eval_cb(reply)
    if not dry_run:
        with _cache_lock:
            cache[tid] = entry
        _save_turn1_cache(cache_path, cache)
    return entry


def _classify_t1_status(
    task: dict[str, Any],
    work_dir: Path,
    target_path: Path,
    rel_tf: str,
    base_text: str,
    reply: str,
    tmp_sub: Path,
    orig_nodeids: set[str],
) -> dict[str, Any]:
    """Compute ground-truth status of the Turn-1 draft without influencing any arm."""
    code = _extract_code_block(reply)
    new_sup, new_funcs, syn_err = _split_candidate_block(code)
    if syn_err or not new_funcs:
        return {
            "t1_status": "t1_new_failed",
            "t1_caught": False,
            "t1_new_passed": False,
            "t1_reason": syn_err or "NO_NEW_TEST_FUNCTIONS",
        }
    target_path.write_text(_render_test_file(base_text, new_sup, new_funcs), encoding="utf-8")
    try:
        names = [n for n, _ in new_funcs]
        targets = [f"{rel_tf}::{n}" for n in names]
        rep = _run_pytest_nodes(task, work_dir, tmp_sub, "t1_new_check", targets=targets)
        if rep["timed_out"] or rep["collection_errors"]:
            return {
                "t1_status": "t1_new_failed",
                "t1_caught": False,
                "t1_new_passed": False,
                "t1_reason": "collection_or_timeout",
            }
        passed, failed = _match_node_outcomes(rel_tf, names, dict(rep.get("nodes") or {}))
        if failed:
            return {
                "t1_status": "t1_new_failed",
                "t1_caught": False,
                "t1_new_passed": False,
                "t1_reason": f"failed={failed[:3]}",
            }
        gt = _evaluate_ground_truth(task, work_dir, tmp_sub, orig_nodeids, label_prefix="t1_gt")
        if gt["bug_caught"]:
            return {
                "t1_status": "t1_caught",
                "t1_caught": True,
                "t1_new_passed": True,
                "t1_reason": "caught_call_failure",
            }
        return {
            "t1_status": "t1_weak_oracle",
            "t1_caught": False,
            "t1_new_passed": True,
            "t1_reason": str(gt["gt_failure_category"]),
        }
    finally:
        target_path.write_text(base_text, encoding="utf-8")


def _run_arm_episode(
    task: dict[str, Any],
    arm: str,
    *,
    shared_turn1: dict[str, Any] | None,
    dry_run: bool,
    model: str,
    base_url: str,
    api_key: str,
    temperature: float,
    max_turns: int,
    wt_root: Path,
    ledger: BudgetLedger,
    http_client: httpx.Client | None,
) -> dict[str, Any]:
    t_start = time.perf_counter()
    work_dir = _materialize_oss_workspace(task, wt_root, arm)
    tmp_sub = Path(tempfile.mkdtemp(prefix=f"dg_stat_{task['task_id']}_{arm}_", dir=str(wt_root)))
    pool = DaemonPool(sys.executable, neutral_dir=tmp_sub / "neutral", idle_timeout_sec=None)
    rel_tf = str(task["target_test_files"][0])
    target_path = work_dir / rel_tf
    base_text = target_path.read_text(encoding="utf-8", errors="replace")

    support: list[str] = []
    retained: list[tuple[str, str]] = []
    messages: list[dict[str, str]] = []
    prompt_tokens = 0
    completion_tokens = 0
    cache_hit_tokens = 0
    cost_usd = 0.0
    turns_used = 0
    total_tool_ms = 0.0
    gate_ms_total = 0.0
    turn_logs: list[dict[str, Any]] = []
    initial_prompt = ""
    t1_info: dict[str, Any] = {}
    error = ""
    gt: dict[str, Any] = {
        "bug_caught": False,
        "fixed_passed": False,
        "added_nodeids_count": 0,
        "caught_nodeids_count": 0,
        "gt_failure_category": "error",
    }

    try:
        orig_col = _run_pytest_nodes(task, work_dir, tmp_sub, "orig_col", collect_only=True)
        orig_nodeids = set(orig_col.get("collected") or ())
        initial_prompt = (
            _build_vanilla_prompt(task, work_dir)
            if arm == "A_VANILLA"
            else _build_initial_prompt(task, work_dir)
        )
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": initial_prompt},
        ]

        for turn in range(1, max_turns + 1):
            turns_used = turn
            if turn == 1 and shared_turn1 is not None and arm != "A_VANILLA":
                reply = str(shared_turn1["reply"])
                p_tok = int(shared_turn1["prompt_tokens"])
                c_tok = int(shared_turn1["completion_tokens"])
                ch_tok = int(shared_turn1["cache_hit_tokens"])
                t_cost = float(shared_turn1["cost_usd"])
                t1_info = dict(shared_turn1.get("t1_eval") or {})
            elif dry_run:
                reply, p_tok, c_tok, ch_tok = _mock_llm(turn, messages)
                t_cost = 0.0
            else:
                ok, err_s = ledger.can_spend()
                if not ok:
                    error = err_s
                    break
                assert http_client is not None
                reply, p_tok, c_tok, ch_tok = _call_llm(
                    http_client, base_url, api_key, model, temperature, messages
                )
                t_cost = ledger.record(
                    model=model,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    cache_hit_tokens=ch_tok,
                )

            prompt_tokens += p_tok
            completion_tokens += c_tok
            cache_hit_tokens += ch_tok
            cost_usd += t_cost

            messages.append({"role": "assistant", "content": reply})
            if turn == 1 and not t1_info:
                t1_info = _classify_t1_status(
                    task, work_dir, target_path, rel_tf, base_text, reply, tmp_sub, orig_nodeids
                )

            code = _extract_code_block(reply)
            new_sup, new_funcs, syn_err = _split_candidate_block(code)
            if syn_err:
                fb = (
                    f"{syn_err}\n"
                    "Return ONE valid fenced ```python ... ``` block containing "
                    "your test function(s)."
                )
                turn_logs.append(
                    {
                        "turn": turn,
                        "verdict": "SYNTAX_ERROR",
                        "reason": syn_err,
                        "passed_gate": False,
                        "feedback": fb[:400],
                    }
                )
                if turn < max_turns:
                    messages.append({"role": "user", "content": f"Gate feedback:\n{fb}"})
                continue

            if not new_funcs and not retained:
                fb = "NO_NEW_TEST_FUNCTIONS: include at least one `def test_...()` function."
                turn_logs.append(
                    {
                        "turn": turn,
                        "verdict": "FAIL",
                        "reason": "NO_NEW_TEST_FUNCTIONS",
                        "passed_gate": False,
                        "feedback": fb,
                    }
                )
                if turn < max_turns:
                    messages.append({"role": "user", "content": f"Gate feedback:\n{fb}"})
                continue

            prev_support = list(support)
            prev_retained = list(retained)
            new_names_set = {n for n, _ in new_funcs}
            prev_ret_names_set = {n for n, _ in retained}
            # Replace top-level support when updated block covers retained tests (avoids sticky
            # top-level imports across turns when e.g. moving an import into the test body).
            if new_funcs and prev_ret_names_set.issubset(new_names_set):
                cand_support = list(new_sup)
            elif new_sup:
                cand_support = _merge_support(support, new_sup)
            else:
                cand_support = list(prev_support)
            cand_funcs = _merge_funcs(retained, new_funcs)
            cand_names = [n for n, _ in cand_funcs]
            cand_nodeids = [f"{rel_tf}::{n}" for n in cand_names]

            target_path.write_text(
                _render_test_file(base_text, cand_support, cand_funcs), encoding="utf-8"
            )

            passed_gate = False
            verdict = "FAIL"
            reason = ""
            feedback = ""
            gate_ms = 0.0
            turn_tool_ms = 0.0
            reused_worker = False
            tier = ""

            if arm in ("A", "A_VANILLA", "A_HEAD"):
                t0 = time.perf_counter()
                new_rep = _run_pytest_nodes(
                    task, work_dir, tmp_sub, f"{arm}_new_t{turn}", targets=cand_nodeids
                )
                new_ms = (time.perf_counter() - t0) * 1000.0
                turn_tool_ms += new_ms

                if new_rep["timed_out"] or new_rep["collection_errors"]:
                    # Revert broken support/funcs so next turn builds cleanly
                    support = prev_support
                    retained = prev_retained
                    target_path.write_text(
                        _render_test_file(base_text, support, retained), encoding="utf-8"
                    )
                    verdict = "FAIL"
                    reason = "TIMEOUT" if new_rep["timed_out"] else "COLLECTION_ERROR"
                    feedback = _format_pytest_failure_rich(rel_tf, new_rep)
                else:
                    passed_n, failed_n = _match_node_outcomes(
                        rel_tf, cand_names, dict(new_rep.get("nodes") or {})
                    )
                    passed_set = set(passed_n)
                    support = cand_support
                    retained = [(n, c) for n, c in cand_funcs if n in passed_set]

                    if failed_n:
                        verdict = "FAIL"
                        reason = f"NEW_FAILED({len(failed_n)}/{len(cand_names)})"
                        feedback = _format_pytest_failure_rich(rel_tf, new_rep)
                    elif arm in ("A", "A_VANILLA"):
                        verdict = "PASS"
                        reason = "ALL_PASSED"
                        passed_gate = True
                        feedback = (
                            f"PASS | scope=PYTEST_NEW({len(cand_names)}) "
                            f"| {new_ms:.0f}ms | ALL_PASSED"
                        )
                    else:
                        # Arm A_HEAD: all candidate tests passed NEW -> run OLD shadow
                        t1 = time.perf_counter()
                        analysis = analyze_repo_diff(work_dir, base_ref="HEAD")
                        tier = str(analysis.tier)
                        shadow_old = tmp_sub / f"a_head_shadow_t{turn}"
                        if shadow_old.exists():
                            shutil.rmtree(shadow_old, ignore_errors=True)
                        _build_old_shadow_dir(work_dir, "HEAD", analysis.patches, shadow_old)
                        old_rep = _run_pytest_nodes(
                            task,
                            work_dir,
                            tmp_sub,
                            f"a_head_old_t{turn}",
                            targets=cand_nodeids,
                            shadow_dir=shadow_old,
                        )
                        old_ms = (time.perf_counter() - t1) * 1000.0
                        gate_ms = old_ms
                        turn_tool_ms += old_ms
                        old_failed = (
                            old_rep["exit_code"] != 0
                            or bool(old_rep["collection_errors"])
                            or old_rep["timed_out"]
                        )
                        if old_failed:
                            verdict = "PASS"
                            reason = "OLD_FAILED"
                            passed_gate = True
                            feedback = (
                                f"PASS | scope=PYTEST_HEAD({len(cand_names)}) | "
                                f"{old_ms:.0f}ms | OLD_FAILED"
                            )
                        else:
                            verdict = "WEAK_ORACLE"
                            reason = "HEAD_DIFF_NOT_CAUGHT"
                            feedback = (
                                f"WEAK_ORACLE | scope=PYTEST_HEAD({len(cand_names)}) | "
                                f"{old_ms:.0f}ms | Tests passed on BOTH working tree (NEW) "
                                "and HEAD (OLD). Your test does not yet distinguish the bug "
                                "fix from the pre-diff code; add a concrete input and "
                                "assertion targeting the changed behavior in the git diff "
                                "so it passes on NEW and fails on HEAD."
                            )
            else:
                # Real DiffGuard v3.x (`C2` check_head=True, `C1` check_head=False)
                t0 = time.perf_counter()
                analysis = analyze_repo_diff(work_dir, base_ref="HEAD")
                tier = str(analysis.tier)
                res = pool.verify(
                    analysis,
                    test_file=rel_tf,
                    nodeids=cand_nodeids,
                    max_mutants=3,
                    timeout_sec=30.0,
                    check_head=(arm == "C2"),
                )
                gate_ms = (time.perf_counter() - t0) * 1000.0
                turn_tool_ms = gate_ms
                reused_worker = bool(res.get("reused_worker", False))
                verdict = str(res.get("verdict") or "FAIL")
                reason = str(res.get("reason") or "")
                feedback = format_delta_dsl(res)

                if arm == "C2":
                    passed_gate = (verdict == "PASS") or (
                        verdict == "WARN" and bool(res.get("old_catch_valid"))
                    )
                else:
                    passed_gate = (verdict == "PASS") or (
                        verdict == "WARN" and reason == "PURE_MUTATION_NO_APPLICABLE_MUTANTS"
                    )

                if passed_gate or verdict == "WEAK_ORACLE":
                    support = cand_support
                    retained = cand_funcs
                elif reason == "BASELINE_FAILED":
                    new_out = dict(res.get("new_outcomes") or {})
                    if new_out:
                        passed_n, _failed_n = _match_node_outcomes(rel_tf, cand_names, new_out)
                        passed_set = set(passed_n)
                        if passed_set:
                            support = cand_support
                            retained = [(n, c) for n, c in cand_funcs if n in passed_set]
                        else:
                            support = prev_support
                            retained = prev_retained
                    else:
                        support = prev_support
                        retained = prev_retained
                else:
                    # COLLECTION_ERROR / TIMEOUT -> revert to prior good state
                    support = prev_support
                    retained = prev_retained

            gate_ms_total += gate_ms
            total_tool_ms += turn_tool_ms
            turn_logs.append(
                {
                    "turn": turn,
                    "cand_count": len(cand_names),
                    "retained_count": len(retained),
                    "passed_gate": passed_gate,
                    "verdict": verdict,
                    "reason": reason,
                    "tier": tier,
                    "reused_worker": reused_worker,
                    "gate_ms": round(gate_ms, 1),
                    "turn_tool_ms": round(turn_tool_ms, 1),
                    "feedback": feedback[:1200],
                }
            )
            if passed_gate:
                break
            if turn < max_turns:
                kept_s = ", ".join(n for n, _ in retained) or "(none)"
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"Turn {turn + 1} repair. Currently passing tests: {kept_s}.\n"
                            f"Gate feedback:\n{feedback}\n\n"
                            "Return ONE fenced ```python ... ``` block with the complete updated "
                            "set of new helper/import lines and `def test_...()` functions "
                            "(you may fix failing tests and keep or strengthen passing ones)."
                        ),
                    }
                )

        # Symmetrically write accumulated passing tests before strict GT scoring
        if retained:
            target_path.write_text(
                _render_test_file(base_text, support, retained), encoding="utf-8"
            )
        else:
            target_path.write_text(base_text, encoding="utf-8")

        if turn_logs and not t1_info:
            t1_info = {"t1_status": "unknown"}

        if retained:
            gt = _evaluate_ground_truth(task, work_dir, tmp_sub, orig_nodeids)
        else:
            gt = {
                "bug_caught": False,
                "fixed_passed": False,
                "added_nodeids_count": 0,
                "caught_nodeids_count": 0,
                "gt_failure_category": "no_passing_tests",
            }
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    finally:
        pool.close()
        _cleanup_oss_workspace(task, work_dir)
        shutil.rmtree(tmp_sub, ignore_errors=True)

    wall_ms = round((time.perf_counter() - t_start) * 1000.0, 1)
    return {
        "task_id": task["task_id"],
        "repo": task["repo"],
        "tier": task.get("tier", "UNKNOWN"),
        "arm": arm,
        "dry_run": dry_run,
        "model": "mock-dry-run" if dry_run else model,
        "t1_status": str(t1_info.get("t1_status", "unknown")),
        "t1_caught": bool(t1_info.get("t1_caught", False)),
        "t1_new_passed": bool(t1_info.get("t1_new_passed", False)),
        "initial_prompt_chars": len(initial_prompt),
        "turns_used": turns_used,
        "retained_count": len(retained),
        "bug_caught": bool(gt["bug_caught"]),
        "fixed_passed": bool(gt["fixed_passed"]),
        "gt_failure_category": str(gt["gt_failure_category"]),
        "added_nodeids_count": int(gt["added_nodeids_count"]),
        "caught_nodeids_count": int(gt["caught_nodeids_count"]),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "prompt_cache_hit_tokens": cache_hit_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "cost_usd": round(cost_usd, 6),
        "gate_ms_total": round(gate_ms_total, 1),
        "total_tool_ms": round(total_tool_ms, 1),
        "wall_ms": wall_ms,
        "turn_logs": turn_logs,
        "error": error,
    }


def _wilson_ci(k: int, n: int, z: float = 1.959964) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    denom = 1.0 + z * z / n
    center = (p + z * z / (2.0 * n)) / denom
    half = z * math.sqrt((p * (1.0 - p) + z * z / (4.0 * n)) / n) / denom
    return (round(max(0.0, center - half), 4), round(min(1.0, center + half), 4))


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    xs = sorted(values)
    if len(xs) == 1:
        return round(xs[0], 1)
    idx = p * (len(xs) - 1)
    lo = int(math.floor(idx))
    hi = min(len(xs) - 1, lo + 1)
    frac = idx - lo
    return round(xs[lo] * (1.0 - frac) + xs[hi] * frac, 1)


def _exact_mcnemar_pvalue(n01: int, n10: int) -> float:
    n = n01 + n10
    if n == 0:
        return 1.0
    k = min(n01, n10)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / (2.0**n)
    return min(1.0, 2.0 * tail)


def _mcnemar_pair(
    records: list[dict[str, Any]],
    arm_a: str,
    arm_b: str,
) -> dict[str, Any]:
    map_a = {str(r["task_id"]): bool(r["bug_caught"]) for r in records if r.get("arm") == arm_a}
    map_b = {str(r["task_id"]): bool(r["bug_caught"]) for r in records if r.get("arm") == arm_b}
    common = sorted(set(map_a) & set(map_b))
    n00 = n01 = n10 = n11 = 0
    for tid in common:
        a_ok, b_ok = map_a[tid], map_b[tid]
        if a_ok and b_ok:
            n11 += 1
        elif a_ok and not b_ok:
            n10 += 1
        elif not a_ok and b_ok:
            n01 += 1
        else:
            n00 += 1
    n = len(common)
    ra = (n10 + n11) / n if n else 0.0
    rb = (n01 + n11) / n if n else 0.0
    return {
        "pair": f"{arm_a}_vs_{arm_b}",
        "n_pairs": n,
        "n00": n00,
        "n01_b_wins": n01,
        "n10_a_wins": n10,
        "n11": n11,
        "discordant": n01 + n10,
        "rate_a": round(ra, 4),
        "rate_b": round(rb, 4),
        "rate_diff_b_minus_a": round(rb - ra, 4),
        "p_value_exact_two_sided": round(_exact_mcnemar_pvalue(n01, n10), 6),
    }


def _summarize(records: list[dict[str, Any]], arms: list[str]) -> dict[str, Any]:
    arm_stats: dict[str, Any] = {}
    for arm in arms:
        rs = [r for r in records if r.get("arm") == arm]
        n = len(rs)
        if not n:
            continue
        caught = sum(1 for r in rs if r.get("bug_caught"))
        lo, hi = _wilson_ci(caught, n)
        turns = [float(r.get("turns_used", 0)) for r in rs]
        total_tok = sum(int(r.get("total_tokens", 0)) for r in rs)
        total_cache = sum(int(r.get("prompt_cache_hit_tokens", 0)) for r in rs)
        total_usd = sum(float(r.get("cost_usd", 0.0)) for r in rs)
        tools = [float(r.get("total_tool_ms", 0.0)) for r in rs]
        walls = [float(r.get("wall_ms", 0.0)) for r in rs]
        gates = [
            float(tl["gate_ms"])
            for r in rs
            for tl in (r.get("turn_logs") or [])
            if "gate_ms" in tl and float(tl["gate_ms"]) > 0
        ]
        # Funnel breakdown by Turn-1 outcome
        funnel: dict[str, dict[str, Any]] = {}
        for st in ("t1_caught", "t1_weak_oracle", "t1_new_failed"):
            sub = [r for r in rs if r.get("t1_status") == st]
            sc = sum(1 for r in sub if r.get("bug_caught"))
            funnel[st] = {
                "n": len(sub),
                "final_caught": sc,
                "rate": round(sc / len(sub), 4) if sub else 0.0,
            }
        # By repo & by tier
        by_repo: dict[str, dict[str, Any]] = {}
        for repo in sorted({str(r["repo"]) for r in rs}):
            sub = [r for r in rs if r["repo"] == repo]
            sc = sum(1 for r in sub if r.get("bug_caught"))
            by_repo[repo] = {"n": len(sub), "caught": sc, "rate": round(sc / len(sub), 4)}
        by_tier: dict[str, dict[str, Any]] = {}
        for tier in sorted({str(r.get("tier", "UNKNOWN")) for r in rs}):
            sub = [r for r in rs if str(r.get("tier", "UNKNOWN")) == tier]
            sc = sum(1 for r in sub if r.get("bug_caught"))
            by_tier[tier] = {"n": len(sub), "caught": sc, "rate": round(sc / len(sub), 4)}

        arm_stats[arm] = {
            "runs": n,
            "caught": caught,
            "catch_rate": round(caught / n, 4),
            "wilson_95ci": [lo, hi],
            "mean_turns": round(sum(turns) / n, 3),
            "total_tokens": total_tok,
            "mean_tokens": round(total_tok / n, 1),
            "prompt_cache_hit_tokens": total_cache,
            "est_uncached_usd": round(total_usd, 6),
            "est_rmb_upper": round(total_usd * USD_TO_RMB, 4),
            "tool_ms_p50": _percentile(tools, 0.50),
            "tool_ms_p95": _percentile(tools, 0.95),
            "gate_ms_p50": _percentile(gates, 0.50),
            "gate_ms_p95": _percentile(gates, 0.95),
            "wall_ms_p50": _percentile(walls, 0.50),
            "wall_ms_p95": _percentile(walls, 0.95),
            "exception_count": sum(1 for r in rs if r.get("error")),
            "gt_failure_categories": dict(
                sorted(Counter(str(r.get("gt_failure_category")) for r in rs).items())
            ),
            "t1_funnel": funnel,
            "by_repo": by_repo,
            "by_tier": by_tier,
        }

    mcnemar: dict[str, Any] = {}
    for a, b in (
        ("A_VANILLA", "C2"),
        ("A_VANILLA", "A"),
        ("A", "C2"),
        ("A", "A_HEAD"),
        ("A_HEAD", "C2"),
        ("A", "C1"),
        ("C1", "C2"),
    ):
        if a in arm_stats and b in arm_stats:
            mcnemar[f"{a}_vs_{b}"] = _mcnemar_pair(records, a, b)

    return {"arms": arm_stats, "mcnemar": mcnemar}


def _process_task(
    task: dict[str, Any],
    arms: list[str],
    *,
    shared_turn1_enabled: bool,
    done_keys: set[tuple[str, str]],
    dry_run: bool,
    model: str,
    base_url: str,
    api_key: str,
    temperature: float,
    max_turns: int,
    wt_root: Path,
    ledger: BudgetLedger,
    t1_cache: dict[str, dict[str, Any]],
    t1_cache_path: Path | None,
) -> list[dict[str, Any]]:
    needed_arms = [a for a in arms if (str(task["task_id"]), a) not in done_keys]
    if not needed_arms:
        return []

    out: list[dict[str, Any]] = []
    with httpx.Client(trust_env=False) as client:
        t1_entry: dict[str, Any] | None = None
        if shared_turn1_enabled and any(a != "A_VANILLA" for a in needed_arms):
            wt = _materialize_oss_workspace(task, wt_root, "t1")
            tmp_sub = Path(
                tempfile.mkdtemp(prefix=f"dg_stat_t1_{task['task_id']}_", dir=str(wt_root))
            )
            try:
                rel_tf = str(task["target_test_files"][0])
                target_path = wt / rel_tf
                base_text = target_path.read_text(encoding="utf-8", errors="replace")
                initial_prompt = _build_initial_prompt(task, wt)
                orig_col = _run_pytest_nodes(task, wt, tmp_sub, "orig_col", collect_only=True)
                orig_nodeids = set(orig_col.get("collected") or ())

                def _eval_cb(reply_txt: str) -> dict[str, Any]:
                    return _classify_t1_status(
                        task, wt, target_path, rel_tf, base_text, reply_txt, tmp_sub, orig_nodeids
                    )

                t1_entry = _get_or_gen_turn1(
                    task,
                    initial_prompt,
                    dry_run=dry_run,
                    model=model,
                    base_url=base_url,
                    api_key=api_key,
                    temperature=temperature,
                    ledger=ledger,
                    cache=t1_cache,
                    cache_path=t1_cache_path,
                    http_client=client if not dry_run else None,
                    t1_eval_cb=_eval_cb,
                )
            finally:
                _cleanup_oss_workspace(task, wt)
                shutil.rmtree(tmp_sub, ignore_errors=True)

        for arm in needed_arms:
            rec = _run_arm_episode(
                task,
                arm,
                shared_turn1=t1_entry,
                dry_run=dry_run,
                model=model,
                base_url=base_url,
                api_key=api_key,
                temperature=temperature,
                max_turns=max_turns,
                wt_root=wt_root,
                ledger=ledger,
                http_client=client if not dry_run else None,
            )
            out.append(rec)
            _log(
                f"[{rec['task_id']:20s} | {arm:6s}] t1={rec['t1_status']:14s} "
                f"caught={int(rec['bug_caught'])} turns={rec['turns_used']} "
                f"tok={rec['total_tokens']:5d} tool={rec['total_tool_ms']:6.0f}ms "
                f"wall={rec['wall_ms']:6.0f}ms"
                + (f" ERR={rec['error'][:80]}" if rec["error"] else "")
            )
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="Statistically powered DiffGuard v3.x benchmark.")
    parser.add_argument("--tasks-file", type=Path, default=DEFAULT_DEV_TASKS)
    parser.add_argument("--arms", default="A,A_HEAD,C2")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--model", default="deepseek-chat")
    parser.add_argument("--base-url", default="")
    parser.add_argument("--api-key-env", default="DIFFGUARD_LLM_API_KEY")
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--max-turns", type=int, default=3)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--max-budget-usd", type=float, default=0.45)
    parser.add_argument("--global-budget-usd", type=float, default=2.60)
    parser.add_argument("--ledger-path", type=Path, default=DEFAULT_LEDGER)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_STUDY_DIR / "run")
    parser.add_argument("--run-label", default="")
    parser.add_argument("--turn1-cache", type=Path, default=None)
    parser.add_argument("--independent-turn1", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    dotenv = _load_dotenv(REPO_ROOT / ".env")
    api_key = (
        os.environ.get(args.api_key_env)
        or dotenv.get(args.api_key_env, "")
        or os.environ.get("DEEPSEEK_API_KEY", "")
        or dotenv.get("DEEPSEEK_API_KEY", "")
    )
    base_url = (
        args.base_url
        or os.environ.get("DIFFGUARD_LLM_BASE_URL")
        or dotenv.get("DIFFGUARD_LLM_BASE_URL", "https://api.deepseek.com/v1")
    )
    if not args.dry_run and not api_key:
        print(f"ERROR: Missing API key ({args.api_key_env} / DEEPSEEK_API_KEY)", file=sys.stderr)
        return 2

    manifest = json.loads(args.tasks_file.read_text(encoding="utf-8"))
    tasks = [t for t in manifest["tasks"] if t.get("kind") == "oss"]
    if args.limit > 0:
        tasks = tasks[: args.limit]
    arms = [a.strip() for a in args.arms.split(",") if a.strip()]
    run_label = args.run_label or args.out_dir.name

    args.out_dir.mkdir(parents=True, exist_ok=True)
    out_file = args.out_dir / ("dry_run_results.json" if args.dry_run else "results.json")
    sum_file = args.out_dir / ("dry_run_summary.json" if args.dry_run else "summary.json")

    results: list[dict[str, Any]] = []
    done_keys: set[tuple[str, str]] = set()
    if args.resume and not args.dry_run and out_file.is_file():
        prev = json.loads(out_file.read_text(encoding="utf-8"))
        for r in prev.get("results") or []:
            if not r.get("error"):
                results.append(r)
                done_keys.add((str(r["task_id"]), str(r["arm"])))
        _log(f"Resumed {len(results)} completed runs from {out_file}")

    ledger = BudgetLedger(
        args.ledger_path,
        run_label=run_label,
        max_run_usd=args.max_budget_usd,
        global_budget_usd=args.global_budget_usd,
        dry_run=args.dry_run,
    )
    t1_cache = _load_turn1_cache(args.turn1_cache) if not args.dry_run else {}
    wt_root = REPO_ROOT.parent / ".tmp_v3_work" / f"stat_wt_{os.getpid()}"
    wt_root.mkdir(parents=True, exist_ok=True)
    results_lock = threading.Lock()
    t0 = time.perf_counter()

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
            futs = {
                ex.submit(
                    _process_task,
                    task,
                    arms,
                    shared_turn1_enabled=(not args.independent_turn1),
                    done_keys=done_keys,
                    dry_run=args.dry_run,
                    model=args.model,
                    base_url=base_url,
                    api_key=api_key,
                    temperature=args.temperature,
                    max_turns=args.max_turns,
                    wt_root=wt_root,
                    ledger=ledger,
                    t1_cache=t1_cache,
                    t1_cache_path=args.turn1_cache if not args.dry_run else None,
                ): task["task_id"]
                for task in tasks
            }
            for fut in concurrent.futures.as_completed(futs):
                tid = futs[fut]
                try:
                    task_recs = fut.result()
                except Exception as exc:
                    _log(f"[{tid}] TASK_ERROR: {type(exc).__name__}: {exc}")
                    continue
                if not task_recs:
                    continue
                with results_lock:
                    results.extend(task_recs)
                    _atomic_write_json(
                        out_file,
                        {
                            "run_label": run_label,
                            "model": "mock-dry-run" if args.dry_run else args.model,
                            "shared_turn1": not args.independent_turn1,
                            "run_spent_usd": round(ledger.run_spent_usd, 6),
                            "global_spent_usd": round(ledger.global_spent_usd, 6),
                            "results": results,
                        },
                    )

        summary = _summarize(results, arms)
        summary["meta"] = {
            "run_label": run_label,
            "tasks_count": len(tasks),
            "arms": arms,
            "shared_turn1": not args.independent_turn1,
            "elapsed_sec": round(time.perf_counter() - t0, 1),
            "run_spent_usd": round(ledger.run_spent_usd, 6),
            "run_est_rmb_upper": round(ledger.run_spent_usd * USD_TO_RMB, 4),
            "global_spent_usd": round(ledger.global_spent_usd, 6),
            "global_est_rmb_upper": round(ledger.global_spent_usd * USD_TO_RMB, 4),
        }
        _atomic_write_json(sum_file, summary)
        _log(f"\n=== SUMMARY ({run_label}) ===")
        _log(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0
    finally:
        for repo_dir in REPOS_DIR.iterdir():
            if repo_dir.is_dir():
                _run(["git", "worktree", "prune"], cwd=repo_dir, timeout=20)
        shutil.rmtree(wt_root, ignore_errors=True)
        parent = wt_root.parent
        if parent.is_dir() and not any(parent.iterdir()):
            shutil.rmtree(parent, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
