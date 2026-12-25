"""Fair 4-arm benchmark harness for DiffGuard v3.0 (shared slicer, granular AST retention).

Arms (identical model, temperature=0, max_turns=3, rep=1, shared common harness):
  - A      (pytest_only):      Native pytest on NEW only.
  - A_HEAD (pytest_plus_head): Native pytest on NEW + equivalent HEAD counterfactual run
                               (isolates the pure "can see OLD" information advantage).
  - C1     (v3_pure_mutation): DiffGuard v3.0 with check_head=False (Tier-1 mutants +
                               NO_ASSERTION + 1-hop repair_context; tests new-feature gen).
  - C2     (v3_full_bugfix):   Full DiffGuard v3.0 (HEAD counterfactual + fake-fail guard +
                               Tier-1 mutants + NO_ASSERTION + 1-hop repair_context).

Strictly standalone: never imports `run_v2_benchmark.py` and never modifies historical results.
"""

from __future__ import annotations

import argparse
import ast
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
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
DEFAULT_V2_TASKS = REPO_ROOT / "benchmarks" / "v2_tasks.json"
DEFAULT_HOLDOUT_TASKS = REPO_ROOT / "benchmarks" / "tasks_v3_holdout.json"
DEFAULT_OUT_DIR = REPO_ROOT / "benchmarks" / "results" / "v3_eval"
CODE_BLOCK_RE = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)

MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "deepseek-chat": (0.27, 1.10),
    "deepseek-reasoner": (0.55, 2.19),
    "gpt-4o": (2.50, 10.00),
    "gpt-4o-mini": (0.15, 0.60),
}
DEFAULT_PRICING = (0.27, 1.10)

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
    "            self.col_errs.append(str(report.longrepr)[:300])\n"
    "    def pytest_runtest_logreport(self, report):\n"
    "        e = self.nodes.setdefault(report.nodeid, {})\n"
    "        oc = report.outcome\n"
    "        if hasattr(report, 'wasxfail'):\n"
    "            oc = 'xfailed' if report.skipped else ('xpassed' if report.passed else oc)\n"
    "        e[report.when] = oc\n"
    "        if oc == 'failed':\n"
    "            e[f'{report.when}_error'] = str(report.longrepr)[:240]\n"
    "p = _P()\n"
    "rc = int(pytest.main(args, plugins=[p]))\n"
    "out_path.write_text(json.dumps({"
    "'exit_code': rc, 'collected': p.collected, 'collection_errors': p.col_errs, "
    "'nodes': p.nodes}), encoding='utf-8')\n"
)

# Deterministic $0.00 mock responses for `--dry-run`:
# Turn 1 submits a weak test (passes NEW & OLD); Turn 2 submits a strong catching test.
_MOCK_RESPONSES: dict[str, list[str]] = {
    "packaging_f91ea793": [
        "```python\n"
        "from packaging.markers import InvalidMarker\n\n"
        "def test_dry_weak_marker_type():\n"
        "    err = InvalidMarker('oops')\n"
        "    assert isinstance(err, ValueError)\n"
        "```",
        "```python\n"
        "from packaging.markers import InvalidMarker\n\n"
        "def test_dry_lazy_marker_message():\n"
        "    class Msg:\n"
        "        text = 'before'\n"
        "        def __str__(self):\n"
        "            return self.text\n"
        "    m = Msg()\n"
        "    err = InvalidMarker(m)\n"
        "    m.text = 'after'\n"
        "    assert err.message == 'after'\n"
        "```",
    ],
    "rich_73ee8232": [
        "```python\n"
        "from rich.cells import cell_len\n\n"
        "def test_dry_weak_ascii_cell():\n"
        "    assert cell_len('A') == 1\n"
        "```",
        "```python\n"
        "from rich.cells import cell_len\n\n"
        "def test_dry_nerd_font_cell():\n"
        "    assert cell_len('\\U000f024d') == 1\n"
        "```",
    ],
}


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


def _materialize_oss_workspace(task: dict[str, Any], wt_root: Path) -> Path:
    repo_path = REPOS_DIR / str(task["repo"])
    sha = str(task["commit_sha"])
    wt = wt_root / f"{task['task_id']}_{os.getpid()}_{int(time.time() * 1000)}"
    if wt.exists():
        _run(["git", "worktree", "remove", "--force", str(wt)], cwd=repo_path, timeout=30)
        shutil.rmtree(wt, ignore_errors=True)
    _run(["git", "worktree", "add", "--detach", str(wt), f"{sha}~1"], cwd=repo_path, timeout=60)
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
            [(res.stdout + "\n" + res.stderr).strip()[-300:]] if res.returncode == 2 else []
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


def _retain_passing_functions(
    task: dict[str, Any],
    work_dir: Path,
    target_path: Path,
    rel_tf: str,
    base_text: str,
    support: list[str],
    existing_funcs: list[tuple[str, str]],
    new_funcs: list[tuple[str, str]],
    tmp_sub: Path,
    turn: int,
) -> tuple[list[tuple[str, str]], list[str], list[str], str, float]:
    """Granular per-function AST retention: keep passing `def test_*`, drop only failing ones."""
    merged: dict[str, tuple[str, str]] = {n: (n, c) for n, c in existing_funcs}
    for n, c in new_funcs:
        merged[n] = (n, c)
    all_funcs = list(merged.values())
    if not new_funcs:
        return existing_funcs, [], [], "NO_NEW_TEST_FUNCTIONS", 0.0

    target_path.write_text(_render_test_file(base_text, support, all_funcs), encoding="utf-8")
    new_names = [n for n, _ in new_funcs]
    targets = [f"{rel_tf}::{n}" for n in new_names]
    t0 = time.perf_counter()
    rep = _run_pytest_nodes(task, work_dir, tmp_sub, f"retain_t{turn}", targets=targets)
    retention_pytest_ms = (time.perf_counter() - t0) * 1000.0

    if rep["collection_errors"] or rep["timed_out"]:
        # Revert only this turn's functions; keep previously retained functions intact!
        target_path.write_text(
            _render_test_file(base_text, support, existing_funcs), encoding="utf-8"
        )
        err = (
            "timeout"
            if rep["timed_out"]
            else "; ".join(str(e)[:180] for e in rep["collection_errors"][:2])
        )
        return existing_funcs, [], new_names, f"COLLECTION_ERROR: {err}", retention_pytest_ms

    nodes: dict[str, dict[str, Any]] = dict(rep.get("nodes") or {})
    kept_names: list[str] = []
    dropped_names: list[str] = []
    fail_notes: list[str] = []
    base_name = Path(rel_tf).name
    for n in new_names:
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
            kept_names.append(n)
        else:
            dropped_names.append(n)
            for nid, info in matched:
                for ph in ("setup", "call", "teardown"):
                    if info.get(ph) == "failed":
                        err_txt = " ".join(str(info.get(f"{ph}_error") or "").splitlines())[:180]
                        fail_notes.append(f"{nid} [{ph}]: {err_txt}")
                        break
                if fail_notes:
                    break

    retained_map = {n: (n, c) for n, c in existing_funcs}
    for n, c in new_funcs:
        if n in kept_names:
            retained_map[n] = (n, c)
    retained_funcs = list(retained_map.values())
    target_path.write_text(_render_test_file(base_text, support, retained_funcs), encoding="utf-8")
    return (
        retained_funcs,
        kept_names,
        dropped_names,
        " | ".join(fail_notes[:2]),
        retention_pytest_ms,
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
) -> dict[str, Any]:
    fixed_rep = _run_pytest_nodes(task, work_dir, tmp_sub, "gt_fixed")
    rc_fixed = int(fixed_rep["exit_code"])
    fixed_passed = (
        rc_fixed == 0 and not fixed_rep["timed_out"] and not fixed_rep["collection_errors"]
    )
    shadow_old = tmp_sub / "gt_shadow_old"
    analysis = analyze_repo_diff(work_dir, base_ref="HEAD")
    _build_old_shadow_dir(work_dir, "HEAD", analysis.patches, shadow_old)
    buggy_rep = _run_pytest_nodes(task, work_dir, tmp_sub, "gt_buggy", shadow_dir=shadow_old)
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
    timeout_sec: float,
) -> tuple[str, int, int]:
    url = base_url.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    body = {"model": model, "temperature": temperature, "messages": messages}
    backoffs = (2.0, 5.0)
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
            )
        except (httpx.TimeoutException, httpx.ConnectError) as exc:
            last_exc = exc
            if attempt < len(backoffs):
                time.sleep(backoffs[attempt])
                continue
            raise
    assert last_exc is not None
    raise last_exc


def _mock_llm(task_id: str, turn: int, messages: list[dict[str, str]]) -> tuple[str, int, int]:
    seq = _MOCK_RESPONSES.get(task_id) or [
        "```python\ndef test_dry_placeholder():\n    assert True\n```",
    ]
    reply = seq[min(turn - 1, len(seq) - 1)]
    p_tok = sum(len(m["content"]) for m in messages) // 4
    c_tok = len(reply) // 4
    return reply, p_tok, c_tok


def _run_gate_for_arm(
    arm: str,
    task: dict[str, Any],
    work_dir: Path,
    rel_tf: str,
    retained_funcs: list[tuple[str, str]],
    dropped_names: list[str],
    fail_notes: str,
    retention_pytest_ms: float,
    tmp_sub: Path,
    pool: DaemonPool,
    turn: int,
) -> tuple[bool, str, float, dict[str, Any]]:
    nodeids = [f"{rel_tf}::{n}" for n, _ in retained_funcs]
    if not nodeids:
        msg = f"NO_PASSING_TESTS | dropped={dropped_names} | {fail_notes}"
        gate_ms = retention_pytest_ms if arm == "A" else 0.0
        meta: dict[str, Any] = {
            "verdict": "FAIL",
            "reason": "NO_PASSING_TESTS",
            "scope": "NO_PASSING_TESTS(0)",
            "reused_worker": False,
            "tier": "",
        }
        return False, msg, gate_ms, meta

    if arm == "A":
        scope = f"PYTEST_NEW({len(nodeids)})"
        if dropped_names:
            msg = f"PARTIAL_RETAINED({len(nodeids)}) | dropped={dropped_names} | {fail_notes}"
            return (
                False,
                msg,
                retention_pytest_ms,
                {
                    "verdict": "FAIL",
                    "reason": "PARTIAL_RETAINED",
                    "scope": scope,
                    "reused_worker": False,
                    "tier": "",
                },
            )
        return (
            True,
            f"PASS | scope={scope} | {retention_pytest_ms:.0f}ms | ALL_PASSED",
            retention_pytest_ms,
            {
                "verdict": "PASS",
                "reason": "ALL_PASSED",
                "scope": scope,
                "reused_worker": False,
                "tier": "",
            },
        )

    if arm == "A_HEAD":
        t0 = time.perf_counter()
        analysis = analyze_repo_diff(work_dir, base_ref="HEAD")
        shadow_old = tmp_sub / f"a_head_shadow_t{turn}"
        _build_old_shadow_dir(work_dir, "HEAD", analysis.patches, shadow_old)
        old_rep = _run_pytest_nodes(
            task,
            work_dir,
            tmp_sub,
            f"a_head_old_t{turn}",
            targets=nodeids,
            shadow_dir=shadow_old,
        )
        old_failed = (
            old_rep["exit_code"] != 0 or bool(old_rep["collection_errors"]) or old_rep["timed_out"]
        )
        ms = (time.perf_counter() - t0) * 1000.0
        scope = f"PYTEST_HEAD({len(nodeids)})"
        if old_failed:
            return (
                True,
                f"PASS | scope={scope} | {ms:.0f}ms | OLD_FAILED",
                ms,
                {
                    "verdict": "PASS",
                    "reason": "OLD_FAILED",
                    "scope": scope,
                    "reused_worker": False,
                    "tier": str(analysis.tier),
                },
            )
        dsl = (
            f"WEAK_ORACLE | scope={scope} | {ms:.0f}ms | "
            "Tests passed on BOTH working tree (NEW) and HEAD (OLD). "
            "Your test does not yet distinguish the bug fix from the pre-diff code; "
            "add a concrete input and assertion targeting the changed behavior in the git diff "
            "so it passes on NEW and fails on HEAD."
        )
        if dropped_names and fail_notes:
            dsl = f"{dsl} | dropped={fail_notes[:180]}"
        return (
            False,
            dsl,
            ms,
            {
                "verdict": "WEAK_ORACLE",
                "reason": "HEAD_DIFF_NOT_CAUGHT",
                "scope": scope,
                "reused_worker": False,
                "tier": str(analysis.tier),
            },
        )

    # Arms C1 (check_head=False) & C2 (check_head=True)
    t0 = time.perf_counter()
    analysis = analyze_repo_diff(work_dir, base_ref="HEAD")
    res = pool.verify(
        analysis,
        test_file=rel_tf,
        nodeids=nodeids,
        max_mutants=3,
        timeout_sec=30.0,
        check_head=(arm == "C2"),
    )
    ms = (time.perf_counter() - t0) * 1000.0
    verdict = str(res.get("verdict") or "")
    reason = str(res.get("reason") or "")
    dsl = format_delta_dsl(res)
    if arm == "C2":
        passed_gate = (verdict == "PASS") or (
            verdict == "WARN" and bool(res.get("old_catch_valid"))
        )
    else:
        passed_gate = (verdict == "PASS") or (
            verdict == "WARN" and reason == "PURE_MUTATION_NO_APPLICABLE_MUTANTS"
        )
    if dropped_names and fail_notes and not passed_gate:
        dsl = f"{dsl} | dropped={fail_notes[:180]}"
    return (
        passed_gate,
        dsl,
        ms,
        {
            "verdict": verdict,
            "reason": reason,
            "scope": str(res.get("scope") or ""),
            "reused_worker": bool(res.get("reused_worker", False)),
            "tier": str(analysis.tier),
        },
    )


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp_path, path)


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    xs = sorted(values)
    if len(xs) == 1:
        return round(xs[0], 2)
    idx = p * (len(xs) - 1)
    lo = int(math.floor(idx))
    hi = min(len(xs) - 1, lo + 1)
    frac = idx - lo
    return round(xs[lo] * (1.0 - frac) + xs[hi] * frac, 2)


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
    task_ids: set[str] | None = None,
) -> dict[str, Any]:
    map_a: dict[str, bool] = {}
    map_b: dict[str, bool] = {}
    for r in records:
        tid = str(r["task_id"])
        if task_ids is not None and tid not in task_ids:
            continue
        if r.get("arm") == arm_a:
            map_a[tid] = bool(r.get("bug_caught"))
        elif r.get("arm") == arm_b:
            map_b[tid] = bool(r.get("bug_caught"))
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
    n_pairs = len(common)
    rate_a = (n10 + n11) / n_pairs if n_pairs else 0.0
    rate_b = (n01 + n11) / n_pairs if n_pairs else 0.0
    return {
        "pair": f"{arm_a}_vs_{arm_b}",
        "n_pairs": n_pairs,
        "n00": n00,
        "n01_b_wins": n01,
        "n10_a_wins": n10,
        "n11": n11,
        "discordant": n01 + n10,
        "rate_a": round(rate_a, 4),
        "rate_b": round(rate_b, 4),
        "rate_diff_b_minus_a": round(rate_b - rate_a, 4),
        "p_value_exact_two_sided": round(_exact_mcnemar_pvalue(n01, n10), 6),
    }


def _summarize_slice(
    records: list[dict[str, Any]],
    arms: list[str],
    task_ids: set[str] | None = None,
) -> dict[str, Any]:
    filtered = [r for r in records if task_ids is None or str(r["task_id"]) in task_ids]
    arm_stats: dict[str, Any] = {}
    for arm in arms:
        rs = [r for r in filtered if r.get("arm") == arm]
        n = len(rs)
        if n == 0:
            continue
        caught = sum(1 for r in rs if r.get("bug_caught"))
        fixed_ok = sum(1 for r in rs if r.get("fixed_passed"))
        turns = [float(r.get("turns_used", 0)) for r in rs]
        toks = [float(r.get("total_tokens", 0)) for r in rs]
        total_tok = int(sum(toks))
        total_cost = sum(float(r.get("cost_usd", 0.0)) for r in rs)
        total_tool_list = [float(r.get("total_tool_ms", r.get("tool_elapsed_ms", 0.0))) for r in rs]
        wall_list = [
            float(r.get("wall_ms", float(r.get("wall_elapsed_sec", 0.0)) * 1000.0)) for r in rs
        ]
        gate_all: list[float] = []
        gate_cold: list[float] = []
        gate_hot: list[float] = []
        warn_stops = 0
        pass_stops = 0
        rollback_turns = 0
        dropped_funcs = 0
        cats: dict[str, int] = {}
        for r in rs:
            cat = str(r.get("gt_failure_category") or "unknown")
            cats[cat] = cats.get(cat, 0) + 1
            rollback_turns += int(r.get("rollback_or_drop_turns", 0))
            dropped_funcs += int(r.get("dropped_funcs_total", 0))
            tlogs = list(r.get("turn_logs") or [])
            for tl in tlogs:
                if "gate_ms" not in tl:
                    continue
                gms = float(tl["gate_ms"])
                gate_all.append(gms)
                if bool(tl.get("reused_worker", False)):
                    gate_hot.append(gms)
                else:
                    gate_cold.append(gms)
            if tlogs and bool(tlogs[-1].get("passed_gate")):
                lv = str(tlogs[-1].get("verdict") or "")
                if lv == "WARN":
                    warn_stops += 1
                elif lv == "PASS":
                    pass_stops += 1
        arm_stats[arm] = {
            "runs": n,
            "caught": caught,
            "catch_rate": round(caught / n, 4),
            "fixed_passed": fixed_ok,
            "mean_turns": round(sum(turns) / n, 3),
            "total_tokens": total_tok,
            "mean_tokens": round(total_tok / n, 1),
            "total_cost_usd": round(total_cost, 6),
            "mean_cost_usd": round(total_cost / n, 6),
            "total_tool_ms_p50": _percentile(total_tool_list, 0.50),
            "total_tool_ms_p95": _percentile(total_tool_list, 0.95),
            "total_tool_ms_mean": round(sum(total_tool_list) / n, 1),
            "gate_ms_all_p50": _percentile(gate_all, 0.50),
            "gate_ms_all_p95": _percentile(gate_all, 0.95),
            "gate_ms_cold_first_p50": _percentile(gate_cold, 0.50),
            "gate_ms_cold_first_p95": _percentile(gate_cold, 0.95),
            "gate_ms_cold_first_count": len(gate_cold),
            "gate_ms_hot_reuse_p50": _percentile(gate_hot, 0.50),
            "gate_ms_hot_reuse_p95": _percentile(gate_hot, 0.95),
            "gate_ms_hot_reuse_count": len(gate_hot),
            "wall_ms_p50": _percentile(wall_list, 0.50),
            "wall_ms_p95": _percentile(wall_list, 0.95),
            "wall_ms_mean": round(sum(wall_list) / n, 1),
            "exception_count": sum(1 for r in rs if r.get("error")),
            "rollback_or_drop_turns_total": rollback_turns,
            "dropped_funcs_total": dropped_funcs,
            "pass_stop_count": pass_stops,
            "warn_stop_count": warn_stops,
            "gt_failure_categories": cats,
        }
    mcnemar: dict[str, Any] = {}
    for a, b in (("A", "C2"), ("A_HEAD", "C2"), ("A", "C1"), ("A_HEAD", "C1"), ("C1", "C2")):
        if a in arm_stats and b in arm_stats:
            mcnemar[f"{a}_vs_{b}"] = _mcnemar_pair(filtered, a, b)
    return {"arms": arm_stats, "mcnemar": mcnemar}


def _run_single(
    task: dict[str, Any],
    arm: str,
    *,
    dry_run: bool,
    model: str,
    base_url: str,
    api_key: str,
    temperature: float,
    max_turns: int,
    wt_root: Path,
    budget_state: dict[str, float],
    max_budget_usd: float,
    http_client: httpx.Client | None,
) -> dict[str, Any]:
    t_start = time.perf_counter()
    work_dir = _materialize_oss_workspace(task, wt_root)
    tmp_sub = Path(tempfile.mkdtemp(prefix=f"dg_v3_run_{task['task_id']}_{arm}_", dir=str(wt_root)))
    pool = DaemonPool(sys.executable, neutral_dir=tmp_sub / "neutral")
    rel_tf = str(task["target_test_files"][0])
    target_path = work_dir / rel_tf
    base_text = target_path.read_text(encoding="utf-8", errors="replace")
    support: list[str] = []
    retained: list[tuple[str, str]] = []
    prompt_tokens = 0
    completion_tokens = 0
    cost_usd = 0.0
    turns_used = 0
    retention_pytest_ms_total = 0.0
    gate_ms_total = 0.0
    total_tool_ms = 0.0
    rollback_or_drop_turns = 0
    dropped_funcs_total = 0
    turn_logs: list[dict[str, Any]] = []
    initial_prompt = ""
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
        initial_prompt = _build_initial_prompt(task, work_dir)
        last_feedback = ""

        for turn in range(1, max_turns + 1):
            turns_used = turn
            if turn == 1:
                msgs = [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": initial_prompt},
                ]
            else:
                kept_s = ", ".join(n for n, _ in retained) or "(none)"
                msgs = [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": initial_prompt},
                    {
                        "role": "user",
                        "content": (
                            f"Turn {turn} micro-repair. Already retained passing tests: {kept_s}.\n"
                            f"Gate feedback: {last_feedback}\n"
                            "Return ONLY new/fixed `def test_...()` function(s) in a python fence."
                        ),
                    },
                ]

            if dry_run:
                reply, p_tok, c_tok = _mock_llm(str(task["task_id"]), turn, msgs)
            else:
                if budget_state["spent_usd"] >= max_budget_usd:
                    error = f"BUDGET_CAP_REACHED:${budget_state['spent_usd']:.4f}"
                    break
                assert http_client is not None
                reply, p_tok, c_tok = _call_llm(
                    http_client, base_url, api_key, model, temperature, msgs, 90.0
                )
            prompt_tokens += p_tok
            completion_tokens += c_tok
            t_cost = 0.0 if dry_run else _estimate_cost_usd(model, p_tok, c_tok)
            cost_usd += t_cost
            budget_state["spent_usd"] += t_cost

            code = _extract_code_block(reply)
            new_sup, new_funcs, syn_err = _split_candidate_block(code)
            if syn_err:
                rollback_or_drop_turns += 1
                last_feedback = syn_err
                turn_logs.append(
                    {
                        "turn": turn,
                        "passed_gate": False,
                        "verdict": "SYNTAX_ERROR",
                        "reason": syn_err,
                        "feedback": syn_err,
                    }
                )
                continue

            for s in new_sup:
                if s not in support:
                    support.append(s)

            retained, kept_n, dropped_n, fail_notes, retention_ms = _retain_passing_functions(
                task,
                work_dir,
                target_path,
                rel_tf,
                base_text,
                support,
                retained,
                new_funcs,
                tmp_sub,
                turn,
            )
            if dropped_n or fail_notes.startswith("COLLECTION_ERROR"):
                rollback_or_drop_turns += 1
                dropped_funcs_total += len(dropped_n)
            passed_gate, dsl, gate_ms, meta = _run_gate_for_arm(
                arm,
                task,
                work_dir,
                rel_tf,
                retained,
                dropped_n,
                fail_notes,
                retention_ms,
                tmp_sub,
                pool,
                turn,
            )
            turn_tool_ms = retention_ms if arm == "A" else (retention_ms + gate_ms)
            retention_pytest_ms_total += retention_ms
            gate_ms_total += gate_ms
            total_tool_ms += turn_tool_ms
            last_feedback = dsl
            turn_logs.append(
                {
                    "turn": turn,
                    "kept": kept_n,
                    "dropped": dropped_n,
                    "passed_gate": passed_gate,
                    "verdict": meta["verdict"],
                    "reason": meta["reason"],
                    "scope": meta["scope"],
                    "tier": meta["tier"],
                    "reused_worker": meta["reused_worker"],
                    "retention_pytest_ms": round(retention_ms, 1),
                    "gate_ms": round(gate_ms, 1),
                    "turn_tool_ms": round(turn_tool_ms, 1),
                    "dsl": dsl,
                }
            )
            if passed_gate and retained:
                break

        gt = _evaluate_ground_truth(task, work_dir, tmp_sub, orig_nodeids)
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
        "arm": arm,
        "dry_run": dry_run,
        "model": "mock-dry-run" if dry_run else model,
        "initial_prompt_chars": len(initial_prompt),
        "turns_used": turns_used,
        "bug_caught": bool(gt["bug_caught"]),
        "fixed_passed": bool(gt["fixed_passed"]),
        "gt_failure_category": str(gt["gt_failure_category"]),
        "added_nodeids_count": int(gt["added_nodeids_count"]),
        "caught_nodeids_count": int(gt["caught_nodeids_count"]),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "cost_usd": round(cost_usd, 6),
        "retention_pytest_ms_total": round(retention_pytest_ms_total, 1),
        "gate_ms_total": round(gate_ms_total, 1),
        "total_tool_ms": round(total_tool_ms, 1),
        "tool_elapsed_ms": round(total_tool_ms, 1),
        "wall_ms": wall_ms,
        "wall_elapsed_sec": round(wall_ms / 1000.0, 3),
        "rollback_or_drop_turns": rollback_or_drop_turns,
        "dropped_funcs_total": dropped_funcs_total,
        "turn_logs": turn_logs,
        "error": error,
    }


def _estimate_suite_cost(tasks: list[dict[str, Any]], label: str, wt_root: Path) -> dict[str, Any]:
    chars_list: list[int] = []
    for t in tasks:
        wt = _materialize_oss_workspace(t, wt_root)
        try:
            p = _build_initial_prompt(t, wt)
            chars_list.append(len(p))
        finally:
            _cleanup_oss_workspace(t, wt)
    mean_chars = sum(chars_list) / max(1, len(chars_list))
    # Approximate token math for deepseek-chat ($0.27/1M in, $1.10/1M out):
    # System prompt (~320c) + initial prompt (~mean_chars) -> ~1 token per 3.7 chars.
    in_tok_turn1 = (mean_chars + 320.0) / 3.7
    out_tok_turn = 260.0
    in_tok_repair = in_tok_turn1 + 140.0
    avg_turns = 1.65
    avg_in = in_tok_turn1 + (avg_turns - 1.0) * in_tok_repair
    avg_out = avg_turns * out_tok_turn
    max_in = in_tok_turn1 + 2.0 * in_tok_repair
    max_out = 3.0 * out_tok_turn
    n_runs = len(tasks) * 4
    avg_cost = n_runs * _estimate_cost_usd("deepseek-chat", int(avg_in), int(avg_out))
    max_cost = n_runs * _estimate_cost_usd("deepseek-chat", int(max_in), int(max_out))
    return {
        "suite": label,
        "tasks": len(tasks),
        "runs_4arm": n_runs,
        "mean_prompt_chars": round(mean_chars, 1),
        "est_tokens_avg": int(n_runs * (avg_in + avg_out)),
        "est_tokens_max3": int(n_runs * (max_in + max_out)),
        "est_usd_avg": round(avg_cost, 4),
        "est_usd_max3": round(max_cost, 4),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fair 4-arm DiffGuard v3.0 benchmark runner.")
    parser.add_argument("--tasks-file", type=Path, default=DEFAULT_V2_TASKS)
    parser.add_argument("--arms", default="A,A_HEAD,C1,C2")
    parser.add_argument("--tasks", default="", help="Comma-separated task_id filter.")
    parser.add_argument("--model", default="deepseek-chat")
    parser.add_argument("--base-url", default="")
    parser.add_argument("--api-key-env", default="DEEPSEEK_API_KEY")
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--max-turns", type=int, default=3)
    parser.add_argument("--max-budget-usd", type=float, default=1.0)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--resume", action="store_true", help="Resume from existing results.json.")
    parser.add_argument("--dry-run", action="store_true", help="Zero-LLM mock verification.")
    parser.add_argument("--estimate-cost", action="store_true", help="Estimate v2+holdout cost.")
    parser.add_argument(
        "--summarize-only",
        action="store_true",
        help="Summarize v3_oss20 + v3_holdout12 + 2026-only slice + combined McNemar.",
    )
    parser.add_argument("--oss20-dir", type=Path, default=REPO_ROOT / "benchmarks/results/v3_oss20")
    parser.add_argument(
        "--holdout12-dir", type=Path, default=REPO_ROOT / "benchmarks/results/v3_holdout12"
    )
    args = parser.parse_args()

    if args.summarize_only:
        arms = [a.strip() for a in args.arms.split(",") if a.strip()]
        oss_data = json.loads((args.oss20_dir / "results.json").read_text(encoding="utf-8"))
        ho_data = json.loads((args.holdout12_dir / "results.json").read_text(encoding="utf-8"))
        ho_manifest = json.loads(DEFAULT_HOLDOUT_TASKS.read_text(encoding="utf-8"))
        ho_2026_ids = {
            str(t["task_id"])
            for t in ho_manifest["tasks"]
            if str(t.get("commit_date", "")).startswith("2026-")
        }
        oss_recs = list(oss_data["results"])
        ho_recs = list(ho_data["results"])
        combined_recs = oss_recs + ho_recs
        combined_mcnemar = {
            f"{a}_vs_{b}": _mcnemar_pair(combined_recs, a, b)
            for a, b in (("A", "C2"), ("A_HEAD", "C2"), ("A", "C1"), ("A_HEAD", "C1"), ("C1", "C2"))
        }
        summary = {
            "v3_oss20": _summarize_slice(oss_recs, arms),
            "v3_holdout12": _summarize_slice(ho_recs, arms),
            "v3_holdout_2026_only": _summarize_slice(ho_recs, arms, task_ids=ho_2026_ids),
            "combined_32_mcnemar": combined_mcnemar,
            "spent_usd_oss20": oss_data.get("spent_usd", 0.0),
            "spent_usd_holdout12": ho_data.get("spent_usd", 0.0),
            "spent_usd_total": round(
                float(oss_data.get("spent_usd", 0.0)) + float(ho_data.get("spent_usd", 0.0)), 6
            ),
            "holdout_2026_task_ids": sorted(ho_2026_ids),
        }
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0

    wt_root = REPO_ROOT.parent / ".tmp_v3_work" / "bench_wt"
    wt_root.mkdir(parents=True, exist_ok=True)
    try:
        if args.estimate_cost:
            v2_tasks = [
                t
                for t in json.loads(DEFAULT_V2_TASKS.read_text(encoding="utf-8"))["tasks"]
                if t.get("kind") == "oss"
            ]
            out_est = [_estimate_suite_cost(v2_tasks, "v2_20_oss", wt_root)]
            if DEFAULT_HOLDOUT_TASKS.is_file():
                ho_tasks = list(
                    json.loads(DEFAULT_HOLDOUT_TASKS.read_text(encoding="utf-8"))["tasks"]
                )
                out_est.append(_estimate_suite_cost(ho_tasks, f"holdout_{len(ho_tasks)}", wt_root))
            print(json.dumps(out_est, indent=2, ensure_ascii=False))
            return 0

        dotenv = _load_dotenv(REPO_ROOT / ".env")
        api_key = os.environ.get(args.api_key_env) or dotenv.get(args.api_key_env, "")
        base_url = (
            args.base_url
            or os.environ.get("DIFFGUARD_LLM_BASE_URL")
            or dotenv.get("DIFFGUARD_LLM_BASE_URL", "https://api.deepseek.com/v1")
        )
        if not args.dry_run and not api_key:
            print(f"ERROR: Missing API key ({args.api_key_env})", file=sys.stderr)
            return 2

        manifest = json.loads(args.tasks_file.read_text(encoding="utf-8"))
        tasks = [t for t in manifest["tasks"] if t.get("kind") == "oss"]
        if args.tasks.strip():
            allow = {x.strip() for x in args.tasks.split(",") if x.strip()}
            tasks = [t for t in tasks if t["task_id"] in allow]
        arms = [a.strip() for a in args.arms.split(",") if a.strip()]

        args.out_dir.mkdir(parents=True, exist_ok=True)
        out_file = args.out_dir / ("dry_run_results.json" if args.dry_run else "results.json")
        budget = {"spent_usd": 0.0}
        results: list[dict[str, Any]] = []
        done_keys: set[tuple[str, str]] = set()
        if args.resume and not args.dry_run and out_file.is_file():
            prev = json.loads(out_file.read_text(encoding="utf-8"))
            for r in prev.get("results") or []:
                budget["spent_usd"] += float(r.get("cost_usd", 0.0))
                if not r.get("error"):
                    results.append(r)
                    done_keys.add((str(r["task_id"]), str(r["arm"])))
            print(
                f"Resumed {len(results)} completed runs (spent=${budget['spent_usd']:.6f})",
                flush=True,
            )

        client = None if args.dry_run else httpx.Client()
        try:
            for task in tasks:
                for arm in arms:
                    key = (str(task["task_id"]), arm)
                    if key in done_keys:
                        continue
                    rec = _run_single(
                        task,
                        arm,
                        dry_run=args.dry_run,
                        model=args.model,
                        base_url=base_url,
                        api_key=api_key,
                        temperature=args.temperature,
                        max_turns=args.max_turns,
                        wt_root=wt_root,
                        budget_state=budget,
                        max_budget_usd=args.max_budget_usd,
                        http_client=client,
                    )
                    results.append(rec)
                    if not args.dry_run:
                        _atomic_write_json(
                            out_file,
                            {"results": results, "spent_usd": round(budget["spent_usd"], 6)},
                        )
                    last_dsl = (
                        rec["turn_logs"][-1].get("dsl", "") if rec["turn_logs"] else rec["error"]
                    )
                    print(
                        f"[{rec['task_id']} | {arm}] caught={rec['bug_caught']} "
                        f"turns={rec['turns_used']} tok={rec['total_tokens']} "
                        f"ret={rec['retention_pytest_ms_total']}ms gate={rec['gate_ms_total']}ms "
                        f"tool={rec['total_tool_ms']}ms wall={rec['wall_ms']}ms | {last_dsl}",
                        flush=True,
                    )
        finally:
            if client is not None:
                client.close()

        _atomic_write_json(
            out_file,
            {"results": results, "spent_usd": round(budget["spent_usd"], 6)},
        )
        if not args.dry_run:
            sum_file = args.out_dir / "summary.json"
            _atomic_write_json(sum_file, _summarize_slice(results, arms))
        print(f"Wrote {out_file} ({len(results)} runs, spent=${budget['spent_usd']:.6f})")
        return 0
    finally:
        shutil.rmtree(wt_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
