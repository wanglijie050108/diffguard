"""2-slot neutral-standby hot daemon pool + zero-overwrite Tier C cold shadow verifier."""

from __future__ import annotations

import ast
import copy
import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from diffguard.diff_ast import FilePatchPlan, RepoDiffAnalysis
from diffguard.repair_context import build_repair_context
from diffguard.utils import detect_repo_src_dir, kill_process_tree

_WORKER_SCRIPT = str(Path(__file__).resolve().with_name("hot_worker.py"))
_MOD_ERR_RE = re.compile(r"No module named '([^']+)'")
_IMP_ERR_RE = re.compile(r"cannot import name '([^']+)'")
_ATTR_ERR_RE = re.compile(r"has no attribute '([^']+)'")
_NAME_ERR_RE = re.compile(r"name '([^']+)' is not defined")
_KW_ERR_RE = re.compile(r"unexpected keyword argument '([^']+)'")
_POS_ERR_RE = re.compile(r"(takes .+ positional argument|missing \d+ required)")


def _spawn_popen_kwargs(cwd: Path, env: dict[str, str]) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "env": env,
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
            subprocess, "CREATE_NO_WINDOW", 0
        )
    else:
        kwargs["start_new_session"] = True
    return kwargs


def _read_json_with_watchdog(
    proc: subprocess.Popen[str], timeout_sec: float
) -> tuple[dict[str, Any] | None, bool]:
    assert proc.stdout is not None
    res_q: queue.Queue[str | None] = queue.Queue(maxsize=1)

    def _reader() -> None:
        try:
            assert proc.stdout is not None
            res_q.put(proc.stdout.readline())
        except Exception:
            res_q.put(None)

    th = threading.Thread(target=_reader, daemon=True)
    th.start()
    try:
        line = res_q.get(timeout=max(0.1, timeout_sec))
    except queue.Empty:
        kill_process_tree(proc)
        return None, True
    if not line:
        return None, False
    try:
        parsed = json.loads(line)
    except json.JSONDecodeError:
        return None, False
    return (parsed if isinstance(parsed, dict) else None), False


def _git_ls_tree_exists(repo_path: Path, ref: str, repo_rel: str) -> bool:
    proc = subprocess.run(
        ["git", "ls-tree", ref, "--", repo_rel],
        cwd=str(repo_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    return proc.returncode == 0 and bool(proc.stdout.strip())


def _is_src_layout(repo_path: Path) -> bool:
    src_dir = repo_path / "src"
    return src_dir.is_dir() and not (src_dir / "__init__.py").is_file()


def _map_import_rel(repo_path: Path, src_file: str) -> tuple[Path, str, str]:
    """Return `(import_root, rel_under_import_root, top_pkg_repo_rel)`."""
    norm = src_file.replace("\\", "/")
    if _is_src_layout(repo_path) and norm.startswith("src/"):
        rel_mod = norm[4:]
        top_pkg = rel_mod.split("/", 1)[0]
        return repo_path / "src", rel_mod, f"src/{top_pkg}"
    top_pkg = norm.split("/", 1)[0]
    return repo_path, norm, top_pkg


def _copy_pkg_tree(src_pkg: Path, dst_pkg: Path) -> None:
    if dst_pkg.exists():
        return

    def _ignore(_dir: str, entries: list[str]) -> set[str]:
        return {e for e in entries if e == "__pycache__" or e.endswith((".pyc", ".pyo"))}

    shutil.copytree(src_pkg, dst_pkg, ignore=_ignore, dirs_exist_ok=True)


def _build_old_shadow_dir(
    repo_path: Path, base_ref: str, patches: list[FilePatchPlan], shadow_dir: Path
) -> None:
    """Materialize HEAD/base_ref shadow modules without modifying `repo_path`."""
    shadow_dir.mkdir(parents=True, exist_ok=True)
    for patch in patches:
        import_root, rel_mod, top_pkg_repo_rel = _map_import_rel(repo_path, patch.src_file)
        if "/" in rel_mod:
            top_pkg = rel_mod.split("/", 1)[0]
            if not _git_ls_tree_exists(repo_path, base_ref, top_pkg_repo_rel):
                pkg_dst = shadow_dir / top_pkg
                if pkg_dst.exists():
                    shutil.rmtree(pkg_dst, ignore_errors=True)
                (shadow_dir / f"{top_pkg}.py").write_text(
                    f"raise ModuleNotFoundError(\"No module named '{top_pkg}'\")\n",
                    encoding="utf-8",
                )
                continue
            src_pkg_dir = import_root / top_pkg
            if src_pkg_dir.is_dir():
                _copy_pkg_tree(src_pkg_dir, shadow_dir / top_pkg)
            target = shadow_dir / rel_mod
            if patch.old_exists:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(patch.old_src, encoding="utf-8")
            elif target.exists():
                target.unlink()
        else:
            target = shadow_dir / rel_mod
            if patch.old_exists:
                target.write_text(patch.old_src, encoding="utf-8")
            else:
                stem = Path(rel_mod).stem
                target.write_text(
                    f"raise ModuleNotFoundError(\"No module named '{stem}'\")\n",
                    encoding="utf-8",
                )


def _build_mutant_shadow_dir(
    repo_path: Path, patch: FilePatchPlan, mutated_src: str, shadow_dir: Path
) -> None:
    """Materialize a single mutated module in an isolated shadow directory."""
    shadow_dir.mkdir(parents=True, exist_ok=True)
    import_root, rel_mod, _ = _map_import_rel(repo_path, patch.src_file)
    if "/" in rel_mod:
        top_pkg = rel_mod.split("/", 1)[0]
        src_pkg_dir = import_root / top_pkg
        if src_pkg_dir.is_dir():
            _copy_pkg_tree(src_pkg_dir, shadow_dir / top_pkg)
    target = shadow_dir / rel_mod
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(mutated_src, encoding="utf-8")


def _check_tests_have_assertions(
    repo_path: Path, fallback_tf: str, nodeids: list[str]
) -> tuple[bool, dict[str, int]]:
    has_assert = False
    assert_map: dict[str, int] = {}
    cache: dict[str, str] = {}
    for nid in nodeids:
        tf_nid = nid.split("::", 1)[0] if "::" in nid else fallback_tf
        fn_name = nid.split("::")[-1].split("[", 1)[0]
        key = f"{tf_nid}::{fn_name}"
        if key in assert_map:
            continue
        if tf_nid not in cache:
            p = repo_path / tf_nid
            cache[tf_nid] = p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""
        cnt = 0
        ok = False
        try:
            tree = ast.parse(cache[tf_nid])
        except SyntaxError:
            ok = True
        else:
            for node in ast.walk(tree):
                if (
                    isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name == fn_name
                ):
                    for sub in ast.walk(node):
                        if isinstance(sub, ast.Assert):
                            cnt += 1
                        elif isinstance(sub, ast.Call):
                            fn = sub.func
                            name = (
                                fn.id
                                if isinstance(fn, ast.Name)
                                else (fn.attr if isinstance(fn, ast.Attribute) else "")
                            )
                            if name in ("raises", "warns", "fail") or name.startswith("assert"):
                                cnt += 1
                    ok = cnt > 0
                    break
        assert_map[key] = cnt
        if ok:
            has_assert = True
    return has_assert, assert_map


def _is_absent_symbol_or_sig_error(
    exc_type: str,
    exc_msg: str,
    added_symbols: set[str],
    added_params: set[str],
    added_modules: set[str],
) -> tuple[bool, str]:
    if not exc_type:
        return False, ""
    if exc_type == "ModuleNotFoundError" and added_modules:
        m = _MOD_ERR_RE.search(exc_msg)
        if m:
            mod_name = m.group(1)
            leaf = mod_name.rsplit(".", 1)[-1]
            top = mod_name.split(".", 1)[0]
            if mod_name in added_modules or leaf in added_modules or top in added_modules:
                return True, f"ModuleNotFoundError missing added module `{mod_name}` on HEAD"
    if exc_type == "ImportError":
        m = _IMP_ERR_RE.search(exc_msg)
        if m and m.group(1) in added_symbols:
            return True, f"ImportError missing added symbol `{m.group(1)}` on HEAD"
    if exc_type == "AttributeError":
        m = _ATTR_ERR_RE.search(exc_msg)
        if m and m.group(1) in added_symbols:
            return True, f"AttributeError missing added symbol `{m.group(1)}` on HEAD"
    if exc_type == "NameError":
        m = _NAME_ERR_RE.search(exc_msg)
        if m and m.group(1) in added_symbols:
            return True, f"NameError missing added symbol `{m.group(1)}` on HEAD"
    if exc_type == "TypeError":
        m = _KW_ERR_RE.search(exc_msg)
        if m and m.group(1) in added_params:
            return True, f"TypeError unexpected added kwarg `{m.group(1)}` on HEAD"
        if _POS_ERR_RE.search(exc_msg) and added_params:
            return True, f"TypeError signature mismatch on HEAD: {exc_msg[:80]}"
    return False, ""


def _generate_whole_module_tier1_mutants(
    patch: FilePatchPlan, max_mutants: int
) -> list[tuple[str, int, str, str, str]]:
    """Generate up to `max_mutants` whole-module AST Tier-1 mutants for Tier C shadow runs."""
    if max_mutants <= 0 or not patch.new_exists or not patch.new_src:
        return []
    try:
        tree = ast.parse(patch.new_src, filename=patch.src_file)
    except SyntaxError:
        return []
    target_lines = set(patch.changed_lines) or set(range(1, len(patch.new_src.splitlines()) + 1))
    target_funcs = {(t.get("cls"), str(t["name"])) for t in patch.mutant_targets if t.get("name")}
    out: list[tuple[str, int, str, str, str]] = []

    def _follow(root: ast.AST, path: list[tuple[str, int | None]]) -> Any:
        cur: Any = root
        for fn, idx in path:
            cur = getattr(cur, fn)
            if idx is not None:
                cur = cur[idx]
        return cur

    def _add(mt: ast.AST, ln: int, op: str, orig_s: str, mut_s: str) -> None:
        if len(out) < max_mutants:
            out.append((ast.unparse(mt), ln, op, orig_s, mut_s))

    def _walk(n: ast.AST, path: list[tuple[str, int | None]]) -> None:
        if len(out) >= max_mutants:
            return
        ln = getattr(n, "lineno", None)
        if isinstance(ln, int) and ln in target_lines:
            if isinstance(n, ast.Compare) and len(n.ops) == 1:
                op = n.ops[0]
                swap_map: list[tuple[type[ast.cmpop], ast.cmpop, str]] = [
                    (ast.Gt, ast.GtE(), "GtToGtE"),
                    (ast.GtE, ast.Gt(), "GtEToGt"),
                    (ast.Lt, ast.LtE(), "LtToLtE"),
                    (ast.LtE, ast.Lt(), "LtEToLt"),
                    (ast.Eq, ast.NotEq(), "EqToNotEq"),
                    (ast.NotEq, ast.Eq(), "NotEqToEq"),
                    (ast.IsNot, ast.Is(), "IsNotToIs"),
                    (ast.Is, ast.IsNot(), "IsToIsNot"),
                ]
                for cls_t, repl_op, tag in swap_map:
                    if isinstance(op, cls_t):
                        mt = copy.deepcopy(tree)
                        tgt = _follow(mt, path)
                        orig_s = ast.unparse(n)
                        tgt.ops[0] = repl_op
                        _add(mt, ln, f"Compare_{tag}", orig_s, ast.unparse(tgt))
                        break
            elif isinstance(n, ast.BoolOp) and isinstance(n.op, (ast.And, ast.Or)):
                mt = copy.deepcopy(tree)
                tgt = _follow(mt, path)
                tgt.op = ast.Or() if isinstance(n.op, ast.And) else ast.And()
                tag = "AndToOr" if isinstance(n.op, ast.And) else "OrToAnd"
                _add(mt, ln, f"BoolOp_{tag}", ast.unparse(n), ast.unparse(tgt))
            elif isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not):
                mt = copy.deepcopy(tree)
                parent = _follow(mt, path[:-1])
                fn_k, idx = path[-1]
                repl = copy.deepcopy(n.operand)
                if idx is None:
                    setattr(parent, fn_k, repl)
                else:
                    getattr(parent, fn_k)[idx] = repl
                _add(mt, ln, "UnaryNotDrop", ast.unparse(n), ast.unparse(repl))
            elif (
                isinstance(n, ast.Return)
                and n.value is not None
                and not (isinstance(n.value, ast.Constant) and n.value.value is None)
            ):
                mt = copy.deepcopy(tree)
                tgt = _follow(mt, path)
                tgt.value = ast.Constant(value=None)
                _add(mt, ln, "ReturnNone", ast.unparse(n), ast.unparse(tgt))
            elif isinstance(n, ast.If):
                mt = copy.deepcopy(tree)
                tgt = _follow(mt, path)
                orig_s = ast.unparse(n.test)
                tgt.test = ast.Constant(value=True)
                _add(mt, ln, "BranchToTrue", orig_s, "True")

        for field_name, val in ast.iter_fields(n):
            if isinstance(val, list):
                for i, item in enumerate(val):
                    if isinstance(item, ast.AST):
                        _walk(item, [*path, (field_name, i)])
            elif isinstance(val, ast.AST):
                _walk(val, [*path, (field_name, None)])

    if target_funcs:
        for i, stmt in enumerate(tree.body):
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if (None, stmt.name) in target_funcs:
                    _walk(stmt, [("body", i)])
            elif isinstance(stmt, ast.ClassDef):
                for j, sub in enumerate(stmt.body):
                    if (
                        isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and (stmt.name, sub.name) in target_funcs
                    ):
                        _walk(sub, [("body", i), ("body", j)])
    else:
        _walk(tree, [])
    return out


class _WorkerProc:
    def __init__(self, python_exe: str, neutral_dir: Path) -> None:
        self.python_exe = python_exe
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        self.proc: subprocess.Popen[str] = subprocess.Popen(
            [python_exe, "-u", _WORKER_SCRIPT],
            **_spawn_popen_kwargs(neutral_dir, env),
        )
        assert self.proc.stdin and self.proc.stdout
        self.proc.stdin.write(
            json.dumps({"mode": "standby", "neutral_dir": str(neutral_dir)}) + "\n"
        )
        self.proc.stdin.flush()
        ready = self.proc.stdout.readline()
        if not ready:
            kill_process_tree(self.proc)
            raise RuntimeError("Standby hot_worker failed to emit ready signal")
        info = json.loads(ready)
        self.pid = int(info["pid"])
        self.boot_ms = float(info["boot_ms"])
        self.bound = False
        self.env_key: tuple[str, str, str] | None = None

    def send_with_watchdog(
        self, payload: dict[str, Any], timeout_sec: float
    ) -> tuple[dict[str, Any] | None, bool]:
        assert self.proc.stdin is not None
        try:
            self.proc.stdin.write(json.dumps(payload) + "\n")
            self.proc.stdin.flush()
        except OSError:
            return None, False
        parsed, timed_out = _read_json_with_watchdog(self.proc, timeout_sec)
        if not timed_out and parsed is not None and "bind" in payload:
            self.bound = True
        return parsed, timed_out

    def close(self) -> None:
        if self.proc.poll() is None:
            try:
                assert self.proc.stdin is not None
                self.proc.stdin.write('{"cmd":"exit"}\n')
                self.proc.stdin.flush()
                self.proc.wait(timeout=1.5)
            except Exception:
                kill_process_tree(self.proc)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


class DaemonPool:
    """Maintains 1 active bound worker + 1 neutral blank standby worker + Tier C cold path."""

    def __init__(self, python_exe: str, neutral_dir: Path | None = None) -> None:
        self.python_exe = python_exe
        self.neutral_dir = neutral_dir or Path(tempfile.gettempdir()) / "dg_v3_neutral"
        self.neutral_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._active: _WorkerProc | None = None
        self._standby: _WorkerProc | None = None
        self._standby_thread: threading.Thread | None = None
        self._closed = False
        self._spawn_standby_async()

    def _spawn_standby_async(self) -> None:
        def _run() -> None:
            try:
                w = _WorkerProc(self.python_exe, self.neutral_dir)
            except Exception:
                return
            with self._lock:
                if self._closed or self._standby is not None:
                    w.close()
                    return
                self._standby = w

        th = threading.Thread(target=_run, daemon=True, name="dg-v3-standby")
        self._standby_thread = th
        th.start()

    def _acquire_standby(self) -> _WorkerProc:
        with self._lock:
            w = self._standby
            self._standby = None
            th = self._standby_thread
        if w is None and th is not None and th.is_alive():
            th.join(timeout=2.0)
            with self._lock:
                w = self._standby
                self._standby = None
        if w is None or w.proc.poll() is not None:
            w = _WorkerProc(self.python_exe, self.neutral_dir)
        self._spawn_standby_async()
        return w

    def _attach_repair_context(self, analysis: RepoDiffAnalysis, res: dict[str, Any]) -> None:
        if res.get("verdict") != "FAIL":
            return
        if res.get("reason") not in ("BASELINE_FAILED", "COLLECTION_ERROR"):
            return
        src_dir = detect_repo_src_dir(analysis.repo_path)
        repair = build_repair_context(
            analysis.repo_path,
            changed_src_files=analysis.changed_src_files,
            nodeid=str(res.get("nodeid") or ""),
            loc=str(res.get("loc") or ""),
            exc=str(res.get("exc") or ""),
            msg=str(res.get("msg") or ""),
            tb=str(res.get("tb") or ""),
            stmt=str(res.get("stmt") or ""),
            src_dir=src_dir,
        )
        if repair:
            res["repair_context"] = repair

    def _run_cold_once(
        self,
        *,
        cwd: Path,
        cache_dir: Path,
        test_file: str,
        nodeids: list[str],
        shadow_dirs: list[Path],
        short_circuit: bool,
        record_tb: bool,
        timeout_sec: float,
    ) -> tuple[dict[str, Any] | None, bool]:
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        if shadow_dirs:
            prefix = os.pathsep.join(str(sd) for sd in shadow_dirs)
            existing = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = f"{prefix}{os.pathsep}{existing}" if existing else prefix
        proc = subprocess.Popen(
            [self.python_exe, "-u", _WORKER_SCRIPT],
            **_spawn_popen_kwargs(cwd, env),
        )
        init_payload = {
            "mode": "cold_once",
            "cwd": str(cwd),
            "cache_dir": str(cache_dir),
            "shadow_dirs": [str(sd) for sd in shadow_dirs],
            "test_file": test_file,
            "nodeids": nodeids,
            "short_circuit": short_circuit,
            "record_tb": record_tb,
        }
        try:
            assert proc.stdin is not None
            proc.stdin.write(json.dumps(init_payload) + "\n")
            proc.stdin.flush()
        except OSError:
            kill_process_tree(proc)
            return None, False
        parsed, timed_out = _read_json_with_watchdog(proc, timeout_sec)
        if not timed_out:
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                kill_process_tree(proc)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        return parsed, timed_out

    def _verify_cold_isolated(
        self,
        analysis: RepoDiffAnalysis,
        eff_tf: str,
        eff_nodeids: list[str],
        *,
        max_mutants: int,
        timeout_sec: float,
        refactor: bool,
        check_head: bool = True,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        scope = f"COLD_ISOLATED({len(eff_nodeids)})"
        tmp_root = Path(tempfile.mkdtemp(prefix="dg_v3_cold_", dir=str(self.neutral_dir)))
        try:
            new_res, new_to = self._run_cold_once(
                cwd=analysis.repo_path,
                cache_dir=tmp_root / "cache_new",
                test_file=eff_tf,
                nodeids=eff_nodeids,
                shadow_dirs=[],
                short_circuit=False,
                record_tb=True,
                timeout_sec=timeout_sec,
            )
            if new_to:
                return {
                    "verdict": "TIMEOUT",
                    "scope": scope,
                    "reason": f"Cold NEW run exceeded {timeout_sec:.2f}s watchdog",
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }
            if new_res is None or not new_res.get("ok"):
                return {
                    "verdict": "FAIL",
                    "scope": scope,
                    "reason": str((new_res or {}).get("error", "Cold NEW worker crashed")),
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }
            if new_res.get("collection_errors"):
                out: dict[str, Any] = {
                    "verdict": "FAIL",
                    "scope": scope,
                    "reason": "COLLECTION_ERROR",
                    "nodeid": new_res.get("nodeid", ""),
                    "loc": new_res.get("loc", ""),
                    "exc": new_res.get("exc", "CollectionError"),
                    "msg": new_res.get("msg", "collection failed"),
                    "tb": new_res.get("tb", ""),
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }
                self._attach_repair_context(analysis, out)
                return out
            if new_res.get("phase_failed"):
                out = {
                    "verdict": "FAIL",
                    "scope": scope,
                    "reason": "BASELINE_FAILED",
                    "nodeid": new_res.get("nodeid", ""),
                    "loc": new_res.get("loc", ""),
                    "stmt": new_res.get("stmt", ""),
                    "exc": new_res.get("exc", ""),
                    "msg": new_res.get("msg", ""),
                    "tb": new_res.get("tb", ""),
                    "phase": new_res.get("phase", ""),
                    "new_outcomes": new_res.get("outcomes", {}),
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }
                self._attach_repair_context(analysis, out)
                return out

            old_res: dict[str, Any] = {"outcomes": {}, "timings_ms": {}}
            old_failed = False
            old_catch_valid = False
            old_invalid_reason = ""
            if check_head:
                shadow_old = tmp_root / "shadow_old"
                _build_old_shadow_dir(
                    analysis.repo_path, analysis.base_ref, analysis.patches, shadow_old
                )
                old_raw, old_to = self._run_cold_once(
                    cwd=analysis.repo_path,
                    cache_dir=tmp_root / "cache_old",
                    test_file=eff_tf,
                    nodeids=eff_nodeids,
                    shadow_dirs=[shadow_old],
                    short_circuit=True,
                    record_tb=False,
                    timeout_sec=timeout_sec,
                )
                if old_to:
                    return {
                        "verdict": "TIMEOUT",
                        "scope": scope,
                        "reason": f"Cold OLD run exceeded {timeout_sec:.2f}s watchdog",
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    }
                if old_raw is None or not old_raw.get("ok"):
                    return {
                        "verdict": "FAIL",
                        "scope": scope,
                        "reason": str((old_raw or {}).get("error", "Cold OLD worker crashed")),
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    }
                old_res = old_raw
                added_syms = set(analysis.added_symbols)
                added_params = set(analysis.added_params)
                added_mods = set(analysis.added_modules)
                old_failed = bool(old_res.get("phase_failed"))
                if old_res.get("collection_errors"):
                    err_txt = str(old_res.get("msg") or old_res["collection_errors"][0])[:120]
                    is_fake, fake_reason = _is_absent_symbol_or_sig_error(
                        str(old_res.get("exc") or ""),
                        err_txt,
                        added_syms,
                        added_params,
                        added_mods,
                    )
                    old_failed = True
                    old_invalid_reason = (
                        f"SIGNATURE_OR_SYMBOL_ABSENT_ON_HEAD:{fake_reason}"
                        if is_fake
                        else f"COLLECTION_ERROR_ON_HEAD:{err_txt}"
                    )
                elif old_failed:
                    old_phase = str(old_res.get("phase") or "")
                    old_exc = str(old_res.get("exc") or "")
                    old_msg = str(old_res.get("msg") or "")
                    if old_phase != "call":
                        old_invalid_reason = f"NON_CALL_PHASE_FAIL:{old_phase}:{old_exc}"
                    else:
                        is_fake, fake_reason = _is_absent_symbol_or_sig_error(
                            old_exc, old_msg, added_syms, added_params, added_mods
                        )
                        if is_fake:
                            old_invalid_reason = f"SIGNATURE_OR_SYMBOL_ABSENT_ON_HEAD:{fake_reason}"
                        else:
                            old_catch_valid = True

            has_assert, assert_map = _check_tests_have_assertions(
                analysis.repo_path, eff_tf, eff_nodeids
            )
            killed = 0
            total_mut = 0
            mut_details: list[dict[str, Any]] = []
            run_mutants = (not check_head and has_assert and not refactor) or (
                not refactor and has_assert and not old_catch_valid and bool(old_invalid_reason)
            )
            if run_mutants:
                remaining = max_mutants
                m_idx = 0
                for patch in analysis.patches:
                    if remaining <= 0:
                        break
                    for mut_src, ln, op, orig_s, mut_s in _generate_whole_module_tier1_mutants(
                        patch, remaining
                    ):
                        m_idx += 1
                        mut_shadow = tmp_root / f"shadow_mut_{m_idx}"
                        _build_mutant_shadow_dir(analysis.repo_path, patch, mut_src, mut_shadow)
                        m_res, m_to = self._run_cold_once(
                            cwd=analysis.repo_path,
                            cache_dir=tmp_root / f"cache_mut_{m_idx}",
                            test_file=eff_tf,
                            nodeids=eff_nodeids,
                            shadow_dirs=[mut_shadow],
                            short_circuit=True,
                            record_tb=False,
                            timeout_sec=timeout_sec,
                        )
                        was_k = bool(
                            m_to
                            or m_res is None
                            or not m_res.get("ok")
                            or m_res.get("phase_failed")
                        )
                        killed += int(was_k)
                        total_mut += 1
                        remaining -= 1
                        mut_details.append(
                            {
                                "line": ln,
                                "op": op,
                                "killed": was_k,
                                "orig": orig_s,
                                "mut": mut_s,
                            }
                        )

            if not has_assert:
                verdict = "WEAK_ORACLE"
                reason = f"NO_ASSERTION:{assert_map}"
            elif not check_head:
                if total_mut == 0:
                    verdict = "WARN"
                    reason = "PURE_MUTATION_NO_APPLICABLE_MUTANTS"
                elif killed == total_mut:
                    verdict = "PASS"
                    reason = "PURE_MUTATION_KILLED"
                else:
                    verdict = "WEAK_ORACLE"
                    reason = f"SURVIVED_MUTANTS:{total_mut - killed}/{total_mut}"
            elif refactor:
                verdict = "PASS" if not old_failed else "FAIL"
                reason = "REFACTOR_EQUIVALENT" if not old_failed else "REFACTOR_BEHAVIOR_CHANGED"
            elif old_catch_valid:
                verdict = "PASS"
                reason = "CAUGHT_HEAD_DIFF"
            elif old_invalid_reason:
                if total_mut > 0 and killed == total_mut:
                    verdict = "PASS"
                    reason = f"NEW_SYMBOL_MUTANTS_KILLED ({old_invalid_reason})"
                else:
                    verdict = "WEAK_ORACLE"
                    reason = old_invalid_reason
            else:
                verdict = "WEAK_ORACLE"
                reason = "NEW=PASS & OLD=PASS on HEAD counterfactual diff"

            return {
                "verdict": verdict,
                "scope": scope,
                "reason": reason,
                "has_assert": has_assert,
                "old_failed": old_failed,
                "old_catch_valid": old_catch_valid,
                "old_invalid_reason": old_invalid_reason,
                "killed_mutants": killed,
                "total_mutants": total_mut,
                "mutants": mut_details,
                "new_outcomes": new_res.get("outcomes", {}),
                "old_outcomes": old_res.get("outcomes", {}),
                "reused_worker": False,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "timings_ms": {
                    "new_cold": new_res.get("timings_ms", {}),
                    "old_cold": old_res.get("timings_ms", {}),
                    "total": round((time.perf_counter() - t0) * 1000.0, 2),
                },
            }
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)

    def verify(
        self,
        analysis: RepoDiffAnalysis,
        *,
        test_file: str | None = None,
        nodeids: list[str] | None = None,
        max_mutants: int = 3,
        timeout_sec: float = 5.0,
        refactor: bool = False,
        check_head: bool = True,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        eff_nodeids = nodeids if nodeids is not None else analysis.added_test_nodeids
        if analysis.tier == "NONE":
            return {
                "verdict": "NO_SOURCE_DIFF",
                "scope": "NO_SOURCE_DIFF",
                "reason": "No Python source diff detected.",
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        if not eff_nodeids:
            return {
                "verdict": "NO_ADDED_TESTS",
                "scope": "NO_ADDED_TESTS",
                "reason": "No added/modified leaf test functions detected.",
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        eff_tf = test_file or eff_nodeids[0].split("::", 1)[0]
        if analysis.tier == "C":
            return self._verify_cold_isolated(
                analysis,
                eff_tf,
                eff_nodeids,
                max_mutants=max_mutants,
                timeout_sec=timeout_sec,
                refactor=refactor,
                check_head=check_head,
            )

        env_key = (str(analysis.repo_path), analysis.base_ref, analysis.env_fingerprint)
        reused = False
        with self._lock:
            if (
                self._active is not None
                and self._active.proc.poll() is None
                and self._active.env_key == env_key
            ):
                worker = self._active
                reused = True
            else:
                old = self._active
                self._active = None
                worker = None
                if old is not None:
                    threading.Thread(target=old.close, daemon=True).start()

        if worker is None:
            worker = self._acquire_standby()
            worker.env_key = env_key
            with self._lock:
                self._active = worker

        payload: dict[str, Any] = {
            "cmd": "verify",
            "test_file": eff_tf,
            "nodeids": eff_nodeids,
            "patches": [p.to_payload() for p in analysis.patches if p.tier in ("A", "B")],
            "added_symbols": analysis.added_symbols,
            "added_params": analysis.added_params,
            "added_modules": analysis.added_modules,
            "max_mutants": max_mutants,
            "refactor": refactor,
            "check_head": check_head,
        }
        if not worker.bound:
            cache_dir = self.neutral_dir / f"cache_{worker.pid}"
            payload["bind"] = {
                "cwd": str(analysis.repo_path),
                "cache_dir": str(cache_dir),
                "preload_src": [],
                "preload_tests": [],
            }

        raw, timed_out = worker.send_with_watchdog(payload, timeout_sec=timeout_sec)
        wall_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if timed_out:
            with self._lock:
                if self._active is worker:
                    self._active = None
            self._spawn_standby_async()
            return {
                "verdict": "TIMEOUT",
                "scope": f"FAST_ADDED_NODEIDS({len(eff_nodeids)})",
                "reason": f"Worker exceeded {timeout_sec:.2f}s watchdog; killed & standby promoted",
                "elapsed_ms": wall_ms,
                "reused_worker": reused,
                "recovered_pid": worker.pid,
            }
        if raw is None or not raw.get("ok"):
            with self._lock:
                if self._active is worker:
                    self._active = None
            worker.close()
            self._spawn_standby_async()
            err = (raw or {}).get("error", "Worker crashed")
            return {
                "verdict": "FAIL",
                "scope": f"FAST_ADDED_NODEIDS({len(eff_nodeids)})",
                "reason": str(err),
                "elapsed_ms": wall_ms,
                "reused_worker": reused,
            }
        raw["scope"] = f"FAST_ADDED_NODEIDS({len(eff_nodeids)})"
        raw["elapsed_ms"] = wall_ms
        raw["reused_worker"] = reused
        self._attach_repair_context(analysis, raw)
        return raw

    def close(self) -> None:
        with self._lock:
            self._closed = True
            act, stb = self._active, self._standby
            self._active = None
            self._standby = None
        if act is not None:
            act.close()
        if stb is not None:
            stb.close()
