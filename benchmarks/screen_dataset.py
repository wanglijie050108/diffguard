"""Screen post-cutoff (2026) OSS bugfix commits and build benchmarks/v2_tasks.json.

Logs every rejected candidate commit transparently to benchmarks/exclusion_log.csv.
"""

from __future__ import annotations

import argparse
import csv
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
REPOS_DIR = REPO_ROOT / "benchmarks" / "repos"
PRIVATE_DIR = REPO_ROOT / "benchmarks" / "private_modules"
EXCLUSION_CSV = REPO_ROOT / "benchmarks" / "exclusion_log.csv"
TASKS_JSON = REPO_ROOT / "benchmarks" / "v2_tasks.json"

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


@dataclass(frozen=True)
class RepoSpec:
    name: str
    src_dir: str
    package_name: str
    pytest_extra_args: tuple[str, ...] = ()
    per_repo_cap: int = 6


REPO_SPECS: tuple[RepoSpec, ...] = (
    RepoSpec("click", "src/click", "click", ("-W", "ignore::pytest.PytestDeprecationWarning"), 7),
    RepoSpec(
        "packaging",
        "src/packaging",
        "packaging",
        ("-W", "ignore::pytest.PytestDeprecationWarning"),
        7,
    ),
    RepoSpec("typer", "typer", "typer", ("-W", "ignore::pytest.PytestDeprecationWarning"), 7),
    RepoSpec("rich", "rich", "rich", ("-W", "ignore::pytest.PytestDeprecationWarning"), 5),
    RepoSpec(
        "httpx",
        "httpx",
        "httpx",
        ("-m", "not network", "-W", "ignore::pytest.PytestDeprecationWarning"),
        5,
    ),
    RepoSpec(
        "pydantic",
        "pydantic",
        "pydantic",
        ("-W", "ignore::pytest.PytestDeprecationWarning"),
        5,
    ),
)

EXCLUSION_FIELDS = [
    "repo",
    "commit_sha",
    "commit_date",
    "subject",
    "stage",
    "exclusion_reason",
    "detail",
]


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


def _git_env(repo_dir: Path, test_files: list[str]) -> tuple[dict[str, str], list[str]]:
    env = os.environ.copy()
    py_paths: list[str] = []
    src_root = repo_dir / "src"
    if src_root.is_dir():
        py_paths.append(str(src_root))
    py_paths.append(str(repo_dir))
    existing = env.get("PYTHONPATH", "")
    if existing:
        py_paths.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(py_paths)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env, test_files


def _check_import_origin(worktree: Path, pkg_name: str, env: dict[str, str]) -> tuple[str, str]:
    """Return (status, detail) where status is 'ok', 'import_error', or 'import_shadowing'."""
    code = (
        "import importlib, pathlib, sys; "
        f"m = importlib.import_module({pkg_name!r}); "
        "p = pathlib.Path(m.__file__).resolve(); "
        f"wt = pathlib.Path({str(worktree)!r}).resolve(); "
        "print(p); "
        "sys.exit(0 if p.is_relative_to(wt) else 10)"
    )
    res = _run([sys.executable, "-c", code], cwd=worktree, env=env, timeout=30)
    if res.returncode == 0:
        return "ok", res.stdout.strip()[:240]
    if res.returncode == 10:
        return "import_shadowing", res.stdout.strip()[:240]
    err_lines = [ln.strip() for ln in (res.stderr or res.stdout).splitlines() if ln.strip()]
    tail = " | ".join(err_lines[-3:])[:240]
    return "import_error", tail


def _run_pytest_in_worktree(
    worktree: Path,
    spec: RepoSpec,
    test_files: list[str],
    tmp_root: Path,
    label: str,
    timeout: int = 90,
) -> tuple[int, str]:
    env, _ = _git_env(worktree, test_files)
    bt = tmp_root / f"bt_{label}"
    pc = tmp_root / f"pc_{label}"
    tmp_sub = tmp_root / f"tmp_{label}"
    for d in (tmp_sub,):
        d.mkdir(parents=True, exist_ok=True)
    env["TEMP"] = str(tmp_sub)
    env["TMP"] = str(tmp_sub)
    env["TMPDIR"] = str(tmp_sub)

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
        *spec.pytest_extra_args,
        "-q",
        "--tb=short",
        *test_files,
    ]
    try:
        res = _run(cmd, cwd=worktree, env=env, timeout=timeout)
        tail = (res.stdout + "\n" + res.stderr).strip().splitlines()[-8:]
        return res.returncode, " | ".join(line.strip() for line in tail)[:260]
    except subprocess.TimeoutExpired:
        return 124, f"timeout>{timeout}s"


def _list_2026_commits(
    repo_path: Path,
    src_dir: str,
    since: str = "2026-01-01",
) -> list[tuple[str, str, str]]:
    res = _run(
        [
            "git",
            "log",
            f"--since={since}",
            "--no-merges",
            "--format=%H%x1f%ad%x1f%s",
            "--date=short",
            "--",
            src_dir,
        ],
        cwd=repo_path,
        timeout=60,
    )
    if res.returncode != 0:
        return []
    commits: list[tuple[str, str, str]] = []
    for line in res.stdout.splitlines():
        parts = line.split("\x1f", 2)
        if len(parts) == 3:
            commits.append((parts[0].strip(), parts[1].strip(), parts[2].strip()))
    return commits


def _commit_files_and_stats(
    repo_path: Path,
    sha: str,
    src_dir: str,
) -> tuple[list[str], list[str], int, list[str]]:
    res = _run(
        ["git", "diff", "--numstat", f"{sha}~1", sha],
        cwd=repo_path,
        timeout=30,
    )
    if res.returncode != 0:
        return [], [], 0, []
    src_files: list[str] = []
    test_files: list[str] = []
    all_changed: list[str] = []
    src_lines = 0
    src_prefix = src_dir.rstrip("/") + "/"

    for line in res.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        add_s, del_s, rel_path = parts
        all_changed.append(rel_path)
        if not rel_path.endswith(".py"):
            continue
        is_test = rel_path.startswith("tests/") or "/tests/" in rel_path
        if is_test:
            # Prefer real test_*.py files, skip conftest/helpers if possible later
            test_files.append(rel_path)
        elif rel_path.startswith(src_prefix):
            src_files.append(rel_path)
            if add_s.isdigit() and del_s.isdigit():
                src_lines += int(add_s) + int(del_s)
    return src_files, test_files, src_lines, all_changed


def _file_exists_at(repo_path: Path, rev: str, rel_path: str) -> bool:
    res = _run(["git", "cat-file", "-e", f"{rev}:{rel_path}"], cwd=repo_path, timeout=15)
    return res.returncode == 0


def _test_file_exists_and_is_pytest(rel_path: str) -> bool:
    name = Path(rel_path).name
    return name.startswith("test_") and name.endswith(".py")


def _is_test_asset_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("./")
    return (
        norm.startswith("tests/")
        or norm.startswith("test/")
        or "/tests/" in norm
        or "/test/" in norm
    )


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


def _cleanup_worktree(repo_path: Path, wt_path: Path) -> None:
    if wt_path.exists():
        _run(["git", "worktree", "remove", "--force", str(wt_path)], cwd=repo_path, timeout=30)
        if wt_path.exists():
            shutil.rmtree(wt_path, ignore_errors=True)
    _run(["git", "worktree", "prune"], cwd=repo_path, timeout=20)


def _verify_candidate(
    spec: RepoSpec,
    repo_path: Path,
    sha: str,
    src_files: list[str],
    test_files: list[str],
    tmp_root: Path,
) -> tuple[bool, str, str]:
    wt_path = tmp_root / f"wt_{spec.name}_{sha[:8]}"
    _cleanup_worktree(repo_path, wt_path)

    add_res = _run(
        ["git", "worktree", "add", "--detach", str(wt_path), sha],
        cwd=repo_path,
        timeout=90,
    )
    if add_res.returncode != 0:
        return False, "worktree_add_failed", add_res.stderr.strip()[:200]

    try:
        env, _ = _git_env(wt_path, test_files)
        imp_status, imp_detail = _check_import_origin(wt_path, spec.package_name, env)
        if imp_status != "ok":
            return False, imp_status, imp_detail

        # 1. Head GT pass: at C with C's tests
        rc_head, tail_head = _run_pytest_in_worktree(
            wt_path, spec, test_files, tmp_root, f"{spec.name}_{sha[:8]}_head"
        )
        if rc_head != 0:
            return False, f"head_gt_exit_{rc_head}", tail_head

        # 2. Parent GT fail: source files at C~1, tests remain at C
        # Also restore any non-test files changed in src_dir at C~1 (only those existing at C~1).
        for sf in src_files:
            if _file_exists_at(repo_path, f"{sha}~1", sf):
                co = _run(["git", "checkout", f"{sha}~1", "--", sf], cwd=wt_path, timeout=30)
                if co.returncode != 0:
                    return False, "checkout_parent_src_failed", co.stderr.strip()[:200]
            else:
                target = wt_path / sf
                if target.exists():
                    target.unlink()

        rc_parent, tail_parent = _run_pytest_in_worktree(
            wt_path, spec, test_files, tmp_root, f"{spec.name}_{sha[:8]}_parent"
        )
        if rc_parent != 1:
            return False, f"parent_gt_exit_{rc_parent}", tail_parent

        # 3. Clean baseline: restore source files to C, revert ALL test assets to C~1
        for sf in src_files:
            _run(["git", "checkout", sha, "--", sf], cwd=wt_path, timeout=30)
        _revert_commit_test_assets(wt_path, sha, extra_test_files=test_files)

        rc_base, tail_base = _run_pytest_in_worktree(
            wt_path, spec, test_files, tmp_root, f"{spec.name}_{sha[:8]}_base"
        )
        if rc_base != 0:
            return False, f"clean_baseline_exit_{rc_base}", tail_base

        return True, "ok", f"head=0,parent=1,base=0; import={imp_detail}"
    finally:
        _cleanup_worktree(repo_path, wt_path)


def _private_task_entries() -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for idx, mod_dir in enumerate(sorted(p for p in PRIVATE_DIR.iterdir() if p.is_dir()), start=1):
        entries.append(
            {
                "task_id": mod_dir.name,
                "kind": "private",
                "repo": "private",
                "src_dir": "src",
                "package_name": "src",
                "module_dir": str(mod_dir.relative_to(REPO_ROOT)).replace("\\", "/"),
                "target_test_files": ["tests/test_app.py"],
                "ground_truth_test_files": ["tests/test_ground_truth.py"],
                "changed_src_files": ["src/app.py"],
                "pytest_extra_args": [],
                "variance_sample": idx in (1, 3),
            }
        )
    return entries


def _assign_variance_samples(oss_tasks: list[dict[str, Any]], count: int = 4) -> None:
    """Pick up to `count` diverse OSS tasks across distinct repos for k=3 sampling."""
    seen_repos: set[str] = set()
    picked = 0
    for task in oss_tasks:
        if picked >= count:
            break
        if task["repo"] not in seen_repos:
            task["variance_sample"] = True
            seen_repos.add(task["repo"])
            picked += 1
    for task in oss_tasks:
        if picked >= count:
            break
        if not task.get("variance_sample"):
            task["variance_sample"] = True
            picked += 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--target-oss", type=int, default=20)
    parser.add_argument("--max-per-repo", type=int, default=6)
    parser.add_argument("--max-scan-per-repo", type=int, default=80)
    parser.add_argument("--since", type=str, default="2026-01-01")
    parser.add_argument("--tmp-dir", type=Path, default=REPO_ROOT.parent / "_dg_screen_tmp")
    args = parser.parse_args()

    tmp_root: Path = args.tmp_dir.resolve()
    tmp_root.mkdir(parents=True, exist_ok=True)

    exclusions: list[dict[str, str]] = []
    accepted_by_repo: dict[str, list[dict[str, Any]]] = {s.name: [] for s in REPO_SPECS}
    pool_overflow: list[tuple[RepoSpec, str, str, str, list[str], list[str]]] = []

    def log_excl(
        repo: str,
        sha: str,
        date: str,
        subj: str,
        stage: str,
        reason: str,
        detail: str = "",
    ) -> None:
        exclusions.append(
            {
                "repo": repo,
                "commit_sha": sha[:12],
                "commit_date": date,
                "subject": subj[:140],
                "stage": stage,
                "exclusion_reason": reason,
                "detail": detail[:240],
            }
        )

    try:
        # First pass: respect max_per_repo for diversity
        for spec in REPO_SPECS:
            repo_path = REPOS_DIR / spec.name
            if not repo_path.is_dir():
                log_excl(spec.name, "", "", "", "repo", "repo_missing", str(repo_path))
                continue

            commits = _list_2026_commits(repo_path, spec.src_dir, since=args.since)
            print(
                f"[{spec.name}] found {len(commits)} non-merge commits touching "
                f"{spec.src_dir} since {args.since}"
            )
            scanned = 0
            consecutive_core_errors = 0
            cap = min(args.max_per_repo, spec.per_repo_cap)
            for sha, cdate, subj in commits:
                if len(accepted_by_repo[spec.name]) >= cap:
                    break
                if scanned >= args.max_scan_per_repo:
                    break
                scanned += 1

                if NON_BUGFIX_RE.search(subj):
                    log_excl(spec.name, sha, cdate, subj, "filter", "non_bugfix_subject")
                    continue
                if not BUGFIX_RE.search(subj):
                    log_excl(spec.name, sha, cdate, subj, "filter", "no_bugfix_keyword")
                    continue

                src_files, test_files, src_lines, _ = _commit_files_and_stats(
                    repo_path, sha, spec.src_dir
                )
                if not src_files:
                    log_excl(spec.name, sha, cdate, subj, "diff", "no_src_py_changes")
                    continue
                if not test_files:
                    log_excl(spec.name, sha, cdate, subj, "diff", "no_test_py_changes")
                    continue
                if src_lines < 2 or src_lines > 250:
                    log_excl(
                        spec.name,
                        sha,
                        cdate,
                        subj,
                        "diff",
                        "src_diff_size_out_of_range",
                        f"src_lines={src_lines}",
                    )
                    continue

                # Restrict to real existing test_*.py files present at C~1
                pytest_files = [
                    tf
                    for tf in test_files
                    if _test_file_exists_and_is_pytest(tf)
                    and _file_exists_at(repo_path, f"{sha}~1", tf)
                ]
                if not pytest_files:
                    log_excl(
                        spec.name,
                        sha,
                        cdate,
                        subj,
                        "diff",
                        "no_existing_test_file_at_parent",
                        ",".join(test_files)[:200],
                    )
                    continue

                # Keep at most 2 modified test files for fast deterministic execution
                chosen_tests = pytest_files[:2]
                # Require parent commit exists
                if not _file_exists_at(repo_path, f"{sha}~1", src_files[0]) and len(src_files) == 1:
                    log_excl(spec.name, sha, cdate, subj, "diff", "only_new_src_file")
                    continue

                ok, reason, detail = _verify_candidate(
                    spec, repo_path, sha, src_files, chosen_tests, tmp_root
                )
                if not ok:
                    log_excl(spec.name, sha, cdate, subj, "verify", reason, detail)
                    print(f"  REJECT {spec.name}@{sha[:8]} [{reason}]: {subj[:60]}")
                    if reason == "import_error" and "pydantic-core" in detail:
                        consecutive_core_errors += 1
                        if consecutive_core_errors >= 3:
                            log_excl(
                                spec.name,
                                sha,
                                cdate,
                                "stop_repo_after_repeated_version_mismatch",
                                "repo",
                                "pydantic_core_mismatch_abort",
                                detail,
                            )
                            print(
                                f"  STOP {spec.name}: 3 consecutive pydantic-core "
                                "version mismatch errors"
                            )
                            break
                    else:
                        consecutive_core_errors = 0
                    continue

                consecutive_core_errors = 0

                task = {
                    "task_id": f"{spec.name}_{sha[:8]}",
                    "kind": "oss",
                    "repo": spec.name,
                    "src_dir": spec.src_dir,
                    "package_name": spec.package_name,
                    "commit_sha": sha,
                    "commit_date": cdate,
                    "subject": subj,
                    "target_test_files": chosen_tests,
                    "ground_truth_test_files": chosen_tests,
                    "changed_src_files": src_files,
                    "src_changed_lines": src_lines,
                    "pytest_extra_args": list(spec.pytest_extra_args),
                    "variance_sample": False,
                }
                accepted_by_repo[spec.name].append(task)
                print(
                    f"  ACCEPT {spec.name}@{sha[:8]} "
                    f"({len(accepted_by_repo[spec.name])}/{cap}): {subj[:60]}"
                )

            # Check remaining budget after first pass
            total_now = sum(len(v) for v in accepted_by_repo.values())
            if total_now >= args.target_oss:
                pass

        # Flatten respecting round-robin diversity up to target_oss
        oss_tasks: list[dict[str, Any]] = []
        idx = 0
        while len(oss_tasks) < args.target_oss:
            added_any = False
            for spec in REPO_SPECS:
                bucket = accepted_by_repo[spec.name]
                if idx < len(bucket) and len(oss_tasks) < args.target_oss:
                    oss_tasks.append(bucket[idx])
                    added_any = True
            if not added_any:
                break
            idx += 1

        del pool_overflow
        _assign_variance_samples(oss_tasks, count=4)
        private_tasks = _private_task_entries()
        all_tasks = oss_tasks + private_tasks

        EXCLUSION_CSV.parent.mkdir(parents=True, exist_ok=True)
        with EXCLUSION_CSV.open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=EXCLUSION_FIELDS)
            writer.writeheader()
            writer.writerows(exclusions)

        TASKS_JSON.write_text(
            json.dumps(
                {
                    "schema_version": "2.0",
                    "since": args.since,
                    "oss_count": len(oss_tasks),
                    "private_count": len(private_tasks),
                    "total_count": len(all_tasks),
                    "variance_sample_count": sum(1 for t in all_tasks if t.get("variance_sample")),
                    "tasks": all_tasks,
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        by_repo = {name: len(items) for name, items in accepted_by_repo.items()}
        print(
            f"SCREEN COMPLETE: oss={len(oss_tasks)} private={len(private_tasks)} by_repo={by_repo}"
        )
        print(f"EXCLUSIONS LOGGED: {len(exclusions)} -> {EXCLUSION_CSV}")
        return 0 if len(oss_tasks) >= args.target_oss else 2
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
