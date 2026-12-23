"""Pre-warmed one-shot disposable pytest worker pool with PEP 669 sys.monitoring."""

from __future__ import annotations

import asyncio
import atexit
import json
import os
import subprocess
import tempfile
import threading
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from diffguard.sandbox.runner import _kill_process_tree

_DISABLE_VALUES = frozenset({"1", "true", "yes"})
_INTERNAL_TB_MARKERS = (
    "site-packages/pluggy/",
    "/pluggy/_",
    "pluggy/_",
    "site-packages/_pytest/",
    "/_pytest/",
)


def _strip_pluggy_frames(raw_tb: str) -> str:
    """Drop internal pluggy/_pytest wrapper frames while keeping user frames and `E   ` lines."""
    if not raw_tb:
        return raw_tb
    kept: list[str] = []
    skip_block = False
    for line in raw_tb.splitlines():
        if line.startswith(("E ", "E\t")):
            skip_block = False
            kept.append(line)
            continue
        is_header = not line.startswith((" ", "\t")) and ": in " in line
        if is_header:
            norm = line.replace("\\", "/")
            skip_block = any(m in norm for m in _INTERNAL_TB_MARKERS)
            if not skip_block:
                kept.append(line)
            continue
        if skip_block:
            if line.startswith(("    ", "\t")) or not line.strip():
                continue
            skip_block = False
        kept.append(line)
    filtered = "\n".join(kept).strip()
    return filtered or raw_tb


# Child script strictly imports ONLY stdlib + pytest before receiving a task.
_WORKER_SCRIPT = r"""
import contextlib, importlib.abc, importlib.machinery, importlib.util
import io, json, os, sys, time, types
import pytest

_NON_FUNC_SCOPES = ("session", "module", "package")
_BUILTIN_PREFIXES = ("_pytest.", "pytest.", "pytest_", "anyio.", "pluggy.")
_INTERNAL_TB_MARKERS = (
    "site-packages/pluggy/",
    "/pluggy/_",
    "pluggy/_",
    "site-packages/_pytest/",
    "/_pytest/",
)

def _strip_pluggy_frames(raw_tb):
    if not raw_tb:
        return raw_tb
    kept = []
    skip_block = False
    for line in raw_tb.splitlines():
        if line.startswith(("E ", "E\t")):
            skip_block = False
            kept.append(line)
            continue
        is_header = not line.startswith((" ", "\t")) and ": in " in line
        if is_header:
            norm = line.replace("\\", "/")
            skip_block = any(m in norm for m in _INTERNAL_TB_MARKERS)
            if not skip_block:
                kept.append(line)
            continue
        if skip_block:
            if line.startswith(("    ", "\t")) or not line.strip():
                continue
            skip_block = False
        kept.append(line)
    filtered = "\n".join(kept).strip()
    return filtered or raw_tb

def _norm(p):
    return os.path.normcase(os.path.abspath(p))

class _OverrideLoader(importlib.abc.SourceLoader):
    def __init__(self, target_path, source_bytes):
        self._target_path = target_path
        self._source_bytes = source_bytes
    def get_filename(self, fullname):
        return self._target_path
    def get_data(self, path):
        return self._source_bytes

class _OverrideFinder(importlib.abc.MetaPathFinder):
    def __init__(self, overrides):
        self._by_norm = {
            _norm(k): (os.path.abspath(k), v.encode("utf-8")) for k, v in overrides.items()
        }
        self.hit_files = set()
        self._busy = False
    def find_spec(self, fullname, path, target=None):
        if self._busy:
            return None
        self._busy = True
        try:
            spec = importlib.machinery.PathFinder.find_spec(fullname, path, target)
            if spec and spec.origin:
                key = _norm(spec.origin)
                entry = self._by_norm.get(key)
                if entry is not None:
                    self.hit_files.add(key)
                    t_abs, src_bytes = entry
                    loader = _OverrideLoader(t_abs, src_bytes)
                    return importlib.util.spec_from_loader(
                        fullname,
                        loader,
                        origin=t_abs,
                        is_package=spec.submodule_search_locations is not None,
                    )
            return None
        finally:
            self._busy = False

class _SingleSessionPlugin:
    def __init__(self, state_mod, finder, task, mon_state):
        self.state_mod = state_mod
        self.finder = finder
        self.task = task
        self.mon_state = mon_state
        self.baseline_failures = []
        self.passed_count = 0
        self.failed_count = 0
        self.baseline_exit_code = 0
        self.mutant_results = []
        self.schemata_abort_reason = None
        self._phase_failed = False
        self._fail_exc = None
        self._fail_nodeid = None
        self._fail_msg = ""
        self._fail_tb = ""

    def pytest_runtest_makereport(self, item, call):
        if call.excinfo is not None:
            typename = call.excinfo.typename
            if typename in ("Skipped", "XFailed"):
                return
            is_base = self.state_mod.current == 0
            msg = ""
            tb = ""
            if is_base:
                msg = str(call.excinfo.value)[:500]
                raw_repr = None
                if hasattr(item, "_repr_failure_py"):
                    try:
                        raw_repr = item._repr_failure_py(call.excinfo, style="short")
                    except Exception:
                        raw_repr = None
                if raw_repr is None:
                    raw_repr = call.excinfo.getrepr(style="short")
                tb = _strip_pluggy_frames(str(raw_repr))[-1500:]
            if not self._phase_failed:
                self._phase_failed = True
                self._fail_exc = typename
                self._fail_nodeid = item.nodeid
                if is_base:
                    self._fail_msg = msg
                    self._fail_tb = tb
            if is_base:
                self.baseline_failures.append({
                    "test_name": item.nodeid,
                    "message": msg,
                    "traceback": tb,
                })
        elif call.when == "call" and self.state_mod.current == 0:
            self.passed_count += 1

    def _detect_non_func_fixture(self, items):
        for item in items:
            fi = getattr(item, "_fixtureinfo", None)
            defs_map = getattr(fi, "name2fixturedefs", None) or {}
            for name, defs in defs_map.items():
                for fdef in defs:
                    scope = getattr(fdef, "scope", "function")
                    if scope not in _NON_FUNC_SCOPES:
                        continue
                    mod = getattr(getattr(fdef, "func", None), "__module__", "") or ""
                    if mod.startswith(_BUILTIN_PREFIXES):
                        continue
                    return f"non_function_fixture:{name}({scope})"
        return None

    def _disable_monitoring(self):
        ms = self.mon_state
        if ms and ms.get("active"):
            mon = sys.monitoring
            mon.set_events(ms["tool_id"], 0)
            mon.free_tool_id(ms["tool_id"])
            ms["active"] = False

    def _run_items(self, session, items, short_circuit):
        self._phase_failed = False
        self._fail_exc = None
        self._fail_nodeid = None
        self._fail_msg = ""
        self._fail_tb = ""
        for idx, item in enumerate(items):
            nextitem = items[idx + 1] if idx + 1 < len(items) else None
            item.ihook.pytest_runtest_protocol(item=item, nextitem=nextitem)
            if self._phase_failed and short_circuit:
                if nextitem is not None:
                    session._setupstate.teardown_exact(None)
                break
        return self._phase_failed

    def pytest_runtestloop(self, session):
        items = list(session.items)
        if self.task.get("mutant_meta"):
            self.schemata_abort_reason = self._detect_non_func_fixture(items)

        self.state_mod.current = 0
        if not items:
            self.baseline_exit_code = 5
            self._disable_monitoring()
            return True

        base_failed = self._run_items(session, items, short_circuit=False)
        self._disable_monitoring()
        if base_failed:
            self.failed_count = max(1, len(self.baseline_failures))
            self.baseline_exit_code = 1
        else:
            self.baseline_exit_code = 0

        raw_exec = self.task.get("exec_changed_by_file") or {}
        raw_hits = self.mon_state["hits"] if self.mon_state else {}
        uncovered_norm = {}
        for orig_abs, exec_lines in raw_exec.items():
            np = _norm(orig_abs)
            hit_set = raw_hits.get(np, set())
            missing = {int(ln) for ln in exec_lines if int(ln) not in hit_set}
            if missing:
                uncovered_norm[np] = missing

        mutant_meta = self.task.get("mutant_meta") or []
        if self.baseline_exit_code == 0 and mutant_meta and self.schemata_abort_reason is None:
            budget = self.task.get("batch_budget_sec")
            deadline = (time.monotonic() + float(budget)) if budget is not None else None
            for meta in mutant_meta:
                m_idx = int(meta["index"])
                f_norm = _norm(meta["file_abs"])
                span = [int(ln) for ln in meta["line_span"]]
                fp_uncov = uncovered_norm.get(f_norm)
                if fp_uncov and all(ln in fp_uncov for ln in span):
                    self.mutant_results.append({
                        "index": m_idx,
                        "status": "no_coverage",
                        "exc_type": None,
                        "killing_test": None,
                        "duration_ms": 0,
                    })
                    continue
                if deadline is not None and time.monotonic() >= deadline:
                    self.mutant_results.append({
                        "index": m_idx,
                        "status": "unevaluated",
                        "exc_type": None,
                        "killing_test": None,
                        "duration_ms": 0,
                    })
                    continue
                self.state_mod.current = m_idx
                t0 = time.perf_counter()
                failed = self._run_items(session, items, short_circuit=True)
                dur_ms = int(round((time.perf_counter() - t0) * 1000.0))
                if f_norm not in self.finder.hit_files:
                    status = "hook_missed"
                elif failed:
                    status = "killed"
                else:
                    status = "survived"
                self.mutant_results.append({
                    "index": m_idx,
                    "status": status,
                    "exc_type": self._fail_exc if failed else None,
                    "killing_test": self._fail_nodeid if failed else None,
                    "duration_ms": dur_ms,
                })
        return True

def _main():
    real_out = sys.stdout
    real_out.write(json.dumps({"ready": True, "pid": os.getpid()}) + "\n")
    real_out.flush()
    line = sys.stdin.readline()
    if not line:
        os._exit(0)
    task = json.loads(line)
    run_tmp = task.get("run_tmp")
    if run_tmp:
        os.makedirs(run_tmp, exist_ok=True)
        os.environ["TEMP"] = run_tmp
        os.environ["TMP"] = run_tmp
        os.environ["TMPDIR"] = run_tmp
    os.chdir(task["cwd"])
    for p in reversed(task.get("pythonpath") or []):
        if p not in sys.path:
            sys.path.insert(0, p)

    state_mod = types.ModuleType("_dg_mut_state")
    state_mod.current = 0
    sys.modules["_dg_mut_state"] = state_mod

    finder = _OverrideFinder(task.get("file_overrides") or {})
    sys.meta_path.insert(0, finder)

    mon_state = None
    raw_targets = task.get("target_lines_by_file") or {}
    if raw_targets and hasattr(sys, "monitoring"):
        target_sets = {_norm(fp): {int(x) for x in lns} for fp, lns in raw_targets.items()}
        line_maps = {
            _norm(fp): {int(k): int(v) for k, v in mp.items()}
            for fp, mp in (task.get("line_maps_by_file") or {}).items()
        }
        hits = {np: set() for np in target_sets}
        norm_cache = {}
        mon = sys.monitoring
        ev = mon.events
        tool_id = 2
        mon.use_tool_id(tool_id, "diffguard_fast_cov")

        def _on_py_start(code, offset):
            fn = code.co_filename
            np = norm_cache.get(fn)
            if np is None:
                np = _norm(fn) if fn and not fn.startswith("<") else ""
                norm_cache[fn] = np
            if np in target_sets:
                mon.set_local_events(tool_id, code, ev.LINE)
            return mon.DISABLE

        def _on_line(code, lineno):
            np = norm_cache.get(code.co_filename)
            if np is not None:
                lmap = line_maps.get(np)
                orig_ln = lmap.get(lineno, lineno) if lmap is not None else lineno
                if orig_ln in target_sets[np]:
                    hits[np].add(orig_ln)
            return mon.DISABLE

        mon.register_callback(tool_id, ev.PY_START, _on_py_start)
        mon.register_callback(tool_id, ev.LINE, _on_line)
        mon.set_events(tool_id, ev.PY_START)
        mon_state = {"tool_id": tool_id, "hits": hits, "active": True}

    plug = _SingleSessionPlugin(state_mod, finder, task, mon_state)
    buf_out = io.StringIO()
    buf_err = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
            pytest_rc = int(pytest.main(task["pytest_args"], plugins=[plug]))
    finally:
        plug._disable_monitoring()

    out_hits = {}
    if mon_state is not None:
        for orig_fp in raw_targets:
            out_hits[orig_fp] = sorted(mon_state["hits"].get(_norm(orig_fp), set()))

    base_rc = plug.baseline_exit_code if pytest_rc in (0, 1, 5) else pytest_rc
    payload = {
        "pid": os.getpid(),
        "pytest_exit_code": pytest_rc,
        "baseline_exit_code": base_rc,
        "baseline_passed": base_rc == 0,
        "baseline_failures": plug.baseline_failures,
        "passed_count": plug.passed_count,
        "failed_count": plug.failed_count,
        "executed_tests_count": plug.passed_count + plug.failed_count,
        "hit_lines_by_file": out_hits,
        "schemata_abort_reason": plug.schemata_abort_reason,
        "mutant_results": plug.mutant_results,
        "hook_hit": bool(finder.hit_files) if (task.get("file_overrides")) else True,
        "stdout_tail": buf_out.getvalue()[-400:],
        "stderr_tail": buf_err.getvalue()[-400:],
    }
    real_out.write(json.dumps(payload) + "\n")
    real_out.flush()
    os._exit(0)

if __name__ == "__main__":
    _main()
"""


def warm_worker_disabled() -> bool:
    """Return True when background pre-warming is disabled via env var."""
    return os.environ.get("DIFFGUARD_DISABLE_WARM_WORKER", "").strip().lower() in _DISABLE_VALUES


def _spawn_blank_worker(target_python: str) -> subprocess.Popen[str]:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    kwargs: dict[str, Any] = {
        "cwd": tempfile.gettempdir() if Path(tempfile.gettempdir()).is_dir() else None,
        "env": env,
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen([target_python, "-u", "-c", _WORKER_SCRIPT], **kwargs)


def _wait_ready(proc: subprocess.Popen[str]) -> bool:
    if proc.stdout is None:
        return False
    try:
        line = proc.stdout.readline()
        if not line:
            return False
        data = json.loads(line)
        return bool(data.get("ready"))
    except (OSError, ValueError):
        return False


def _communicate_one_shot(
    proc: subprocess.Popen[str],
    payload: dict[str, Any],
    timeout_sec: float | None,
) -> tuple[dict[str, Any] | None, bool]:
    timed_out = False

    def _on_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        _kill_process_tree(proc)

    timer: threading.Timer | None = None
    if timeout_sec is not None:
        timer = threading.Timer(max(0.05, timeout_sec), _on_timeout)
        timer.daemon = True
        timer.start()

    try:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(json.dumps(payload) + "\n")
        proc.stdin.flush()
        res_line = proc.stdout.readline()
        if not res_line or timed_out:
            return None, timed_out
        parsed = json.loads(res_line)
        return (parsed if isinstance(parsed, dict) else None), False
    except (OSError, ValueError):
        return None, timed_out
    finally:
        if timer is not None:
            timer.cancel()
        if proc.poll() is None:
            _kill_process_tree(proc)
        try:
            proc.wait(timeout=2)
        except (OSError, subprocess.SubprocessError):
            pass


def run_disposable_worker_once(
    target_python: str,
    payload: dict[str, Any],
    timeout_sec: float | None,
) -> tuple[dict[str, Any] | None, bool]:
    """Run one task in a fresh disposable worker process without pooling."""
    proc = _spawn_blank_worker(target_python)
    if not _wait_ready(proc):
        _kill_process_tree(proc)
        return None, False
    return _communicate_one_shot(proc, payload, timeout_sec)


@dataclass
class _WarmSlot:
    target_python: str
    proc: subprocess.Popen[str]
    ready: threading.Event
    is_ready: bool = False


class WarmWorkerPool:
    """Maintains at most 1 pre-warmed blank disposable pytest worker process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._slot: _WarmSlot | None = None
        self._closed = False
        ref = weakref.ref(self)

        def _cleanup() -> None:
            pool = ref()
            if pool is not None:
                pool.close()

        atexit.register(_cleanup)

    def _start_slot(self, target_python: str) -> None:
        if self._closed or warm_worker_disabled():
            return
        try:
            proc = _spawn_blank_worker(target_python)
        except OSError:
            return
        slot = _WarmSlot(target_python=target_python, proc=proc, ready=threading.Event())
        with self._lock:
            if self._closed or self._slot is not None:
                _kill_process_tree(proc)
                return
            self._slot = slot

        def _await_ready() -> None:
            ok = _wait_ready(proc)
            slot.is_ready = ok
            slot.ready.set()
            if not ok or self._closed:
                with self._lock:
                    if self._slot is slot:
                        self._slot = None
                _kill_process_tree(proc)

        threading.Thread(target=_await_ready, daemon=True, name="dg-warm-worker").start()

    def prewarm(self, target_python: str) -> None:
        """Asynchronously ensure 1 blank warm worker is ready (no-op if disabled)."""
        if warm_worker_disabled():
            return
        with self._lock:
            if self._closed:
                return
            if self._slot is not None:
                if self._slot.target_python == target_python and self._slot.proc.poll() is None:
                    return
                stale = self._slot
                self._slot = None
                _kill_process_tree(stale.proc)
        self._start_slot(target_python)

    def _pop_worker(self, target_python: str) -> subprocess.Popen[str] | None:
        with self._lock:
            slot = self._slot
            if slot is None:
                return None
            self._slot = None
        if slot.target_python != target_python or slot.proc.poll() is not None:
            _kill_process_tree(slot.proc)
            return None
        if not slot.ready.wait(timeout=0.05) or not slot.is_ready or slot.proc.poll() is not None:
            _kill_process_tree(slot.proc)
            return None
        return slot.proc

    async def execute_task(
        self,
        target_python: str,
        payload: dict[str, Any],
        timeout_sec: float | None,
        *,
        replenish: bool = True,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Dispatch one task to a warm (or fallback one-shot) disposable worker."""
        proc = self._pop_worker(target_python)
        if replenish and not self._closed and not warm_worker_disabled():
            self.prewarm(target_python)

        if proc is None:
            return await asyncio.to_thread(
                run_disposable_worker_once, target_python, payload, timeout_sec
            )
        try:
            return await asyncio.to_thread(_communicate_one_shot, proc, payload, timeout_sec)
        except asyncio.CancelledError:
            _kill_process_tree(proc)
            raise

    def close(self) -> None:
        """Forcefully terminate any idle or spawning warm worker process."""
        with self._lock:
            self._closed = True
            slot = self._slot
            self._slot = None
        if slot is not None:
            _kill_process_tree(slot.proc)
            try:
                slot.proc.wait(timeout=2)
            except (OSError, subprocess.SubprocessError):
                pass


_SHARED_POOL: WarmWorkerPool | None = None
_SHARED_POOL_LOCK = threading.Lock()


def get_shared_warm_pool() -> WarmWorkerPool:
    """Return the process-wide lazy `WarmWorkerPool` singleton."""
    global _SHARED_POOL
    with _SHARED_POOL_LOCK:
        if _SHARED_POOL is None:
            _SHARED_POOL = WarmWorkerPool()
        return _SHARED_POOL


def close_shared_warm_pool() -> None:
    """Close and reset the process-wide `WarmWorkerPool` singleton."""
    global _SHARED_POOL
    with _SHARED_POOL_LOCK:
        pool = _SHARED_POOL
        _SHARED_POOL = None
    if pool is not None:
        pool.close()
