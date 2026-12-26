"""Build the strictly untouched DiffGuard v3.5 `frozen80` manifest (`tasks_v3_frozen80.json`).

Composition (target N=80):
  - 15 repaired `validators` tasks from `tasks_v3_locked_fresh.json` (previously unscoreable
    due to `src/__init__.py` + `pythonpath = ["src"]`, now verified 15/15 PASS 0-LLM).
  - 65 brand-new tasks mined from 6 never-used OSS repos (`attrs`, `werkzeug`, `marshmallow`,
    `httpx`, `python-semver`, `itsdangerous`), excluding `pydantic` (Rust ABI) and `humanize`
    (hatch-vcs generated `_version.py`).

Every single new candidate is verified using the EXACT `run_v3_stat_benchmark._run_pytest_nodes`
+ `_build_old_shadow_dir` shadow path used by GT and `A_HEAD`, plus `build_micro_slice`.

Must be run with `.bench_venv\\Scripts\\python.exe`.
"""

from __future__ import annotations

import concurrent.futures
import json
import shutil
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
BENCH_DIR = Path(__file__).resolve().parent
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_DIR))

import expand_holdout_v3 as eh  # noqa: E402
import run_v3_stat_benchmark as rvb  # noqa: E402

from diffguard.daemon_pool import _build_old_shadow_dir  # noqa: E402
from diffguard.diff_ast import analyze_repo_diff  # noqa: E402
from diffguard.slicer import build_micro_slice  # noqa: E402

FRESH_JSON = BENCH_DIR / "tasks_v3_locked_fresh.json"
OUT_JSON = BENCH_DIR / "tasks_v3_frozen80.json"
EXCLUDE_FILES = (
    BENCH_DIR / "v2_tasks.json",
    BENCH_DIR / "tasks_v3_holdout.json",
    BENCH_DIR / "tasks_v3_dev.json",
    BENCH_DIR / "tasks_v3_locked_holdout.json",
    BENCH_DIR / "tasks_v3_locked_holdout_100.json",
)
FROZEN_WT_ROOT = REPO_ROOT.parent / ".tmp_v3_work" / "frozen80_wt"
TARGET_TOTAL = 80

FROZEN_SPECS: tuple[eh.RepoSpec, ...] = (
    eh.RepoSpec(
        "attrs",
        "src/attr",
        "attr",
        12,
        depth=600,
        pytest_extra_args=(
            "-W",
            "ignore::pytest.PytestDeprecationWarning",
            "-W",
            "ignore::Warning",
        ),
    ),
    eh.RepoSpec(
        "httpx",
        "httpx",
        "httpx",
        16,
        depth=800,
        pytest_extra_args=(
            "-W",
            "ignore::pytest.PytestDeprecationWarning",
            "-W",
            "ignore::pytest.PytestConfigWarning",
            "-W",
            "ignore::Warning",
        ),
    ),
    eh.RepoSpec(
        "werkzeug",
        "src/werkzeug",
        "werkzeug",
        20,
        depth=2500,
        pytest_extra_args=(
            "-W",
            "ignore::pytest.PytestDeprecationWarning",
            "-W",
            "ignore::Warning",
        ),
    ),
    eh.RepoSpec(
        "marshmallow",
        "src/marshmallow",
        "marshmallow",
        20,
        depth=2200,
        pytest_extra_args=("-W", "ignore::pytest.PytestDeprecationWarning"),
    ),
    eh.RepoSpec(
        "pyparsing",
        "pyparsing",
        "pyparsing",
        12,
        depth=800,
        pytest_extra_args=(
            "-W",
            "ignore::pytest.PytestDeprecationWarning",
            "-W",
            "ignore::Warning",
        ),
    ),
    eh.RepoSpec(
        "python-dotenv",
        "src/dotenv",
        "dotenv",
        12,
        depth=800,
        pytest_extra_args=(
            "-W",
            "ignore::pytest.PytestDeprecationWarning",
            "-W",
            "ignore::Warning",
        ),
    ),
)

BACKFILL_ORDER = ("pyparsing", "python-dotenv", "werkzeug", "marshmallow", "httpx", "attrs")


def _verify_candidate_with_shadow(
    repo_path: Path, spec: eh.RepoSpec, cand: dict[str, Any]
) -> dict[str, Any] | None:
    sha = str(cand["sha"])
    src_files: list[str] = list(cand["src_files"])
    test_files: list[str] = list(cand["test_files"])
    tid_tag = f"{spec.name}_{sha[:8]}_{threading.get_ident()}"
    wt = FROZEN_WT_ROOT / tid_tag
    tmp_sub = FROZEN_WT_ROOT / f"tmp_{tid_tag}"
    if wt.exists():
        eh._run(["git", "worktree", "remove", "--force", str(wt)], cwd=repo_path, timeout=30)
        shutil.rmtree(wt, ignore_errors=True)
    if tmp_sub.exists():
        shutil.rmtree(tmp_sub, ignore_errors=True)
    try:
        add_res = eh._run(
            ["git", "worktree", "add", "--detach", str(wt), f"{sha}~1"], cwd=repo_path
        )
        if add_res.returncode != 0:
            return None

        existing_test_files = [tf for tf in test_files if (wt / tf).is_file()]
        if not existing_test_files:
            return None

        tmp_sub.mkdir(parents=True, exist_ok=True)
        env = rvb._build_py_env(wt, tmp_sub)
        if not eh._check_import_origin(wt, spec.package_name, env):
            return None

        eh._overlay_files(repo_path, wt, sha, src_files)
        base_task: dict[str, Any] = {
            "target_test_files": existing_test_files,
            "pytest_extra_args": list(spec.pytest_extra_args),
        }
        base_rep = rvb._run_pytest_nodes(base_task, wt, tmp_sub, "base", timeout=25)
        if base_rep["exit_code"] != 0 or base_rep["collection_errors"] or base_rep["timed_out"]:
            return None

        eh._overlay_files(repo_path, wt, sha, test_files)
        fixed_task: dict[str, Any] = {
            "target_test_files": test_files,
            "pytest_extra_args": list(spec.pytest_extra_args),
        }
        fixed_rep = rvb._run_pytest_nodes(fixed_task, wt, tmp_sub, "fixed", timeout=25)
        if fixed_rep["exit_code"] != 0 or fixed_rep["collection_errors"] or fixed_rep["timed_out"]:
            return None

        analysis = analyze_repo_diff(wt, base_ref="HEAD")
        tier = str(analysis.tier)
        diff_kind = str(analysis.diff_kind)
        shadow_old = tmp_sub / "shadow_old"
        _build_old_shadow_dir(wt, "HEAD", analysis.patches, shadow_old)

        buggy_rep = rvb._run_pytest_nodes(
            fixed_task, wt, tmp_sub, "buggy", shadow_dir=shadow_old, timeout=25
        )
        if (
            buggy_rep["exit_code"] in (0, 5, 124)
            or buggy_rep["collection_errors"]
            or buggy_rep["timed_out"]
        ):
            return None

        base_nodes = dict(base_rep.get("nodes") or {})
        fixed_nodes = dict(fixed_rep.get("nodes") or {})
        buggy_nodes = dict(buggy_rep.get("nodes") or {})
        call_caught = [
            nid
            for nid, bn in buggy_nodes.items()
            if nid not in base_nodes
            and (fixed_nodes.get(nid) or {}).get("setup") == "passed"
            and (fixed_nodes.get(nid) or {}).get("call") == "passed"
            and bn.get("setup") == "passed"
            and bn.get("call") == "failed"
        ]
        if not call_caught:
            return None

        caught_files = {nid.split("::", 1)[0].replace("\\", "/") for nid in call_caught}
        ordered_tfs = sorted(
            existing_test_files,
            key=lambda tf: (0 if tf.replace("\\", "/") in caught_files else 1, tf),
        )
        prim_name = Path(ordered_tfs[0]).name
        if ordered_tfs[0].replace("\\", "/") not in caught_files and not any(
            cf.endswith(prim_name) for cf in caught_files
        ):
            return None

        # Ensure slicer executes cleanly against HEAD vs working tree
        sl = build_micro_slice(wt, src_files, ordered_tfs[0], base_ref="HEAD")
        if not str(sl.get("text") or "").strip():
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
            "target_test_files": ordered_tfs,
            "ground_truth_test_files": test_files,
            "changed_src_files": src_files,
            "src_changed_lines": cand["src_lines"],
            "pytest_extra_args": list(spec.pytest_extra_args),
            "tier": tier,
            "diff_kind": diff_kind,
            "gt_call_caught_count": len(call_caught),
            "variance_sample": False,
            "origin": "frozen80_v35_new",
        }
    except Exception:
        return None
    finally:
        eh._run(["git", "worktree", "remove", "--force", str(wt)], cwd=repo_path, timeout=30)
        shutil.rmtree(wt, ignore_errors=True)
        shutil.rmtree(tmp_sub, ignore_errors=True)


def _mine_spec(
    spec: eh.RepoSpec,
    need: int,
    exclude_shas: set[str],
    cands_cache: dict[str, list[dict[str, Any]]],
    cursor_cache: dict[str, int],
) -> list[dict[str, Any]]:
    repo_path = eh.REPOS_DIR / spec.name
    if not repo_path.is_dir() or need <= 0:
        return []
    if spec.name not in cands_cache:
        cands_cache[spec.name] = eh._list_candidates(repo_path, spec, exclude_shas)
        cursor_cache[spec.name] = 0
    cands = cands_cache[spec.name]
    eh._log(
        f"[{spec.name}] {len(cands)} candidates available "
        f"(need={need}, start={cursor_cache[spec.name]})"
    )
    found: list[dict[str, Any]] = []
    idx = cursor_cache[spec.name]
    empty_batches = 0
    while idx < len(cands) and len(found) < need and empty_batches < 4:
        batch = cands[idx : idx + 8]
        idx += len(batch)
        got = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            futs = [ex.submit(_verify_candidate_with_shadow, repo_path, spec, c) for c in batch]
            for fut in concurrent.futures.as_completed(futs):
                res = fut.result()
                if res is not None and res["commit_sha"] not in exclude_shas:
                    exclude_shas.add(res["commit_sha"])
                    found.append(res)
                    got += 1
                    eh._log(
                        f"  [OK {spec.name} {len(found)}/{need}] {res['task_id']} "
                        f"tier={res['tier']} lines={res['src_changed_lines']} "
                        f"{res['commit_date']} {res['subject'][:48]}"
                    )
        empty_batches = (empty_batches + 1) if (got == 0 and len(found) == 0) else 0
    cursor_cache[spec.name] = idx
    found.sort(key=lambda t: (t["commit_date"], t["task_id"]), reverse=True)
    eh._run(["git", "worktree", "prune"], cwd=repo_path, timeout=20)
    return found[:need]


def main() -> int:
    FROZEN_WT_ROOT.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    try:
        non_val_prior: set[str] = set()
        for p in EXCLUDE_FILES:
            if not p.is_file():
                continue
            for t in json.loads(p.read_text(encoding="utf-8"))["tasks"]:
                if t.get("kind") == "oss" and t.get("commit_sha"):
                    non_val_prior.add(str(t["commit_sha"]))

        fresh_tasks = list(json.loads(FRESH_JSON.read_text(encoding="utf-8"))["tasks"])
        validators_seed: list[dict[str, Any]] = []
        for t in fresh_tasks:
            if t.get("repo") == "validators":
                copy_t = dict(t)
                copy_t["origin"] = "frozen80_v35_validators"
                validators_seed.append(copy_t)
            elif t.get("commit_sha"):
                non_val_prior.add(str(t["commit_sha"]))

        selected = list(validators_seed)
        if OUT_JSON.is_file():
            prev_tasks = list(json.loads(OUT_JSON.read_text(encoding="utf-8")).get("tasks") or ())
            seen_ids = {t["task_id"] for t in selected}
            for pt in prev_tasks:
                if (
                    pt["task_id"] not in seen_ids
                    and pt.get("commit_sha") not in non_val_prior
                    and pt.get("repo") in {s.name for s in FROZEN_SPECS}
                ):
                    selected.append(pt)
                    seen_ids.add(pt["task_id"])
        exclude_shas = set(non_val_prior) | {str(t["commit_sha"]) for t in selected}
        eh._log(
            f"Seeded {len(selected)} tasks "
            f"(non_val_prior_excluded={len(non_val_prior)}, target={TARGET_TOTAL})"
        )

        spec_map = {s.name: s for s in FROZEN_SPECS}
        cands_cache: dict[str, list[dict[str, Any]]] = {}
        cursor_cache: dict[str, int] = {}

        for spec in FROZEN_SPECS:
            if len(selected) >= TARGET_TOTAL:
                break
            have = sum(1 for t in selected if t.get("repo") == spec.name)
            need = min(max(0, spec.quota - have), TARGET_TOTAL - len(selected))
            if need <= 0:
                continue
            got = _mine_spec(spec, need, exclude_shas, cands_cache, cursor_cache)
            selected.extend(got)
            eh._log(f"[{spec.name}] added {len(got)} (total={len(selected)}/{TARGET_TOTAL})")

        # Backfill up to exact N=80 from deepest passing repos if any smaller repo came up short
        for bname in BACKFILL_ORDER:
            if len(selected) >= TARGET_TOTAL:
                break
            need = TARGET_TOTAL - len(selected)
            got = _mine_spec(spec_map[bname], need, exclude_shas, cands_cache, cursor_cache)
            selected.extend(got)
            eh._log(f"[backfill:{bname}] added {len(got)} (total={len(selected)}/{TARGET_TOTAL})")

        new_shas = {str(t["commit_sha"]) for t in selected if t.get("repo") != "validators"}
        overlap = non_val_prior & new_shas
        assert len(overlap) == 0, f"Overlap with prior manifests: {overlap}"
        assert len({t["commit_sha"] for t in selected}) == len(selected), "Duplicate SHAs!"

        summary = {
            "count": len(selected),
            "repos": dict(sorted(Counter(t["repo"] for t in selected).items())),
            "tiers": dict(sorted(Counter(str(t.get("tier", "UNKNOWN")) for t in selected).items())),
            "origins": dict(sorted(Counter(str(t.get("origin", "")) for t in selected).items())),
            "date_range": (
                f"{min(t['commit_date'] for t in selected)}.."
                f"{max(t['commit_date'] for t in selected)}"
                if selected
                else "n/a"
            ),
        }
        payload = {
            "schema_version": "3.5.0-frozen80",
            "overlap_with_non_validators_prior": 0,
            "summary": summary,
            "tasks": selected,
        }
        OUT_JSON.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        eh._log(f"\n=== FROZEN80 SCREENING COMPLETE in {time.perf_counter() - t0:.1f}s ===")
        eh._log(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0 if len(selected) == TARGET_TOTAL else 2
    finally:
        for repo_dir in eh.REPOS_DIR.iterdir():
            if repo_dir.is_dir():
                eh._run(["git", "worktree", "prune"], cwd=repo_dir, timeout=20)
        shutil.rmtree(FROZEN_WT_ROOT, ignore_errors=True)
        parent = FROZEN_WT_ROOT.parent
        if parent.is_dir() and not any(parent.iterdir()):
            shutil.rmtree(parent, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
