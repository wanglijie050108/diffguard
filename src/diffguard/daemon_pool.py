"""2-slot neutral-standby hot daemon pool + zero-overwrite Tier C cold shadow verifier."""

from __future__ import annotations

import ast
import json
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from diffguard import _kernel_shared as _ks
from diffguard.diff_ast import FilePatchPlan, RepoDiffAnalysis
from diffguard.repair_context import build_repair_context, build_unreached_caller_hint
from diffguard.utils import detect_repo_src_dir, is_src_layout_root, kill_process_tree

_WORKER_SCRIPT = str(Path(__file__).resolve().with_name("hot_worker.py"))
_DEFAULT_PRELOADED_PKGS = frozenset({"pluggy", "iniconfig", "py", "pygments", "pytest", "_pytest"})
_PYTEST_HOST_RUNTIME_PKGS = frozenset({"pluggy", "pytest", "_pytest"})


def _patch_top_packages(analysis: RepoDiffAnalysis) -> set[str]:
    tops: set[str] = set()
    for p in analysis.patches:
        _import_root, rel_mod, _ = _map_import_rel(analysis.repo_path, p.src_file)
        top = rel_mod.split("/", 1)[0]
        if top.endswith(".py"):
            top = top[:-3]
        if top:
            tops.add(top)
    return tops


def _spawn_popen_kwargs(cwd: Path, env: dict[str, str]) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "env": env,
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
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
    proc: subprocess.Popen[str],
    timeout_sec: float,
    cancel_event: threading.Event | None = None,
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
    deadline = time.monotonic() + max(0.1, timeout_sec)
    line: str | None = None
    while True:
        if cancel_event is not None and cancel_event.is_set():
            kill_process_tree(proc)
            return None, False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            kill_process_tree(proc)
            return None, True
        try:
            line = res_q.get(timeout=min(0.05, remaining))
            break
        except queue.Empty:
            continue
    if not line:
        return None, False
    try:
        parsed = json.loads(line)
    except json.JSONDecodeError:
        return None, False
    return (parsed if isinstance(parsed, dict) else None), False


def _git_ls_tree_exists(repo_path: Path, ref: str, repo_rel: str) -> bool:
    p = subprocess.run(
        ["git", "ls-tree", ref, "--", repo_rel],
        cwd=str(repo_path),
        capture_output=True,
        text=True,
        timeout=15,
    )
    return p.returncode == 0 and bool(p.stdout.strip())


def _map_import_rel(repo_path: Path, src_file: str) -> tuple[Path, str, str]:
    norm = src_file.replace("\\", "/")
    src_dir = repo_path / "src"
    if norm.startswith("src/") and is_src_layout_root(repo_path):
        rel_mod = norm[4:]
        return src_dir, rel_mod, f"src/{rel_mod.split('/', 1)[0]}"
    return repo_path, norm, norm.split("/", 1)[0]


def _copy_pkg_tree(src_pkg: Path, dst_pkg: Path) -> None:
    if not dst_pkg.exists():
        shutil.copytree(
            src_pkg,
            dst_pkg,
            dirs_exist_ok=True,
            ignore=lambda _d, es: {
                e for e in es if e == "__pycache__" or e.endswith((".pyc", ".pyo"))
            },
        )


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
        elif "/" in rel_mod and target.exists():
            target.unlink()
        elif "/" not in rel_mod:
            stem = Path(rel_mod).stem
            target.write_text(
                f"raise ModuleNotFoundError(\"No module named '{stem}'\")\n", encoding="utf-8"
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
        ok, cnt = _ks.test_has_assertion(cache[tf_nid], fn_name)
        assert_map[key] = cnt
        has_assert |= ok
    return has_assert, assert_map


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
    start_nodes: list[tuple[ast.AST, list[tuple[str, int | None]]]] | None = None
    if target_funcs:
        start_nodes = []
        for i, stmt in enumerate(tree.body):
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if (None, stmt.name) in target_funcs:
                    start_nodes.append((stmt, [("body", i)]))
            elif isinstance(stmt, ast.ClassDef):
                for j, sub in enumerate(stmt.body):
                    if (
                        isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and (stmt.name, sub.name) in target_funcs
                    ):
                        start_nodes.append((sub, [("body", i), ("body", j)]))
    return _ks.generate_ast_tier1_mutants(tree, target_lines, max_mutants, start_nodes)


class _WorkerProc:
    def __init__(
        self,
        python_exe: str,
        neutral_dir: Path,
        *,
        bind_cfg: dict[str, Any] | None = None,
    ) -> None:
        self.python_exe = python_exe
        self._io_lock = threading.Lock()
        raw_cd = bind_cfg.get("cache_dir") if bind_cfg is not None else None
        self.cache_dir: Path | None = Path(str(raw_cd)) if raw_cd else None
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        if bind_cfg is not None:
            cwd = Path(bind_cfg["cwd"]).resolve()
            py_paths: list[str] = []
            if (cwd / "src").is_dir():
                py_paths.append(str(cwd / "src"))
            py_paths.append(str(cwd))
            existing = env.get("PYTHONPATH", "")
            prefix = os.pathsep.join(py_paths)
            env["PYTHONPATH"] = f"{prefix}{os.pathsep}{existing}" if existing else prefix
            spawn_cwd = cwd
            init_msg: dict[str, Any] = {"mode": "bound", **bind_cfg}
        else:
            spawn_cwd = neutral_dir
            init_msg = {"mode": "standby", "neutral_dir": str(neutral_dir)}
        self.proc: subprocess.Popen[str] = subprocess.Popen(
            [python_exe, "-u", _WORKER_SCRIPT],
            **_spawn_popen_kwargs(spawn_cwd, env),
        )
        assert self.proc.stdin and self.proc.stdout
        self.proc.stdin.write(json.dumps(init_msg) + "\n")
        self.proc.stdin.flush()
        ready = self.proc.stdout.readline()
        if not ready:
            kill_process_tree(self.proc)
            if self.cache_dir is not None:
                shutil.rmtree(self.cache_dir, ignore_errors=True)
            raise RuntimeError("hot_worker failed to emit ready signal")
        info = json.loads(ready)
        if not info.get("ready"):
            kill_process_tree(self.proc)
            if self.cache_dir is not None:
                shutil.rmtree(self.cache_dir, ignore_errors=True)
            raise RuntimeError(str(info.get("error") or "hot_worker failed to initialize"))
        self.pid = int(info["pid"])
        self.boot_ms = float(info["boot_ms"])
        self.bound = bool(info.get("bound", bind_cfg is not None))
        self.preloaded_pkgs: frozenset[str] = frozenset(
            str(x) for x in (info.get("preloaded_pkgs") or ())
        )
        self.env_key: tuple[str, str, str] | None = None

    def send_with_watchdog(
        self,
        payload: dict[str, Any],
        timeout_sec: float,
        *,
        bind_factory: Callable[[], dict[str, Any]] | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        with self._io_lock:
            assert self.proc.stdin is not None
            req = payload
            if not self.bound and bind_factory is not None and "bind" not in payload:
                req = {**payload, "bind": bind_factory()}
            if "bind" in req and isinstance(req["bind"], dict) and self.cache_dir is None:
                b_cd = req["bind"].get("cache_dir")
                if b_cd:
                    self.cache_dir = Path(str(b_cd))
            try:
                self.proc.stdin.write(json.dumps(req) + "\n")
                self.proc.stdin.flush()
            except OSError:
                return None, False
            parsed, timed_out = _read_json_with_watchdog(self.proc, timeout_sec)
            if not timed_out and parsed is not None and "bind" in req:
                self.bound = True
            return parsed, timed_out

    def close(self) -> None:
        with self._io_lock:
            if self.proc.poll() is None:
                try:
                    assert self.proc.stdin is not None
                    self.proc.stdin.write('{"cmd":"exit"}\n')
                    self.proc.stdin.flush()
                    self.proc.wait(timeout=0.5)
                except Exception:
                    kill_process_tree(self.proc)
                    try:
                        self.proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        pass
            for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            if self.cache_dir is not None:
                shutil.rmtree(self.cache_dir, ignore_errors=True)


class DaemonPool:
    """Maintains 1 active bound worker + 1 neutral blank standby worker + Tier C cold path."""

    def __init__(
        self,
        python_exe: str,
        neutral_dir: Path | None = None,
        *,
        idle_timeout_sec: float | None = 600.0,
    ) -> None:
        self.python_exe = python_exe
        self.neutral_dir = neutral_dir or Path(tempfile.gettempdir()) / "dg_v3_neutral"
        self.neutral_dir.mkdir(parents=True, exist_ok=True)
        self._idle_timeout_sec = (
            float(idle_timeout_sec)
            if (idle_timeout_sec is not None and idle_timeout_sec > 0)
            else None
        )
        self._lock = threading.Lock()
        self._active: _WorkerProc | None = None
        self._standby: _WorkerProc | None = None
        self._standby_thread: threading.Thread | None = None
        self._in_flight = 0
        self._last_activity = time.monotonic()
        self._idle_timer: threading.Timer | None = None
        self._generation = 0
        self._closed = False
        self._spawn_standby_async()
        with self._lock:
            self._arm_idle_timer_locked()

    def _arm_idle_timer_locked(self, delay: float | None = None) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None
        if self._closed or self._idle_timeout_sec is None or self._in_flight > 0:
            return
        wait_s = self._idle_timeout_sec if delay is None else max(0.01, delay)
        t = threading.Timer(wait_s, self._reap_if_idle)
        t.daemon = True
        self._idle_timer = t
        t.start()

    def _reap_if_idle(self) -> None:
        with self._lock:
            if self._closed or self._in_flight > 0 or self._idle_timeout_sec is None:
                return
            elapsed = time.monotonic() - self._last_activity
            if elapsed < self._idle_timeout_sec:
                self._arm_idle_timer_locked(self._idle_timeout_sec - elapsed)
                return
            self._generation += 1
            self._idle_timer = None
            to_kill = [w for w in (self._active, self._standby) if w is not None]
            self._active = self._standby = None
        for w in to_kill:
            w.close()

    def _spawn_standby_async(self) -> None:
        with self._lock:
            if self._closed:
                return
            gen = self._generation

        def _run() -> None:
            try:
                w = _WorkerProc(self.python_exe, self.neutral_dir)
            except Exception:
                return
            should_close = False
            with self._lock:
                if self._closed or self._standby is not None or gen != self._generation:
                    should_close = True
                else:
                    self._standby = w
            if should_close:
                w.close()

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

    def _changed_symbol_names(self, analysis: RepoDiffAnalysis) -> list[str]:
        syms: list[str] = []
        for p in analysis.patches:
            for fs in p.tier_a_funcs:
                cn, fn = fs.get("cls"), str(fs.get("name") or "")
                if fn:
                    syms.append(f"{cn}.{fn}" if cn else fn)
            for mt in p.mutant_targets:
                cn, fn = mt.get("cls"), str(mt.get("name") or "")
                if fn:
                    syms.append(f"{cn}.{fn}" if cn else fn)
        return list(dict.fromkeys(syms))

    def _attach_repair_context(self, analysis: RepoDiffAnalysis, res: dict[str, Any]) -> None:
        verdict = str(res.get("verdict") or "")
        reason = str(res.get("reason") or "")
        src_dir = detect_repo_src_dir(analysis.repo_path)
        if res.get("diff_hit_total") == 0 and verdict in ("FAIL", "WEAK_ORACLE"):
            caller_hint = build_unreached_caller_hint(
                analysis.repo_path,
                analysis.changed_src_files,
                self._changed_symbol_names(analysis),
                src_dir=src_dir,
            )
            if caller_hint:
                res["caller_hint"] = caller_hint
        if verdict != "FAIL" or reason not in ("BASELINE_FAILED", "COLLECTION_ERROR"):
            return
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
            max_chars=480,
        )
        if repair:
            res["repair_context"] = repair

    def _try_take_ready_standby(self, patched_tops: set[str]) -> _WorkerProc | None:
        with self._lock:
            sb = self._standby
            if sb is None or sb.proc.poll() is not None or (patched_tops & sb.preloaded_pkgs):
                return None
            self._standby = None
        if not self._closed:
            self._spawn_standby_async()
        return sb

    def _run_cold_via_standby(
        self,
        worker: _WorkerProc,
        *,
        cwd: Path,
        cache_dir: Path,
        test_file: str,
        nodeids: list[str],
        shadow_dirs: list[Path],
        short_circuit: bool,
        record_tb: bool,
        timeout_sec: float,
        added_symbols: list[str] | None = None,
        added_params: list[str] | None = None,
        added_modules: list[str] | None = None,
        ignore_fake_short_circuit: bool = False,
        trace_patches: list[dict[str, Any]] | None = None,
        force_trace: bool = False,
    ) -> tuple[dict[str, Any] | None, bool]:
        payload: dict[str, Any] = {
            "cmd": "cold_once",
            "mode": "cold_once",
            "cwd": str(cwd),
            "cache_dir": str(cache_dir),
            "shadow_dirs": [str(sd) for sd in shadow_dirs],
            "test_file": test_file,
            "nodeids": nodeids,
            "short_circuit": short_circuit,
            "record_tb": record_tb,
            "ignore_fake_short_circuit": ignore_fake_short_circuit,
            "added_symbols": added_symbols or [],
            "added_params": added_params or [],
            "added_modules": added_modules or [],
            "trace_patches": trace_patches or [],
            "force_trace": force_trace,
        }
        try:
            return worker.send_with_watchdog(payload, timeout_sec=timeout_sec)
        finally:
            worker.close()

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
        added_symbols: list[str] | None = None,
        added_params: list[str] | None = None,
        added_modules: list[str] | None = None,
        ignore_fake_short_circuit: bool = False,
        trace_patches: list[dict[str, Any]] | None = None,
        force_trace: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        if cancel_event is not None and cancel_event.is_set():
            return None, False
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        py_paths = [str(sd) for sd in shadow_dirs]
        if (cwd / "src").is_dir():
            py_paths.append(str(cwd / "src"))
        py_paths.append(str(cwd))
        prefix = os.pathsep.join(py_paths)
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{prefix}{os.pathsep}{existing}" if existing else prefix
        proc = subprocess.Popen(
            [self.python_exe, "-u", _WORKER_SCRIPT],
            **_spawn_popen_kwargs(cwd, env),
        )
        init_payload: dict[str, Any] = {
            "mode": "cold_once",
            "cwd": str(cwd),
            "cache_dir": str(cache_dir),
            "shadow_dirs": [str(sd) for sd in shadow_dirs],
            "test_file": test_file,
            "nodeids": nodeids,
            "short_circuit": short_circuit,
            "record_tb": record_tb,
            "ignore_fake_short_circuit": ignore_fake_short_circuit,
            "added_symbols": added_symbols or [],
            "added_params": added_params or [],
            "added_modules": added_modules or [],
            "trace_patches": trace_patches or [],
            "force_trace": force_trace,
        }
        try:
            assert proc.stdin is not None
            proc.stdin.write(json.dumps(init_payload) + "\n")
            proc.stdin.flush()
        except OSError:
            kill_process_tree(proc)
            return None, False
        parsed, timed_out = _read_json_with_watchdog(proc, timeout_sec, cancel_event=cancel_event)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            kill_process_tree(proc)
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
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
        patched_tops = _patch_top_packages(analysis)

        def _collect_err(msg: str, verdict: str = "FAIL") -> dict[str, Any]:
            return {
                "verdict": verdict,
                "scope": scope,
                "reason": msg,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }

        def _run_new_cold() -> tuple[dict[str, Any] | None, bool]:
            sb = self._try_take_ready_standby(patched_tops)
            kw: dict[str, Any] = {
                "cwd": analysis.repo_path,
                "cache_dir": tmp_root / "cache_new",
                "test_file": eff_tf,
                "nodeids": eff_nodeids,
                "shadow_dirs": [],
                "short_circuit": False,
                "record_tb": True,
                "timeout_sec": timeout_sec,
                "trace_patches": trace_payload,
            }
            if sb is not None:
                return self._run_cold_via_standby(sb, **kw)
            return self._run_cold_once(**kw)

        tmp_root = Path(tempfile.mkdtemp(prefix="dg_v3_cold_", dir=str(self.neutral_dir)))
        trace_payload = [
            {
                "src_file": p.src_file,
                "changed_lines": list(p.changed_lines),
                "new_src": p.new_src,
            }
            for p in analysis.patches
            if p.changed_lines
        ]
        cancel_old = threading.Event()
        old_exec: ThreadPoolExecutor | None = None
        old_fut: Future[tuple[dict[str, Any] | None, bool]] | None = None
        try:
            if check_head:
                shadow_old = tmp_root / "shadow_old"
                _build_old_shadow_dir(
                    analysis.repo_path, analysis.base_ref, analysis.patches, shadow_old
                )
                old_exec = ThreadPoolExecutor(max_workers=1)
                old_fut = old_exec.submit(
                    self._run_cold_once,
                    cwd=analysis.repo_path,
                    cache_dir=tmp_root / "cache_old",
                    test_file=eff_tf,
                    nodeids=eff_nodeids,
                    shadow_dirs=[shadow_old],
                    short_circuit=True,
                    record_tb=False,
                    timeout_sec=timeout_sec,
                    added_symbols=analysis.added_symbols,
                    added_params=analysis.added_params,
                    added_modules=analysis.added_modules,
                    ignore_fake_short_circuit=True,
                    cancel_event=cancel_old,
                )

            def _cancel_old_and_wait() -> None:
                if old_fut is not None:
                    cancel_old.set()
                    old_fut.result()

            new_res, new_to = _run_new_cold()
            if new_to:
                _cancel_old_and_wait()
                return _collect_err(f"Cold NEW run exceeded {timeout_sec:.2f}s watchdog", "TIMEOUT")
            if new_res is None or not new_res.get("ok"):
                _cancel_old_and_wait()
                return _collect_err(str((new_res or {}).get("error", "Cold NEW worker crashed")))
            if new_res.get("collection_errors"):
                _cancel_old_and_wait()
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
                _cancel_old_and_wait()
                out = {
                    "verdict": "FAIL",
                    "scope": scope,
                    "reason": "BASELINE_FAILED",
                    "nodeid": new_res.get("nodeid", ""),
                    "loc": new_res.get("loc", ""),
                    "stmt": new_res.get("stmt", ""),
                    "returned_hint": new_res.get("returned_hint", ""),
                    "exc": new_res.get("exc", ""),
                    "msg": new_res.get("msg", ""),
                    "tb": new_res.get("tb", ""),
                    "locals_hint": new_res.get("locals_hint", ""),
                    "also_failed": new_res.get("also_failed", ""),
                    "diff_cov": new_res.get("diff_cov", ""),
                    "diff_hit_total": new_res.get("diff_hit_total", -1),
                    "guard_trace": new_res.get("guard_trace", ""),
                    "phase": new_res.get("phase", ""),
                    "new_outcomes": new_res.get("outcomes", {}),
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }
                self._attach_repair_context(analysis, out)
                return out
            if new_res.get("all_skipped"):
                _cancel_old_and_wait()
                return {
                    "verdict": "FAIL",
                    "scope": scope,
                    "reason": "ALL_TESTS_SKIPPED",
                    "nodeid": new_res.get("nodeid", ""),
                    "exc": "Skipped",
                    "msg": new_res.get("msg", "All tests were skipped"),
                    "new_outcomes": new_res.get("outcomes", {}),
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }

            old_res: dict[str, Any] = {"outcomes": {}, "timings_ms": {}}
            old_failed = False
            old_catch_valid = False
            old_invalid_reason = ""
            head_collection_masked = False
            if check_head and old_fut is not None:
                old_raw, old_to = old_fut.result()
                if old_to:
                    return _collect_err(
                        f"Cold OLD run exceeded {timeout_sec:.2f}s watchdog", "TIMEOUT"
                    )
                if old_raw is None or not old_raw.get("ok"):
                    return _collect_err(
                        str((old_raw or {}).get("error", "Cold OLD worker crashed"))
                    )
                old_res = old_raw
                added_syms = set(analysis.added_symbols)
                added_params = set(analysis.added_params)
                added_mods = set(analysis.added_modules)
                old_failed = bool(old_res.get("phase_failed"))
                if old_res.get("collection_errors"):
                    err_txt = str(old_res.get("msg") or old_res["collection_errors"][0])[:120]
                    is_fake, fake_reason = _ks.is_absent_symbol_or_sig_error(
                        str(old_res.get("exc") or ""),
                        err_txt,
                        added_syms,
                        added_params,
                        added_mods,
                    )
                    old_failed = True
                    if is_fake and analysis.diff_kind == "MIXED":
                        head_collection_masked = True
                        sym_name = _ks.extract_backtick_name(fake_reason)
                        old_invalid_reason = (
                            f"HEAD_COLLECTION_MASKED: move import of added symbol(s) ({sym_name}) "
                            "inside test body so sibling tests run against HEAD"
                        )
                    elif is_fake:
                        old_invalid_reason = f"SIGNATURE_OR_SYMBOL_ABSENT_ON_HEAD:{fake_reason}"
                    else:
                        old_invalid_reason = f"COLLECTION_ERROR_ON_HEAD:{err_txt}"
                elif old_failed:
                    failures = list(old_res.get("failures") or ())
                    if not failures:
                        failures = [
                            {
                                "phase": str(old_res.get("phase") or ""),
                                "exc": str(old_res.get("exc") or ""),
                                "msg": str(old_res.get("msg") or ""),
                            }
                        ]
                    old_catch_valid, old_invalid_reason = _ks.evaluate_old_failures(
                        failures, added_syms, added_params, added_mods
                    )

            has_assert, assert_map = _check_tests_have_assertions(
                analysis.repo_path, eff_tf, eff_nodeids
            )
            killed = 0
            total_mut = 0
            mut_details: list[dict[str, Any]] = []
            diff_cov = ""
            diff_hit_total = -1
            guard_trace = ""
            trace_ran = False
            run_mutants = (not check_head and has_assert and not refactor) or (
                not refactor
                and has_assert
                and not old_catch_valid
                and (bool(old_invalid_reason) or not old_failed)
            )
            will_be_weak_no_invalid = bool(
                check_head
                and not refactor
                and has_assert
                and not old_catch_valid
                and not head_collection_masked
                and not old_invalid_reason
                and not old_failed
            )
            will_be_mixed_weak = bool(
                check_head
                and not refactor
                and has_assert
                and not old_catch_valid
                and analysis.diff_kind == "MIXED"
                and _ks._is_missing_added_symbol_reason(old_invalid_reason)
            )
            want_parallel_trace = bool(
                trace_payload
                and (will_be_weak_no_invalid or will_be_mixed_weak or head_collection_masked)
            )
            selected_muts: list[tuple[FilePatchPlan, Any]] = []
            if run_mutants:
                patch_cands: list[tuple[bool, str, list[tuple[FilePatchPlan, Any]]]] = []
                for patch in analysis.patches:
                    cands = _generate_whole_module_tier1_mutants(patch, max_mutants)
                    patch_cands.append(
                        (patch.has_modified_existing, patch.src_file, [(patch, m) for m in cands])
                    )
                selected_muts = _ks.select_round_robin_mutants(patch_cands, max_mutants)
                for m_idx, (patch, (mut_src, _ln, _op, _orig_s, _mut_s)) in enumerate(
                    selected_muts, start=1
                ):
                    mut_shadow = tmp_root / f"shadow_mut_{m_idx}"
                    _build_mutant_shadow_dir(analysis.repo_path, patch, mut_src, mut_shadow)

            if selected_muts or want_parallel_trace:
                max_w = min(4, max(2, os.cpu_count() or 2))
                mut_futs: dict[int, Future[tuple[dict[str, Any] | None, bool]]] = {}
                tr_fut: Future[tuple[dict[str, Any] | None, bool]] | None = None
                with ThreadPoolExecutor(max_workers=max_w) as batch_exec:
                    for m_idx in range(1, len(selected_muts) + 1):
                        mut_shadow = tmp_root / f"shadow_mut_{m_idx}"
                        mut_futs[m_idx] = batch_exec.submit(
                            self._run_cold_once,
                            cwd=analysis.repo_path,
                            cache_dir=tmp_root / f"cache_mut_{m_idx}",
                            test_file=eff_tf,
                            nodeids=eff_nodeids,
                            shadow_dirs=[mut_shadow],
                            short_circuit=True,
                            record_tb=False,
                            timeout_sec=timeout_sec,
                        )
                    if want_parallel_trace:
                        trace_ran = True
                        tr_fut = batch_exec.submit(
                            self._run_cold_once,
                            cwd=analysis.repo_path,
                            cache_dir=tmp_root / "cache_trace",
                            test_file=eff_tf,
                            nodeids=eff_nodeids,
                            shadow_dirs=[],
                            short_circuit=False,
                            record_tb=False,
                            timeout_sec=timeout_sec,
                            trace_patches=trace_payload,
                            force_trace=True,
                        )
                    for m_idx, (patch, (_mut_src, ln, op, orig_s, mut_s)) in enumerate(
                        selected_muts, start=1
                    ):
                        m_res, m_to = mut_futs[m_idx].result()
                        was_k = bool(
                            m_to
                            or m_res is None
                            or not m_res.get("ok")
                            or m_res.get("phase_failed")
                        )
                        killed += int(was_k)
                        total_mut += 1
                        mut_details.append(
                            {
                                "file": patch.src_file,
                                "line": ln,
                                "op": op,
                                "killed": was_k,
                                "orig": orig_s,
                                "mut": mut_s,
                            }
                        )
                    if tr_fut is not None:
                        tr_res, tr_to = tr_fut.result()
                        if not tr_to and tr_res is not None and tr_res.get("ok"):
                            diff_cov = str(tr_res.get("diff_cov") or "")
                            diff_hit_total = int(tr_res.get("diff_hit_total", -1))
                            guard_trace = str(tr_res.get("guard_trace") or "")

            verdict, reason = _ks.resolve_verdict(
                has_assert=has_assert,
                assert_map=assert_map,
                check_head=check_head,
                refactor=refactor,
                old_failed=old_failed,
                old_catch_valid=old_catch_valid,
                head_collection_masked=head_collection_masked,
                old_invalid_reason=old_invalid_reason,
                killed=killed,
                total_mut=total_mut,
                diff_kind=analysis.diff_kind,
            )

            counterfactual_diff = ""
            if verdict == "WEAK_ORACLE" and has_assert and check_head and not refactor:
                if trace_payload and not trace_ran:
                    tr_res, tr_to = self._run_cold_once(
                        cwd=analysis.repo_path,
                        cache_dir=tmp_root / "cache_trace",
                        test_file=eff_tf,
                        nodeids=eff_nodeids,
                        shadow_dirs=[],
                        short_circuit=False,
                        record_tb=False,
                        timeout_sec=timeout_sec,
                        trace_patches=trace_payload,
                        force_trace=True,
                    )
                    if not tr_to and tr_res is not None and tr_res.get("ok"):
                        diff_cov = str(tr_res.get("diff_cov") or "")
                        diff_hit_total = int(tr_res.get("diff_hit_total", -1))
                        guard_trace = str(tr_res.get("guard_trace") or "")
                if diff_hit_total == 0 and not old_invalid_reason and check_head:
                    mut_details = []
                    killed = 0
                    total_mut = 0
                if any(not m["killed"] for m in mut_details):
                    counterfactual_diff = (
                        "COLD_WEAK_ORACLE: changed lines ran identically on NEW & HEAD; "
                        "assert against the surviving mutant behavior(s) below"
                    )
                else:
                    counterfactual_diff = (
                        "COLD_WEAK_ORACLE: test passed identically on both NEW and HEAD; "
                        "vary inputs/edge cases or assert exact changed output/state"
                    )

            cold_out: dict[str, Any] = {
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
                "diff_cov": diff_cov,
                "diff_hit_total": diff_hit_total,
                "guard_trace": guard_trace,
                "counterfactual_diff": counterfactual_diff,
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
            self._attach_repair_context(analysis, cold_out)
            return cold_out
        finally:
            if old_fut is not None and not old_fut.done():
                cancel_old.set()
                try:
                    old_fut.result()
                except Exception:
                    pass
            if old_exec is not None:
                old_exec.shutdown(wait=True)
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
        with self._lock:
            self._in_flight += 1
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
        try:
            return self._verify_inner(
                analysis,
                test_file=test_file,
                nodeids=nodeids,
                max_mutants=max_mutants,
                timeout_sec=timeout_sec,
                refactor=refactor,
                check_head=check_head,
            )
        finally:
            with self._lock:
                self._in_flight = max(0, self._in_flight - 1)
                self._last_activity = time.monotonic()
                if self._in_flight == 0 and not self._closed:
                    self._arm_idle_timer_locked()

    def _verify_inner(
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
        patched_tops = _patch_top_packages(analysis)
        if analysis.tier == "C" or bool(patched_tops & _PYTEST_HOST_RUNTIME_PKGS):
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
            with self._lock:
                standby_preloaded = (
                    self._standby.preloaded_pkgs
                    if self._standby is not None
                    else _DEFAULT_PRELOADED_PKGS
                )
            if patched_tops & standby_preloaded:
                cache_dir = (
                    self.neutral_dir / f"cache_bound_{int(time.time() * 1000)}_{os.getpid()}"
                )
                worker = _WorkerProc(
                    self.python_exe,
                    self.neutral_dir,
                    bind_cfg={
                        "cwd": str(analysis.repo_path),
                        "cache_dir": str(cache_dir),
                        "preload_src": [],
                        "preload_tests": [],
                    },
                )
            else:
                worker = self._acquire_standby()
            worker.env_key = env_key
            to_close: _WorkerProc | None = None
            with self._lock:
                cur_act = self._active
                if cur_act is not None and cur_act.proc.poll() is None:
                    if cur_act.env_key == env_key:
                        to_close = worker
                        worker = cur_act
                        reused = True
                    else:
                        to_close = cur_act
                        self._active = worker
                else:
                    self._active = worker
            if to_close is not None:
                threading.Thread(target=to_close.close, daemon=True).start()

        payload: dict[str, Any] = {
            "cmd": "verify",
            "test_file": eff_tf,
            "nodeids": eff_nodeids,
            "patches": [p.to_payload() for p in analysis.patches if p.tier in ("A", "B")],
            "added_symbols": analysis.added_symbols,
            "added_params": analysis.added_params,
            "added_modules": analysis.added_modules,
            "diff_kind": analysis.diff_kind,
            "max_mutants": max_mutants,
            "refactor": refactor,
            "check_head": check_head,
        }

        def _make_bind() -> dict[str, Any]:
            return {
                "cwd": str(analysis.repo_path),
                "cache_dir": str(self.neutral_dir / f"cache_{worker.pid}"),
                "preload_src": [],
                "preload_tests": [],
            }

        raw, timed_out = worker.send_with_watchdog(
            payload, timeout_sec=timeout_sec, bind_factory=_make_bind
        )
        wall_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if timed_out:
            with self._lock:
                if self._active is worker:
                    self._active = None
            worker.close()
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
            self._generation += 1
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
            act, stb, th = self._active, self._standby, self._standby_thread
            self._active = self._standby = None
        for w in (act, stb):
            if w is not None:
                w.close()
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=2.0)
