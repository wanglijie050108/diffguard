"""Screen 10-12 unseen OSS bugfix commits (Holdout Set) into benchmarks/tasks_v3_holdout.json.

Excludes every commit already present in `benchmarks/v2_tasks.json` and validates every
candidate in an isolated temporary detached worktree under `.tmp_v3_work/holdout_wt`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from diffguard.diff_ast import analyze_repo_diff  # noqa: E402

REPOS_DIR = REPO_ROOT / "benchmarks" / "repos"
V2_TASKS_JSON = REPO_ROOT / "benchmarks" / "v2_tasks.json"
OUT_JSON = REPO_ROOT / "benchmarks" / "tasks_v3_holdout.json"
WT_ROOT = REPO_ROOT.parent / ".tmp_v3_work" / "holdout_wt"

BUGFIX_RE = re.compile(
    r"(🐛|\b("
    r"fix\w*|bug\w*|edge|crash\w*|error\w*|race|handl\w*|prevent\w*|avoid\w*|"
    r"incorrect|wrong|properly|no longer|regression|strip\w*|preserv\w*|"
    r"escap\w*|normaliz\w*|clash\w*|correct\w*|respect\w*|reject\w*|guard\w*|"
    r"truncat\w*|overflow|missing|invalid|duplicate|break\w*|fails?|failing|"
    r"wrongly|mistaken\w*|unescap\w*|corrupt\w*|leak\w*|hang\w*|deadlock"
    r")\b)",
    re.IGNORECASE,
)

NON_BUGFIX_RE = re.compile(
    r"^(release\b|bump\b|chore\b|ci\b|docs?\b|style\b|merge\b|revert \"release|"
    r"drop support|remove deprecated|add python \d)",
    re.IGNORECASE,
)

_NODE_PLUGIN = (
    "import json, pathlib, pytest, sys\n"
    "out_path = pathlib.Path(sys.argv[1])\n"
    "args = sys.argv[2:]\n"
    "class _P:\n"
    "    def __init__(self):\n"
    "        self.col_errs = []\n"
    "        self.nodes = {}\n"
    "    def pytest_collectreport(self, report):\n"
    "        if report.outcome == 'failed':\n"
    "            self.col_errs.append(str(report.longrepr)[:240])\n"
    "    def pytest_runtest_logreport(self, report):\n"
    "        e = self.nodes.setdefault(report.nodeid, {})\n"
    "        e[report.when] = report.outcome\n"
    "p = _P()\n"
    "rc = int(pytest.main(args, plugins=[p]))\n"
    "out_path.write_text(json.dumps({'rc': rc, 'col_errs': p.col_errs, 'nodes': p.nodes}),"
    " encoding='utf-8')\n"
)


@dataclass(frozen=True)
class RepoSpec:
    name: str
    src_dir: str
    package_name: str
    target_count: int
    pytest_extra_args: tuple[str, ...] = ("-W", "ignore::pytest.PytestDeprecationWarning")


SPECS: tuple[RepoSpec, ...] = (
    RepoSpec("click", "src/click", "click", 3),
    RepoSpec("packaging", "src/packaging", "packaging", 3),
    RepoSpec("typer", "typer", "typer", 3),
    RepoSpec("rich", "rich", "rich", 3),
    RepoSpec(
        "httpx",
        "httpx",
        "httpx",
        3,
        ("-m", "not network", "-W", "ignore::pytest.PytestDeprecationWarning"),
    ),
)


def _run(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str] | None = None,
    timeout: int = 60,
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


def _py_env(worktree: Path, tmp_sub: Path) -> dict[str, str]:
    env = os.environ.copy()
    py_paths: list[str] = []
    if (worktree / "src").is_dir():
        py_paths.append(str(worktree / "src"))
    py_paths.append(str(worktree))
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


def _check_import_origin(worktree: Path, pkg_name: str, env: dict[str, str]) -> bool:
    code = (
        "import importlib, pathlib, sys; "
        f"m = importlib.import_module({pkg_name!r}); "
        "p = pathlib.Path(m.__file__).resolve(); "
        f"wt = pathlib.Path({str(worktree)!r}).resolve(); "
        "sys.exit(0 if p.is_relative_to(wt) else 10)"
    )
    try:
        res = _run([sys.executable, "-c", code], cwd=worktree, env=env, timeout=25)
        return res.returncode == 0
    except subprocess.TimeoutExpired:
        return False


def _run_pytest_nodes(
    worktree: Path,
    spec: RepoSpec,
    test_files: list[str],
    tmp_sub: Path,
    label: str,
) -> dict[str, Any]:
    env = _py_env(worktree, tmp_sub)
    out_json = tmp_sub / f"{label}.json"
    pc = tmp_sub / f"pc_{label}"
    args = [
        "-o",
        f"cache_dir={pc}",
        "--no-cov",
        "--randomly-dont-reorganize",
        "-W",
        "ignore::DeprecationWarning",
        *spec.pytest_extra_args,
        "-q",
        "--tb=no",
        *test_files,
    ]
    try:
        res = _run(
            [sys.executable, "-c", _NODE_PLUGIN, str(out_json), *args],
            cwd=worktree,
            env=env,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        return {"rc": 124, "col_errs": ["timeout"], "nodes": {}}
    if out_json.is_file():
        data: dict[str, Any] = json.loads(out_json.read_text(encoding="utf-8"))
        return data
    return {"rc": res.returncode, "col_errs": ["no_json"], "nodes": {}}


def _overlay_files(repo_path: Path, wt: Path, ref: str, rel_paths: list[str]) -> None:
    for rel in rel_paths:
        proc = subprocess.run(
            ["git", "show", f"{ref}:{rel}"],
            cwd=str(repo_path),
            capture_output=True,
            timeout=15,
        )
        dst = wt / rel
        if proc.returncode == 0:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(proc.stdout)
        elif dst.exists():
            dst.unlink()


def _is_leaf_test(rel: str) -> bool:
    name = Path(rel).name
    return (
        rel.endswith(".py")
        and (rel.startswith("tests/") or "/tests/" in rel)
        and (name.startswith("test_") or name.endswith("_test.py"))
    )


def _list_candidates(
    repo_path: Path, spec: RepoSpec, exclude_shas: set[str]
) -> list[dict[str, Any]]:
    proc = _run(
        [
            "git",
            "log",
            "--no-merges",
            "-n",
            "150",
            "--format=%H%x1f%ad%x1f%s",
            "--date=short",
            "--",
            spec.src_dir,
        ],
        cwd=repo_path,
        timeout=60,
    )
    if proc.returncode != 0:
        return []
    out: list[dict[str, Any]] = []
    prefix = spec.src_dir.rstrip("/") + "/"
    for line in proc.stdout.splitlines():
        parts = line.split("\x1f", 2)
        if len(parts) != 3:
            continue
        sha, dt, subj = parts
        if sha in exclude_shas:
            continue
        if NON_BUGFIX_RE.search(subj) or not BUGFIX_RE.search(subj):
            continue
        ns = _run(["git", "diff", "--numstat", f"{sha}~1", sha], cwd=repo_path, timeout=20)
        if ns.returncode != 0:
            continue
        src_files: list[str] = []
        test_files: list[str] = []
        src_lines = 0
        for nl in ns.stdout.splitlines():
            cols = nl.split("\t")
            if len(cols) != 3:
                continue
            add_s, del_s, rel = cols
            if not rel.endswith(".py"):
                continue
            if _is_leaf_test(rel):
                test_files.append(rel)
            elif rel.startswith(prefix):
                src_files.append(rel)
                if add_s.isdigit() and del_s.isdigit():
                    src_lines += int(add_s) + int(del_s)
        if 1 <= len(src_files) <= 2 and 1 <= len(test_files) <= 2 and 1 <= src_lines <= 80:
            out.append(
                {
                    "sha": sha,
                    "date": dt,
                    "subject": subj,
                    "src_files": sorted(src_files),
                    "test_files": sorted(test_files),
                    "src_lines": src_lines,
                }
            )
    return out


def _verify_candidate(
    repo_path: Path, spec: RepoSpec, cand: dict[str, Any]
) -> dict[str, Any] | None:
    sha = str(cand["sha"])
    src_files: list[str] = list(cand["src_files"])
    test_files: list[str] = list(cand["test_files"])
    wt = WT_ROOT / f"{spec.name}_{sha[:8]}"
    tmp_sub = WT_ROOT / f"tmp_{spec.name}_{sha[:8]}"
    if wt.exists():
        _run(["git", "worktree", "remove", "--force", str(wt)], cwd=repo_path, timeout=30)
        shutil.rmtree(wt, ignore_errors=True)
    if tmp_sub.exists():
        shutil.rmtree(tmp_sub, ignore_errors=True)
    try:
        add_res = _run(["git", "worktree", "add", "--detach", str(wt), f"{sha}~1"], cwd=repo_path)
        if add_res.returncode != 0:
            return None

        # Skip if any target test file didn't exist at sha~1 (keeps parity with v2 baseline edits)
        for tf in test_files:
            if not (wt / tf).is_file():
                return None

        env = _py_env(wt, tmp_sub)
        if not _check_import_origin(wt, spec.package_name, env):
            return None

        # 1. Pre-diff baseline tests + post-diff source MUST pass
        _overlay_files(repo_path, wt, sha, src_files)
        base_rep = _run_pytest_nodes(wt, spec, test_files, tmp_sub, "base")
        if base_rep["rc"] != 0 or base_rep["col_errs"]:
            return None

        # 2. Ground-truth tests + post-diff source MUST pass
        _overlay_files(repo_path, wt, sha, test_files)
        fixed_rep = _run_pytest_nodes(wt, spec, test_files, tmp_sub, "fixed")
        if fixed_rep["rc"] != 0 or fixed_rep["col_errs"]:
            return None

        # Record AST tier with HEAD=sha~1 and working tree overlaid with sha
        analysis = analyze_repo_diff(wt, base_ref="HEAD")
        tier = analysis.tier

        # 3. Ground-truth tests + pre-diff (sha~1) source MUST fail in call phase
        _overlay_files(repo_path, wt, f"{sha}~1", src_files)
        buggy_rep = _run_pytest_nodes(wt, spec, test_files, tmp_sub, "buggy")
        if buggy_rep["rc"] in (0, 5, 124) or buggy_rep["col_errs"]:
            return None
        base_nodes = base_rep["nodes"]
        fixed_nodes = fixed_rep["nodes"]
        buggy_nodes = buggy_rep["nodes"]
        call_caught = [
            nid
            for nid, bn in buggy_nodes.items()
            if nid not in base_nodes
            and (fixed_nodes.get(nid) or {}).get("call") == "passed"
            and bn.get("setup") == "passed"
            and bn.get("call") == "failed"
        ]
        if not call_caught:
            return None

        return {
            "task_id": f"{spec.name}_{sha[:8]}",
            "kind": "oss",
            "repo": spec.name,
            "src_dir": spec.src_dir,
            "package_name": spec.package_name,
            "commit_sha": sha,
            "commit_date": cand["date"],
            "subject": cand["subject"],
            "target_test_files": test_files,
            "ground_truth_test_files": test_files,
            "changed_src_files": src_files,
            "src_changed_lines": cand["src_lines"],
            "pytest_extra_args": list(spec.pytest_extra_args),
            "tier": tier,
            "gt_call_caught_count": len(call_caught),
            "variance_sample": False,
        }
    except Exception:
        return None
    finally:
        _run(["git", "worktree", "remove", "--force", str(wt)], cwd=repo_path, timeout=30)
        shutil.rmtree(wt, ignore_errors=True)
        shutil.rmtree(tmp_sub, ignore_errors=True)


def main() -> int:
    WT_ROOT.mkdir(parents=True, exist_ok=True)
    v2_data = json.loads(V2_TASKS_JSON.read_text(encoding="utf-8"))
    exclude_shas = {str(t["commit_sha"]) for t in v2_data["tasks"] if t.get("kind") == "oss"}

    selected: list[dict[str, Any]] = []
    target_total = 12
    for spec in SPECS:
        if len(selected) >= target_total:
            break
        repo_path = REPOS_DIR / spec.name
        if not repo_path.is_dir():
            continue
        need = min(spec.target_count, target_total - len(selected))
        if spec.name == "httpx":
            need = target_total - len(selected)
        cands = _list_candidates(repo_path, spec, exclude_shas)
        got = 0
        print(f"Scanning {spec.name}: {len(cands)} candidates (need {need})", flush=True)
        for cand in cands:
            if got >= need:
                break
            res = _verify_candidate(repo_path, spec, cand)
            if res is not None:
                selected.append(res)
                got += 1
                print(
                    f"  [OK] {res['task_id']} tier={res['tier']} "
                    f"lines={res['src_changed_lines']} caught={res['gt_call_caught_count']} "
                    f"{res['subject'][:55]}",
                    flush=True,
                )

    tier_counts: dict[str, int] = {}
    for t in selected:
        tk = str(t["tier"])
        tier_counts[tk] = tier_counts.get(tk, 0) + 1

    payload = {
        "schema_version": "3.0-holdout",
        "excluded_v2_oss_count": len(exclude_shas),
        "task_count": len(selected),
        "tier_counts": tier_counts,
        "tasks": selected,
    }
    OUT_JSON.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    shutil.rmtree(WT_ROOT, ignore_errors=True)
    print(f"Wrote {OUT_JSON} with {len(selected)} holdout tasks (tiers={tier_counts})")
    return 0 if len(selected) >= 10 else 1


if __name__ == "__main__":
    raise SystemExit(main())
