"""Isolated local sandbox execution runner (`audit-ro` zero-copy + optional git worktree)."""

import asyncio
import json
import logging
import os
import queue
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from diffguard.config import DiffGuardConfig
from diffguard.models.execution import SandboxResult
from diffguard.sandbox.pytest_parser import (
    parse_junit_durations_ms,
    parse_junit_xml,
    parse_pytest_stdout_fallback,
)
from diffguard.utils import resolve_target_python

logger = logging.getLogger(__name__)

_SKIP_COPY_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        ".diffguard",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "node_modules",
    }
)


@dataclass
class SandboxExecutionOutput:
    """沙箱单次执行的完整输出（含结构化 SandboxResult、原始失败详情、审计事件与覆盖率文件路径）。"""

    result: SandboxResult
    raw_failures: list[dict[str, str]] = field(default_factory=list)
    coverage_data_path: Path | None = None
    hook_fallback_used: bool = False
    audit_violations: list[dict[str, Any]] = field(default_factory=list)
    hook_hit: bool = True
    test_durations_ms: dict[str, int] = field(default_factory=dict)


_PLUGIN_PROBE_CACHE: dict[str, dict[str, bool]] = {}
_PLUGIN_PROBE_LOCK = threading.Lock()


def probe_target_pytest_plugins(target_python: str) -> dict[str, bool]:
    """Probe `pytest_cov` and `pytest_randomly` once in `target_python` (not DiffGuard's venv)."""
    with _PLUGIN_PROBE_LOCK:
        cached = _PLUGIN_PROBE_CACHE.get(target_python)
    if cached is not None:
        return cached

    probe_code = (
        "import importlib.util, json, sys; "
        "print(json.dumps({"
        "'pytest_cov': bool(importlib.util.find_spec('pytest_cov')), "
        "'pytest_randomly': bool(importlib.util.find_spec('pytest_randomly')), "
        "'has_monitoring': hasattr(sys, 'monitoring')"
        "}))"
    )
    popen_kwargs: dict[str, Any] = {"capture_output": True, "text": True, "timeout": 10}
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    result: dict[str, bool] = {
        "pytest_cov": False,
        "pytest_randomly": False,
        "has_monitoring": False,
    }
    try:
        proc = subprocess.run([target_python, "-c", probe_code], **popen_kwargs)
        if proc.returncode == 0 and proc.stdout.strip():
            parsed = json.loads(proc.stdout.strip())
            if isinstance(parsed, dict):
                result = {
                    "pytest_cov": bool(parsed.get("pytest_cov", False)),
                    "pytest_randomly": bool(parsed.get("pytest_randomly", False)),
                    "has_monitoring": bool(parsed.get("has_monitoring", False)),
                }
    except (OSError, subprocess.SubprocessError, ValueError):
        pass

    with _PLUGIN_PROBE_LOCK:
        _PLUGIN_PROBE_CACHE[target_python] = result
    return result


class BaseSandboxRunner(ABC):
    """安全沙箱执行器抽象基类。"""

    def __enter__(self) -> "BaseSandboxRunner":
        self.start()
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.stop()

    @abstractmethod
    def start(self) -> None:
        """Warm up sandbox resources (e.g. reusable Docker container)."""

    @abstractmethod
    def stop(self) -> None:
        """Tear down sandbox resources."""

    @abstractmethod
    def run_pytest(
        self,
        tests: list[str] | None = None,
        extra_files: dict[str, str] | None = None,
        file_overrides: dict[str, str] | None = None,
        collect_coverage: bool = False,
        cov_target: str = "src",
        cov_context: bool = True,
        fail_fast: bool = False,
        extra_pytest_args: list[str] | None = None,
        timeout_sec: float | None = None,
    ) -> SandboxExecutionOutput:
        """Run pytest inside an isolated environment without mutating the host repository."""

    async def run_pytest_async(
        self,
        tests: list[str] | None = None,
        extra_files: dict[str, str] | None = None,
        file_overrides: dict[str, str] | None = None,
        collect_coverage: bool = False,
        cov_target: str = "src",
        cov_context: bool = True,
        fail_fast: bool = False,
        extra_pytest_args: list[str] | None = None,
        timeout_sec: float | None = None,
    ) -> SandboxExecutionOutput:
        """Async wrapper defaulting to `asyncio.to_thread(self.run_pytest, ...)`."""
        return await asyncio.to_thread(
            self.run_pytest,
            tests=tests,
            extra_files=extra_files,
            file_overrides=file_overrides,
            collect_coverage=collect_coverage,
            cov_target=cov_target,
            cov_context=cov_context,
            fail_fast=fail_fast,
            extra_pytest_args=extra_pytest_args,
            timeout_sec=timeout_sec,
        )


def _copy_repo_tree(src_root: Path, dst_root: Path) -> None:
    def _ignore(directory: str, entries: list[str]) -> set[str]:
        return {name for name in entries if name in _SKIP_COPY_DIRS}

    shutil.copytree(src_root, dst_root, ignore=_ignore, dirs_exist_ok=True)


@dataclass
class _OverlayUndoLog:
    original_bytes: dict[Path, bytes] = field(default_factory=dict)
    created_files: list[Path] = field(default_factory=list)
    created_dirs: list[Path] = field(default_factory=list)


class _WorkspacePool:
    """Thread-safe pool of pre-copied workspaces supporting single-file CoW/restore."""

    def __init__(self, src_root: Path, pool_root: Path, max_slots: int) -> None:
        self._src_root = src_root.resolve()
        self._pool_root = pool_root
        self._pool_root.mkdir(parents=True, exist_ok=True)
        self._max_slots = max(1, max_slots)
        self._lock = threading.Lock()
        self._available: queue.Queue[Path] = queue.Queue()
        self._created_slots = 0

    def acquire(self) -> Path:
        try:
            return self._available.get_nowait()
        except queue.Empty:
            pass

        new_ws: Path | None = None
        with self._lock:
            try:
                return self._available.get_nowait()
            except queue.Empty:
                if self._created_slots < self._max_slots:
                    slot_id = self._created_slots
                    self._created_slots += 1
                    new_ws = self._pool_root / f"worker_{slot_id}" / "repo"

        if new_ws is not None:
            new_ws.mkdir(parents=True, exist_ok=True)
            _copy_repo_tree(self._src_root, new_ws)
            return new_ws

        return self._available.get()

    def apply_and_track_overlays(
        self,
        workspace: Path,
        extra_files: dict[str, str] | None,
        file_overrides: dict[str, str] | None,
    ) -> _OverlayUndoLog:
        undo = _OverlayUndoLog()
        ws_resolved = workspace.resolve()
        created_set: set[Path] = set()
        seen_dirs: set[Path] = set()

        for rel_map in (file_overrides or {}, extra_files or {}):
            for rel_path, content in rel_map.items():
                target = (ws_resolved / rel_path).resolve()
                if not target.is_relative_to(ws_resolved):
                    raise ValueError(f"Sandbox overlay escapes workspace root: {rel_path}")

                # Track missing parent directories before creating them
                missing_parents: list[Path] = []
                cur = target.parent
                while cur != ws_resolved and not cur.exists():
                    if cur not in seen_dirs:
                        missing_parents.append(cur)
                        seen_dirs.add(cur)
                    cur = cur.parent
                for d in reversed(missing_parents):
                    undo.created_dirs.append(d)

                target.parent.mkdir(parents=True, exist_ok=True)
                if target.is_file():
                    if target not in undo.original_bytes and target not in created_set:
                        undo.original_bytes[target] = target.read_bytes()
                    pycache = target.parent / "__pycache__"
                    if pycache.is_dir():
                        for pyc in pycache.glob(f"{target.stem}.*.pyc"):
                            pyc.unlink(missing_ok=True)
                elif target not in created_set and target not in undo.original_bytes:
                    undo.created_files.append(target)
                    created_set.add(target)

                target.write_text(content, encoding="utf-8")

        return undo

    def restore_workspace(
        self,
        workspace: Path,
        undo: _OverlayUndoLog,
        poisoned: bool = False,
    ) -> None:
        if poisoned:
            shutil.rmtree(workspace, ignore_errors=True)
            workspace.mkdir(parents=True, exist_ok=True)
            _copy_repo_tree(self._src_root, workspace)
            return

        for path, original in undo.original_bytes.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(original)
            pycache = path.parent / "__pycache__"
            if pycache.is_dir():
                for pyc in pycache.glob(f"{path.stem}.*.pyc"):
                    pyc.unlink(missing_ok=True)

        for path in reversed(undo.created_files):
            path.unlink(missing_ok=True)

        for d in reversed(undo.created_dirs):
            try:
                d.rmdir()
            except OSError:
                pass

    def restore_and_release(
        self,
        workspace: Path,
        undo: _OverlayUndoLog,
        poisoned: bool = False,
    ) -> None:
        try:
            self.restore_workspace(workspace, undo, poisoned=poisoned)
        finally:
            self._available.put(workspace)


def prepare_isolated_coveragerc(workspace: Path, run_dir: Path) -> Path:
    """Write an isolated `.coveragerc` aligning `branch=True` and `parallel=True`.

    Prevents `coverage.exceptions.DataError: Can't combine branch coverage data with statement
    data` when a target repository configures `parallel = true` without `branch = true` and
    tests spawn child `coverage run` subprocesses inheriting `COVERAGE_FILE`.
    """
    import configparser

    from coverage.config import read_coverage_config

    existing = None
    for name in (".coveragerc", "setup.cfg", "tox.ini", "pyproject.toml"):
        cand = workspace / name
        if cand.is_file():
            try:
                existing = read_coverage_config(config_file=str(cand), warn=lambda *a, **k: None)
            except Exception:
                existing = None
            break

    parser = configparser.ConfigParser(interpolation=None)
    run_cfg: dict[str, str] = {"branch": "True", "parallel": "True"}
    if existing is not None and existing.config_files_read:
        if existing.run_omit:
            run_cfg["omit"] = "\n" + "\n".join(existing.run_omit)
        if existing.run_include:
            run_cfg["include"] = "\n" + "\n".join(existing.run_include)
        if existing.source:
            run_cfg["source"] = "\n" + "\n".join(existing.source)
        if existing.relative_files:
            run_cfg["relative_files"] = "True"
        if existing.plugins:
            run_cfg["plugins"] = "\n" + "\n".join(existing.plugins)
        if existing.concurrency:
            run_cfg["concurrency"] = "\n" + "\n".join(existing.concurrency)
    parser["run"] = run_cfg

    if existing is not None and existing.config_files_read:
        report_cfg: dict[str, str] = {}
        if existing.report_omit:
            report_cfg["omit"] = "\n" + "\n".join(existing.report_omit)
        if existing.exclude_list:
            report_cfg["exclude_lines"] = "\n" + "\n".join(existing.exclude_list)
        if report_cfg:
            parser["report"] = report_cfg

    run_dir.mkdir(parents=True, exist_ok=True)
    cov_rc = run_dir / ".coveragerc"
    with cov_rc.open("w", encoding="utf-8") as fh:
        parser.write(fh)
    return cov_rc


def _build_pytest_args(
    workspace: Path,
    junit_path: str,
    tests: list[str] | None,
    collect_coverage: bool,
    cov_target: str,
    fail_fast: bool,
    extra_pytest_args: list[str] | None,
    targets_file: Path | None = None,
    cache_dir_arg: str | None = None,
    basetemp_arg: str | None = None,
    probed_plugins: dict[str, bool] | None = None,
    cov_context: bool = True,
    cov_config_arg: str | None = None,
) -> tuple[list[str], bool]:
    args: list[str] = [
        f"--junitxml={junit_path}",
        "-W",
        "ignore::pytest.PytestDeprecationWarning",
        "-q",
    ]
    if cache_dir_arg is not None:
        args.extend(["-o", f"cache_dir={cache_dir_arg}"])
    if basetemp_arg is not None:
        args.append(f"--basetemp={basetemp_arg}")
    extra_args_list = list(extra_pytest_args or [])
    plugins = probed_plugins or {}
    # Never pass `-p no:randomly`, `-p no:cov`, or `-p no:cacheprovider` (breaks repos with
    # addopts `--cov` / `--randomly-*` or tests using pytest's built-in `cache` fixture).
    if plugins.get("pytest_randomly") and not any("randomly" in a for a in extra_args_list):
        args.append("--randomly-dont-reorganize")
    if not collect_coverage and plugins.get("pytest_cov") and "--no-cov" not in extra_args_list:
        args.append("--no-cov")
    if fail_fast:
        args.append("-x")
        if not any(a == "--tb" or a.startswith("--tb=") for a in extra_args_list):
            args.append("--tb=no")
    if collect_coverage:
        target = cov_target if (workspace / cov_target).exists() else "."
        args.extend([f"--cov={target}", "--cov-branch"])
        if cov_config_arg is not None:
            args.append(f"--cov-config={cov_config_arg}")
        if cov_context:
            args.append("--cov-context=test")
        if not any(
            a == "--cov-fail-under" or a.startswith("--cov-fail-under=") for a in extra_args_list
        ):
            args.append("--cov-fail-under=0")
        args.extend(["-W", "ignore::coverage.exceptions.CoverageWarning"])
    if extra_args_list:
        args.extend(extra_args_list)
    used_targets_file = False
    if tests:
        if targets_file is not None and len(tests) > 200:
            targets_file.write_text("\n".join(tests) + "\n", encoding="utf-8")
            used_targets_file = True
        else:
            args.extend(tests)
    return args, used_targets_file


def _build_pytest_cmd(
    python_exe: str | None,
    pytest_args: list[str],
    targets_file_arg: str | None = None,
) -> list[str]:
    if targets_file_arg is not None:
        exe = python_exe or "python"
        runner_code = (
            "import pathlib, pytest, sys; "
            "p = pathlib.Path(sys.argv[1]); "
            "targets = [ln for ln in p.read_text(encoding='utf-8').splitlines() if ln]; "
            "sys.exit(int(pytest.main([*sys.argv[2:], *targets])))"
        )
        return [exe, "-c", runner_code, targets_file_arg, *pytest_args]
    if python_exe is not None:
        return [python_exe, "-m", "pytest", *pytest_args]
    return ["pytest", *pytest_args]


_SITECUSTOMIZE_HOOK_CODE = """\
import importlib.machinery
import importlib.util
import json
import os
import shlex
import shutil
import sys
import threading

_hook_dir = os.path.normcase(os.path.realpath(os.path.dirname(__file__)))
_cfg_path = os.environ.get("DIFFGUARD_OVERRIDES_JSON", "")
_sentinel_path = os.environ.get("DIFFGUARD_HIT_SENTINEL", "")
_audit_repo = os.environ.get("DIFFGUARD_AUDIT_REPO_ROOT", "")
_audit_tmp = os.environ.get("DIFFGUARD_AUDIT_TMP_ROOT", "")
_audit_log = os.environ.get("DIFFGUARD_AUDIT_LOG", "")


def _dg_mark_hit():
    if not _sentinel_path:
        return
    try:
        with open(_sentinel_path, "a", encoding="utf-8"):
            pass
    except OSError:
        pass


if _cfg_path and os.path.isfile(_cfg_path):
    with open(_cfg_path, encoding="utf-8") as _f:
        _raw_map = json.load(_f)
    _OVERRIDES = {
        os.path.normcase(os.path.realpath(k)): v for k, v in _raw_map.items()
    }
    _orig_get_code = importlib.machinery.SourceFileLoader.get_code
    _orig_get_source = importlib.machinery.SourceFileLoader.get_source

    def _dg_get_code(self, fullname):
        alt = _OVERRIDES.get(os.path.normcase(os.path.realpath(self.path)))
        if alt is not None:
            _dg_mark_hit()
            with open(alt, "rb") as src_f:
                data = src_f.read()
            return compile(data, self.path, "exec", dont_inherit=True)
        return _orig_get_code(self, fullname)

    def _dg_get_source(self, fullname):
        alt = _OVERRIDES.get(os.path.normcase(os.path.realpath(self.path)))
        if alt is not None:
            _dg_mark_hit()
            with open(alt, encoding="utf-8", errors="replace") as src_f:
                return src_f.read()
        return _orig_get_source(self, fullname)

    importlib.machinery.SourceFileLoader.get_code = _dg_get_code
    importlib.machinery.SourceFileLoader.get_source = _dg_get_source


def _dg_install_audit_guard(repo_root, worker_tmp, audit_log_path):
    _tls = threading.local()
    _write_flags = (
        getattr(os, "O_WRONLY", 1)
        | getattr(os, "O_RDWR", 2)
        | getattr(os, "O_CREAT", 0)
        | getattr(os, "O_TRUNC", 0)
        | getattr(os, "O_APPEND", 0)
    )
    _ro_git_subcmds = frozenset({
        "status", "diff", "rev-parse", "ls-files", "show", "log",
        "cat-file", "describe", "symbolic-ref",
    })
    repo_real = os.path.normcase(os.path.realpath(repo_root))
    tmp_real = os.path.normcase(os.path.realpath(worker_tmp))
    py_exe = os.path.normcase(os.path.realpath(sys.executable))

    def _is_protected(path_obj):
        if not isinstance(path_obj, (str, bytes, os.PathLike)):
            return False
        raw = os.fsdecode(path_obj)
        if not raw or raw == ":memory:":
            return False
        full = os.path.normcase(os.path.realpath(os.path.abspath(raw)))
        in_repo = full == repo_real or full.startswith(repo_real + os.sep)
        in_tmp = full == tmp_real or full.startswith(tmp_real + os.sep)
        return in_repo and not in_tmp

    def _record_and_block(event, detail):
        with open(audit_log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"event": event, "detail": detail, "pid": os.getpid()}) + "\\n")
            fh.flush()
        raise PermissionError(f"[DiffGuard audit-ro] blocked {event}: {detail}")

    def _parse_argv(argv):
        if isinstance(argv, str):
            tokens = shlex.split(argv, posix=(os.name != "nt"))
            return [t.strip('"').strip("'") for t in tokens if t]
        if isinstance(argv, (list, tuple)):
            return [os.fsdecode(a) for a in argv]
        return []

    def _resolve_exe(exe_arg, argv_list):
        raw_exe = os.fsdecode(exe_arg) if exe_arg else (argv_list[0] if argv_list else "")
        if not raw_exe:
            return ""
        cand = raw_exe
        if not os.path.isabs(cand):
            found = shutil.which(cand)
            if found:
                cand = found
        return os.path.normcase(os.path.realpath(cand))

    def _hook(event, args):
        if getattr(_tls, "in_guard", False):
            return
        _tls.in_guard = True
        try:
            if event == "open":
                path_arg = args[0]
                mode = args[1] if len(args) > 1 else None
                flags = args[2] if len(args) > 2 else None
                is_write = (
                    (isinstance(mode, str) and any(c in mode for c in "wax+"))
                    or (isinstance(flags, int) and bool(flags & _write_flags))
                )
                if is_write and _is_protected(path_arg):
                    _record_and_block(event, os.fsdecode(path_arg))
            elif event in (
                "os.remove",
                "os.unlink",
                "os.rmdir",
                "os.mkdir",
                "os.truncate",
                "os.chmod",
                "shutil.rmtree",
            ):
                if args and _is_protected(args[0]):
                    _record_and_block(event, os.fsdecode(args[0]))
            elif event in (
                "os.rename",
                "os.replace",
                "os.link",
                "os.symlink",
                "shutil.copyfile",
                "shutil.move",
            ):
                for p in args[:2]:
                    if _is_protected(p):
                        _record_and_block(event, os.fsdecode(p))
            elif event == "sqlite3.connect":
                db = args[0] if args else ""
                if not (isinstance(db, str) and "mode=ro" in db) and _is_protected(db):
                    _record_and_block(event, str(db))
            elif event == "subprocess.Popen":
                exe_arg = args[0] if len(args) > 0 else None
                argv_raw = args[1] if len(args) > 1 else []
                argv_list = _parse_argv(argv_raw)
                exe_real = _resolve_exe(exe_arg, argv_list)
                if exe_real and exe_real == py_exe:
                    return
                base = os.path.basename(exe_real).lower() if exe_real else ""
                if base in ("git", "git.exe") and len(argv_list) >= 2:
                    sub = next((a for a in argv_list[1:] if not a.startswith("-")), "")
                    if sub in _ro_git_subcmds and not any(
                        a.startswith(("--output", "-o")) for a in argv_list[1:]
                    ):
                        return
                _record_and_block(event, f"{exe_real or exe_arg} {argv_list[:3]}")
        finally:
            _tls.in_guard = False

    sys.addaudithook(_hook)


# Chain-load any downstream environment sitecustomize.py BEFORE installing audit-ro so
# legitimate environment bootstrap runs first, then lock down the sandbox.
for _p in list(sys.path):
    if _p and os.path.normcase(os.path.realpath(_p)) == _hook_dir:
        try:
            sys.path.remove(_p)
        except ValueError:
            pass

for _entry in list(sys.path):
    if not _entry:
        continue
    if os.path.normcase(os.path.realpath(_entry)) == _hook_dir:
        continue
    _cand = os.path.join(_entry, "sitecustomize.py")
    if os.path.isfile(_cand):
        _spec = importlib.util.spec_from_file_location("_downstream_sitecustomize", _cand)
        if _spec and _spec.loader:
            _mod = importlib.util.module_from_spec(_spec)
            _spec.loader.exec_module(_mod)
        break

if _audit_repo and _audit_tmp and _audit_log:
    _dg_install_audit_guard(_audit_repo, _audit_tmp, _audit_log)
"""


def _read_audit_violations(audit_log_path: Path) -> list[dict[str, Any]]:
    if not audit_log_path.is_file():
        return []
    violations: list[dict[str, Any]] = []
    for raw_line in audit_log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
            if isinstance(parsed, dict):
                violations.append(parsed)
        except ValueError:
            violations.append({"event": "raw", "detail": line})
    return violations


def _prepare_zero_copy_hook(
    repo_root: Path,
    run_dir: Path,
    file_overrides: dict[str, str],
) -> tuple[Path, Path, Path]:
    """Create a `sitecustomize.py` hook overriding Python sources in-memory + hit sentinel."""
    resolved_root = Path(os.path.realpath(repo_root))
    hook_dir = run_dir / "dg_hook"
    hook_dir.mkdir(parents=True, exist_ok=True)
    sentinel_path = run_dir / "hook_hit.flag"

    mapping: dict[str, str] = {}
    for idx, (rel_path, content) in enumerate(sorted(file_overrides.items())):
        target = Path(os.path.realpath(resolved_root / rel_path))
        if not target.is_relative_to(resolved_root):
            raise ValueError(f"Sandbox overlay escapes workspace root: {rel_path}")
        alt_file = hook_dir / f"override_{idx}.py"
        alt_file.write_text(content, encoding="utf-8")
        mapping[str(target)] = str(alt_file)

    overrides_json = hook_dir / "overrides.json"
    overrides_json.write_text(json.dumps(mapping), encoding="utf-8")
    (hook_dir / "sitecustomize.py").write_text(_SITECUSTOMIZE_HOOK_CODE, encoding="utf-8")
    return hook_dir, overrides_json, sentinel_path


def _decode_pipe_text(data: str | bytes | None) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    """Terminate `proc` and any descendant child processes cleanly across Windows & POSIX."""
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        killpg_fn = getattr(os, "killpg", None)
        sigterm = getattr(signal, "SIGTERM", 15)
        sigkill = getattr(signal, "SIGKILL", sigterm)
        if killpg_fn is not None:
            try:
                killpg_fn(proc.pid, sigterm)
                proc.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    killpg_fn(proc.pid, sigkill)
                except OSError:
                    pass

    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass


async def terminate_process_tree(proc: asyncio.subprocess.Process) -> None:
    """Terminate an async subprocess and all descendants cleanly across Windows & POSIX."""
    if proc.returncode is not None:
        return
    if os.name == "nt":
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/F",
                "/T",
                "/PID",
                str(proc.pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            await asyncio.wait_for(killer.wait(), timeout=5.0)
        except (OSError, TimeoutError):
            pass
    else:
        killpg_fn = getattr(os, "killpg", None)
        sigterm = getattr(signal, "SIGTERM", 15)
        sigkill = getattr(signal, "SIGKILL", sigterm)
        if killpg_fn is not None:
            try:
                killpg_fn(proc.pid, sigterm)
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            except (OSError, TimeoutError):
                try:
                    killpg_fn(proc.pid, sigkill)
                except OSError:
                    pass

    if proc.returncode is None:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=5.0)
    except (OSError, TimeoutError):
        pass


async def _run_subprocess_with_tree_kill_async(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    timeout_sec: float,
) -> tuple[int, str, str, bool]:
    """Run an async subprocess in its own group/session; kill the whole tree on timeout/cancel."""
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "env": env,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True

    proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)
    try:
        raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        rc = int(proc.returncode or 0)
        return rc, _decode_pipe_text(raw_out), _decode_pipe_text(raw_err), False
    except TimeoutError:
        await terminate_process_tree(proc)
        return 124, "", "", True
    except asyncio.CancelledError:
        await terminate_process_tree(proc)
        raise


def _run_subprocess_with_tree_kill(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    timeout_sec: float,
) -> tuple[int, str, str, bool]:
    """Run subprocess in an isolated process group/session and kill the whole tree on timeout."""
    popen_kwargs: dict[str, Any] = {
        "cwd": cwd,
        "env": env,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)
    try:
        stdout, stderr = proc.communicate(timeout=timeout_sec)
        return proc.returncode, stdout or "", stderr or "", False
    except subprocess.TimeoutExpired as exc:
        _kill_process_tree(proc)
        partial_out = _decode_pipe_text(exc.stdout)
        partial_err = _decode_pipe_text(exc.stderr)
        try:
            rem_out, rem_err = proc.communicate(timeout=5)
            stdout = partial_out + (rem_out or "")
            stderr = partial_err + (rem_err or "")
        except (subprocess.TimeoutExpired, OSError):
            stdout = partial_out
            stderr = partial_err
        return 124, stdout, stderr, True


class LocalSandboxRunner(BaseSandboxRunner):
    """Isolated local sandbox (zero-copy import hook by default, pooled workspace for new files)."""

    is_local: bool = True

    def __init__(self, repo_path: Path, config: DiffGuardConfig | None = None) -> None:
        self.repo_path = repo_path.resolve()
        self.config = config or DiffGuardConfig()
        self._artifact_dir: Path | None = None
        self._pool_lock = threading.Lock()
        self._workspace_pool: _WorkspacePool | None = None
        self.hook_fallback_count: int = 0

    def _create_fallback_artifact_dir(self, reason: str) -> Path:
        fallback_root = self.repo_path / ".diffguard" / "tmp"
        fallback_root.mkdir(parents=True, exist_ok=True)
        fallback_dir = fallback_root / f"diffguard_local_artifacts_{uuid.uuid4().hex[:12]}"
        fallback_dir.mkdir(parents=True, exist_ok=False)
        logger.debug("System temp dir unavailable (%s); falling back to %s", reason, fallback_dir)
        return fallback_dir

    def _create_artifact_dir(self) -> Path:
        try:
            sys_tmp = Path(tempfile.gettempdir()).resolve()
        except (PermissionError, OSError) as exc:
            return self._create_fallback_artifact_dir(str(exc))
        if sys_tmp.is_relative_to(self.repo_path):
            # System %TEMP% silently fell back to repo cwd; use .diffguard/tmp instead.
            return self._create_fallback_artifact_dir(f"gettempdir resolved inside repo: {sys_tmp}")
        try:
            return Path(tempfile.mkdtemp(prefix="diffguard_local_artifacts_"))
        except (PermissionError, OSError) as exc:
            return self._create_fallback_artifact_dir(str(exc))

    def start(self) -> None:
        with self._pool_lock:
            self.hook_fallback_count = 0
            if self._artifact_dir is None:
                self._artifact_dir = self._create_artifact_dir()
            if self._workspace_pool is None:
                self._workspace_pool = _WorkspacePool(
                    src_root=self.repo_path,
                    pool_root=self._artifact_dir / "pool",
                    max_slots=self.config.mutation_workers,
                )

    def stop(self) -> None:
        with self._pool_lock:
            self._workspace_pool = None
            if self._artifact_dir is not None and self._artifact_dir.exists():
                shutil.rmtree(self._artifact_dir, ignore_errors=True)
                self._artifact_dir = None

    def _is_git_repo_with_head(self) -> bool:
        if not (self.repo_path / ".git").exists():
            return False
        proc = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
            cwd=self.repo_path,
            capture_output=True,
        )
        return proc.returncode == 0

    def _run_in_worktree(
        self,
        *,
        tests: list[str] | None,
        extra_files: dict[str, str] | None,
        file_overrides: dict[str, str] | None,
        collect_coverage: bool,
        cov_target: str,
        cov_context: bool,
        fail_fast: bool,
        extra_pytest_args: list[str] | None,
        timeout_sec: float | None,
    ) -> SandboxExecutionOutput:
        assert self._artifact_dir is not None
        if not self._is_git_repo_with_head():
            return self.run_pytest(
                tests=tests,
                extra_files=extra_files,
                file_overrides=file_overrides,
                collect_coverage=collect_coverage,
                cov_target=cov_target,
                cov_context=cov_context,
                fail_fast=fail_fast,
                extra_pytest_args=extra_pytest_args,
                timeout_sec=timeout_sec,
                force_copy=True,
            )

        effective_timeout = (
            float(timeout_sec)
            if timeout_sec is not None
            else float(self.config.sandbox_timeout_sec)
        )
        t0 = time.perf_counter()
        run_dir = self._artifact_dir / f"wt_{uuid.uuid4().hex}"
        wt_dir = run_dir / "repo"
        run_tmp = run_dir / "tmp"
        run_cache = run_dir / "pytest_cache"
        run_basetemp = run_dir / "basetemp"
        run_tmp.mkdir(parents=True, exist_ok=True)
        run_cache.mkdir(parents=True, exist_ok=True)
        wt_created = False

        try:
            add_proc = subprocess.run(
                ["git", "worktree", "add", "--detach", str(wt_dir), "HEAD"],
                cwd=self.repo_path,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if add_proc.returncode != 0:
                return self.run_pytest(
                    tests=tests,
                    extra_files=extra_files,
                    file_overrides=file_overrides,
                    collect_coverage=collect_coverage,
                    cov_target=cov_target,
                    cov_context=cov_context,
                    fail_fast=fail_fast,
                    extra_pytest_args=extra_pytest_args,
                    timeout_sec=timeout_sec,
                    force_copy=True,
                )
            wt_created = True
            # Sync current working-tree edits into detached worktree (excluding VCS/venvs)
            _copy_repo_tree(self.repo_path, wt_dir)
            for rel_map in (file_overrides or {}, extra_files or {}):
                for rel_path, content in rel_map.items():
                    target = (wt_dir / rel_path).resolve()
                    if not target.is_relative_to(wt_dir.resolve()):
                        raise ValueError(f"Sandbox overlay escapes worktree root: {rel_path}")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(content, encoding="utf-8")

            junit_path = run_dir / "junit.xml"
            cov_file = run_dir / ".coverage"
            targets_file = run_dir / "targets.txt"
            target_py = resolve_target_python(
                self.repo_path,
                configured_python=self.config.target_python,
                require_coverage=collect_coverage,
            )
            cov_rc = prepare_isolated_coveragerc(wt_dir, run_dir) if collect_coverage else None
            probed = probe_target_pytest_plugins(target_py)
            combined_extra = [*self.config.sandbox_pytest_args, *(extra_pytest_args or [])]
            pytest_args, used_targets_file = _build_pytest_args(
                workspace=wt_dir,
                junit_path=str(junit_path),
                tests=tests,
                collect_coverage=collect_coverage,
                cov_target=cov_target,
                cov_context=cov_context,
                fail_fast=fail_fast,
                extra_pytest_args=combined_extra or None,
                targets_file=targets_file,
                cache_dir_arg=str(run_cache),
                basetemp_arg=str(run_basetemp),
                probed_plugins=probed,
                cov_config_arg=str(cov_rc) if cov_rc is not None else None,
            )
            pytest_cmd = _build_pytest_cmd(
                target_py,
                pytest_args,
                targets_file_arg=str(targets_file) if used_targets_file else None,
            )
            env = dict(os.environ)
            env["COVERAGE_FILE"] = str(cov_file)
            if cov_rc is not None:
                env["COVERAGE_RCFILE"] = str(cov_rc)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["TMP"] = str(run_tmp)
            env["TEMP"] = str(run_tmp)
            env["TMPDIR"] = str(run_tmp)
            pp_parts = [str(wt_dir)]
            if (wt_dir / "src").is_dir():
                pp_parts.insert(0, str(wt_dir / "src"))
            if env.get("PYTHONPATH"):
                pp_parts.append(env["PYTHONPATH"])
            env["PYTHONPATH"] = os.pathsep.join(pp_parts)

            exit_code, stdout, stderr, timed_out = _run_subprocess_with_tree_kill(
                pytest_cmd,
                cwd=wt_dir,
                env=env,
                timeout_sec=effective_timeout,
            )
            duration_ms = int((time.perf_counter() - t0) * 1000)
            passed, failed, failures = parse_junit_xml(junit_path)
            durations_ms = parse_junit_durations_ms(junit_path)
            if exit_code != 0 and not timed_out and not failures and (passed + failed == 0):
                passed, failed, failures = parse_pytest_stdout_fallback(stdout, stderr)

            persisted_cov: Path | None = None
            if collect_coverage and cov_file.is_file():
                persisted_cov = self._artifact_dir / f"cov_{uuid.uuid4().hex}.sqlite"
                shutil.copy2(cov_file, persisted_cov)

            return SandboxExecutionOutput(
                result=SandboxResult(
                    exit_code=exit_code,
                    passed_count=passed,
                    failed_count=failed,
                    duration_ms=duration_ms,
                    stdout_tail="\n".join(stdout.splitlines()[-40:]),
                    stderr_tail="\n".join(stderr.splitlines()[-30:]),
                    timed_out=timed_out,
                ),
                raw_failures=failures,
                coverage_data_path=persisted_cov,
                hook_fallback_used=True,
                hook_hit=True,
                test_durations_ms=durations_ms,
            )
        finally:
            if wt_created:
                subprocess.run(
                    ["git", "worktree", "remove", "--force", str(wt_dir)],
                    cwd=self.repo_path,
                    capture_output=True,
                )
            shutil.rmtree(run_dir, ignore_errors=True)

    def run_pytest(
        self,
        tests: list[str] | None = None,
        extra_files: dict[str, str] | None = None,
        file_overrides: dict[str, str] | None = None,
        collect_coverage: bool = False,
        cov_target: str = "src",
        cov_context: bool = True,
        fail_fast: bool = False,
        extra_pytest_args: list[str] | None = None,
        timeout_sec: float | None = None,
        force_copy: bool = False,
    ) -> SandboxExecutionOutput:
        if self._artifact_dir is None or self._workspace_pool is None:
            self.start()
        assert self._artifact_dir is not None
        assert self._workspace_pool is not None

        if not force_copy and self.config.sandbox_policy == "worktree" and file_overrides:
            return self._run_in_worktree(
                tests=tests,
                extra_files=extra_files,
                file_overrides=file_overrides,
                collect_coverage=collect_coverage,
                cov_target=cov_target,
                cov_context=cov_context,
                fail_fast=fail_fast,
                extra_pytest_args=extra_pytest_args,
                timeout_sec=timeout_sec,
            )

        effective_timeout = (
            float(timeout_sec)
            if timeout_sec is not None
            else float(self.config.sandbox_timeout_sec)
        )
        t0 = time.perf_counter()

        run_dir = self._artifact_dir / f"run_{uuid.uuid4().hex}"
        run_tmp = run_dir / "tmp"
        run_cache = run_dir / "pytest_cache"
        run_basetemp = run_dir / "basetemp"
        audit_log_path = run_dir / "audit_violation.jsonl"
        run_tmp.mkdir(parents=True, exist_ok=True)
        run_cache.mkdir(parents=True, exist_ok=True)

        use_zero_copy = (not extra_files) and (not force_copy)
        pooled_workspace: Path | None = None
        workspace = self.repo_path
        undo_log = _OverlayUndoLog()
        timed_out = False
        hook_dir: Path | None = None
        overrides_json: Path | None = None
        sentinel_path: Path | None = None
        needs_worktree_fallback = False

        try:
            if use_zero_copy:
                if file_overrides:
                    hook_dir, overrides_json, sentinel_path = _prepare_zero_copy_hook(
                        self.repo_path,
                        run_dir,
                        file_overrides,
                    )
            else:
                pooled_workspace = self._workspace_pool.acquire()
                workspace = pooled_workspace
                undo_log = self._workspace_pool.apply_and_track_overlays(
                    pooled_workspace,
                    extra_files,
                    file_overrides,
                )

            junit_path = run_dir / "junit.xml"
            cov_file = run_dir / ".coverage"
            targets_file = run_dir / "targets.txt"
            target_py = resolve_target_python(
                self.repo_path,
                configured_python=self.config.target_python,
                require_coverage=collect_coverage,
            )
            cov_rc = prepare_isolated_coveragerc(workspace, run_dir) if collect_coverage else None
            probed_plugins = probe_target_pytest_plugins(target_py)
            combined_extra = [*self.config.sandbox_pytest_args, *(extra_pytest_args or [])]
            pytest_args, used_targets_file = _build_pytest_args(
                workspace=workspace,
                junit_path=str(junit_path),
                tests=tests,
                collect_coverage=collect_coverage,
                cov_target=cov_target,
                cov_context=cov_context,
                fail_fast=fail_fast,
                extra_pytest_args=combined_extra or None,
                targets_file=targets_file,
                cache_dir_arg=str(run_cache),
                basetemp_arg=str(run_basetemp),
                probed_plugins=probed_plugins,
                cov_config_arg=str(cov_rc) if cov_rc is not None else None,
            )
            pytest_cmd = _build_pytest_cmd(
                target_py,
                pytest_args,
                targets_file_arg=str(targets_file) if used_targets_file else None,
            )

            env = dict(os.environ)
            env["COVERAGE_FILE"] = str(cov_file)
            if cov_rc is not None:
                env["COVERAGE_RCFILE"] = str(cov_rc)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["TMP"] = str(run_tmp)
            env["TEMP"] = str(run_tmp)
            env["TMPDIR"] = str(run_tmp)
            # CRITICAL: prepend isolated workspace paths so editable-installed original code
            # does not shadow mutated files in `workspace`.
            pp_parts = [str(workspace)]
            top_src = workspace / "src"
            if top_src.is_dir():
                pp_parts.insert(0, str(top_src))
            elif (
                "/" not in self.config.src_dir
                and "\\" not in self.config.src_dir
                and self.config.src_dir not in (".", "")
                and not (workspace / self.config.src_dir / "__init__.py").is_file()
            ):
                src_sub = workspace / self.config.src_dir
                if src_sub.is_dir() and str(src_sub) not in pp_parts:
                    pp_parts.insert(0, str(src_sub))
            if hook_dir is not None and overrides_json is not None:
                pp_parts.insert(0, str(hook_dir))
                env["DIFFGUARD_OVERRIDES_JSON"] = str(overrides_json)
                if sentinel_path is not None:
                    env["DIFFGUARD_HIT_SENTINEL"] = str(sentinel_path)
                if self.config.sandbox_policy == "audit-ro":
                    env["DIFFGUARD_AUDIT_REPO_ROOT"] = str(self.repo_path)
                    env["DIFFGUARD_AUDIT_TMP_ROOT"] = str(run_dir)
                    env["DIFFGUARD_AUDIT_LOG"] = str(audit_log_path)
            if env.get("PYTHONPATH"):
                pp_parts.append(env["PYTHONPATH"])
            env["PYTHONPATH"] = os.pathsep.join(pp_parts)

            exit_code, stdout, stderr, timed_out = _run_subprocess_with_tree_kill(
                pytest_cmd,
                cwd=workspace,
                env=env,
                timeout_sec=effective_timeout,
            )

            audit_violations = _read_audit_violations(audit_log_path)
            hook_hit = True
            if (
                use_zero_copy
                and file_overrides
                and not timed_out
                and sentinel_path is not None
                and not sentinel_path.is_file()
            ):
                hook_hit = False

            if (
                use_zero_copy
                and file_overrides
                and self.config.fallback_worktree
                and (audit_violations or (not timed_out and exit_code == 0 and not hook_hit))
            ):
                needs_worktree_fallback = True
                logger.warning(
                    "Falling back to isolated worktree for %s (audit_violations=%d, hook_hit=%s).",
                    sorted(file_overrides.keys()),
                    len(audit_violations),
                    hook_hit,
                )

            if not needs_worktree_fallback:
                duration_ms = int((time.perf_counter() - t0) * 1000)

                passed, failed, failures = parse_junit_xml(junit_path)
                durations_ms = parse_junit_durations_ms(junit_path)
                if exit_code != 0 and not timed_out and not failures and (passed + failed == 0):
                    passed, failed, failures = parse_pytest_stdout_fallback(stdout, stderr)
                if timed_out and not failures:
                    failures = [
                        {
                            "test_name": tests[0] if tests else "<sandbox>",
                            "message": f"Execution exceeded timeout of {effective_timeout}s",
                            "traceback": stdout[-2000:] + "\n" + stderr[-1000:],
                        }
                    ]
                    failed = max(failed, 1)

                persisted_cov: Path | None = None
                if collect_coverage and cov_file.is_file():
                    persisted_cov = self._artifact_dir / f"cov_{uuid.uuid4().hex}.sqlite"
                    shutil.copy2(cov_file, persisted_cov)

                result = SandboxResult(
                    exit_code=exit_code,
                    passed_count=passed,
                    failed_count=failed,
                    duration_ms=duration_ms,
                    stdout_tail="\n".join(stdout.splitlines()[-40:]),
                    stderr_tail="\n".join(stderr.splitlines()[-30:]),
                    timed_out=timed_out,
                )
                return SandboxExecutionOutput(
                    result=result,
                    raw_failures=failures,
                    coverage_data_path=persisted_cov,
                    hook_fallback_used=force_copy,
                    audit_violations=audit_violations,
                    hook_hit=hook_hit,
                    test_durations_ms=durations_ms,
                )
        finally:
            if pooled_workspace is not None:
                self._workspace_pool.restore_and_release(
                    pooled_workspace,
                    undo_log,
                    poisoned=timed_out,
                )
            shutil.rmtree(run_dir, ignore_errors=True)

        with self._pool_lock:
            self.hook_fallback_count += 1
        return self._run_in_worktree(
            tests=tests,
            extra_files=extra_files,
            file_overrides=file_overrides,
            collect_coverage=collect_coverage,
            cov_target=cov_target,
            cov_context=cov_context,
            fail_fast=fail_fast,
            extra_pytest_args=extra_pytest_args,
            timeout_sec=timeout_sec,
        )

    async def _run_in_worktree_async(
        self,
        *,
        tests: list[str] | None,
        extra_files: dict[str, str] | None,
        file_overrides: dict[str, str] | None,
        collect_coverage: bool,
        cov_target: str,
        cov_context: bool,
        fail_fast: bool,
        extra_pytest_args: list[str] | None,
        timeout_sec: float | None,
    ) -> SandboxExecutionOutput:
        assert self._artifact_dir is not None
        if not await asyncio.to_thread(self._is_git_repo_with_head):
            return await self.run_pytest_async(
                tests=tests,
                extra_files=extra_files,
                file_overrides=file_overrides,
                collect_coverage=collect_coverage,
                cov_target=cov_target,
                cov_context=cov_context,
                fail_fast=fail_fast,
                extra_pytest_args=extra_pytest_args,
                timeout_sec=timeout_sec,
                force_copy=True,
            )

        effective_timeout = (
            float(timeout_sec)
            if timeout_sec is not None
            else float(self.config.sandbox_timeout_sec)
        )
        t0 = time.perf_counter()
        run_dir = self._artifact_dir / f"wt_{uuid.uuid4().hex}"
        wt_dir = run_dir / "repo"
        run_tmp = run_dir / "tmp"
        run_cache = run_dir / "pytest_cache"
        run_basetemp = run_dir / "basetemp"
        run_tmp.mkdir(parents=True, exist_ok=True)
        run_cache.mkdir(parents=True, exist_ok=True)
        wt_created = False

        try:
            add_proc = await asyncio.to_thread(
                subprocess.run,
                ["git", "worktree", "add", "--detach", str(wt_dir), "HEAD"],
                cwd=self.repo_path,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if add_proc.returncode != 0:
                return await self.run_pytest_async(
                    tests=tests,
                    extra_files=extra_files,
                    file_overrides=file_overrides,
                    collect_coverage=collect_coverage,
                    cov_target=cov_target,
                    cov_context=cov_context,
                    fail_fast=fail_fast,
                    extra_pytest_args=extra_pytest_args,
                    timeout_sec=timeout_sec,
                    force_copy=True,
                )
            wt_created = True
            await asyncio.to_thread(_copy_repo_tree, self.repo_path, wt_dir)
            for rel_map in (file_overrides or {}, extra_files or {}):
                for rel_path, content in rel_map.items():
                    target = (wt_dir / rel_path).resolve()
                    if not target.is_relative_to(wt_dir.resolve()):
                        raise ValueError(f"Sandbox overlay escapes worktree root: {rel_path}")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(content, encoding="utf-8")

            junit_path = run_dir / "junit.xml"
            cov_file = run_dir / ".coverage"
            targets_file = run_dir / "targets.txt"
            target_py = await asyncio.to_thread(
                resolve_target_python,
                self.repo_path,
                configured_python=self.config.target_python,
                require_coverage=collect_coverage,
            )
            cov_rc = (
                await asyncio.to_thread(prepare_isolated_coveragerc, wt_dir, run_dir)
                if collect_coverage
                else None
            )
            probed = await asyncio.to_thread(probe_target_pytest_plugins, target_py)
            combined_extra = [*self.config.sandbox_pytest_args, *(extra_pytest_args or [])]
            pytest_args, used_targets_file = _build_pytest_args(
                workspace=wt_dir,
                junit_path=str(junit_path),
                tests=tests,
                collect_coverage=collect_coverage,
                cov_target=cov_target,
                cov_context=cov_context,
                fail_fast=fail_fast,
                extra_pytest_args=combined_extra or None,
                targets_file=targets_file,
                cache_dir_arg=str(run_cache),
                basetemp_arg=str(run_basetemp),
                probed_plugins=probed,
                cov_config_arg=str(cov_rc) if cov_rc is not None else None,
            )
            pytest_cmd = _build_pytest_cmd(
                target_py,
                pytest_args,
                targets_file_arg=str(targets_file) if used_targets_file else None,
            )
            env = dict(os.environ)
            env["COVERAGE_FILE"] = str(cov_file)
            if cov_rc is not None:
                env["COVERAGE_RCFILE"] = str(cov_rc)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["TMP"] = str(run_tmp)
            env["TEMP"] = str(run_tmp)
            env["TMPDIR"] = str(run_tmp)
            pp_parts = [str(wt_dir)]
            if (wt_dir / "src").is_dir():
                pp_parts.insert(0, str(wt_dir / "src"))
            if env.get("PYTHONPATH"):
                pp_parts.append(env["PYTHONPATH"])
            env["PYTHONPATH"] = os.pathsep.join(pp_parts)

            exit_code, stdout, stderr, timed_out = await _run_subprocess_with_tree_kill_async(
                pytest_cmd,
                cwd=wt_dir,
                env=env,
                timeout_sec=effective_timeout,
            )
            duration_ms = int((time.perf_counter() - t0) * 1000)
            passed, failed, failures = parse_junit_xml(junit_path)
            durations_ms = parse_junit_durations_ms(junit_path)
            if exit_code != 0 and not timed_out and not failures and (passed + failed == 0):
                passed, failed, failures = parse_pytest_stdout_fallback(stdout, stderr)

            persisted_cov: Path | None = None
            if collect_coverage and cov_file.is_file():
                persisted_cov = self._artifact_dir / f"cov_{uuid.uuid4().hex}.sqlite"
                shutil.copy2(cov_file, persisted_cov)

            return SandboxExecutionOutput(
                result=SandboxResult(
                    exit_code=exit_code,
                    passed_count=passed,
                    failed_count=failed,
                    duration_ms=duration_ms,
                    stdout_tail="\n".join(stdout.splitlines()[-40:]),
                    stderr_tail="\n".join(stderr.splitlines()[-30:]),
                    timed_out=timed_out,
                ),
                raw_failures=failures,
                coverage_data_path=persisted_cov,
                hook_fallback_used=True,
                hook_hit=True,
                test_durations_ms=durations_ms,
            )
        finally:
            if wt_created:
                await asyncio.to_thread(
                    subprocess.run,
                    ["git", "worktree", "remove", "--force", str(wt_dir)],
                    cwd=self.repo_path,
                    capture_output=True,
                )
            shutil.rmtree(run_dir, ignore_errors=True)

    async def run_pytest_async(
        self,
        tests: list[str] | None = None,
        extra_files: dict[str, str] | None = None,
        file_overrides: dict[str, str] | None = None,
        collect_coverage: bool = False,
        cov_target: str = "src",
        cov_context: bool = True,
        fail_fast: bool = False,
        extra_pytest_args: list[str] | None = None,
        timeout_sec: float | None = None,
        force_copy: bool = False,
    ) -> SandboxExecutionOutput:
        """Execute pytest asynchronously on the caller's event loop with tree-kill cleanup."""
        if self._artifact_dir is None or self._workspace_pool is None:
            self.start()
        assert self._artifact_dir is not None
        assert self._workspace_pool is not None

        if not force_copy and self.config.sandbox_policy == "worktree" and file_overrides:
            return await self._run_in_worktree_async(
                tests=tests,
                extra_files=extra_files,
                file_overrides=file_overrides,
                collect_coverage=collect_coverage,
                cov_target=cov_target,
                cov_context=cov_context,
                fail_fast=fail_fast,
                extra_pytest_args=extra_pytest_args,
                timeout_sec=timeout_sec,
            )

        effective_timeout = (
            float(timeout_sec)
            if timeout_sec is not None
            else float(self.config.sandbox_timeout_sec)
        )
        t0 = time.perf_counter()

        run_dir = self._artifact_dir / f"run_{uuid.uuid4().hex}"
        run_tmp = run_dir / "tmp"
        run_cache = run_dir / "pytest_cache"
        run_basetemp = run_dir / "basetemp"
        audit_log_path = run_dir / "audit_violation.jsonl"
        run_tmp.mkdir(parents=True, exist_ok=True)
        run_cache.mkdir(parents=True, exist_ok=True)

        use_zero_copy = (not extra_files) and (not force_copy)
        pooled_workspace: Path | None = None
        workspace = self.repo_path
        undo_log = _OverlayUndoLog()
        timed_out = False
        hook_dir: Path | None = None
        overrides_json: Path | None = None
        sentinel_path: Path | None = None
        needs_worktree_fallback = False

        try:
            if use_zero_copy:
                if file_overrides:
                    hook_dir, overrides_json, sentinel_path = _prepare_zero_copy_hook(
                        self.repo_path,
                        run_dir,
                        file_overrides,
                    )
            else:
                pooled_workspace = await asyncio.to_thread(self._workspace_pool.acquire)
                workspace = pooled_workspace
                undo_log = await asyncio.to_thread(
                    self._workspace_pool.apply_and_track_overlays,
                    pooled_workspace,
                    extra_files,
                    file_overrides,
                )

            junit_path = run_dir / "junit.xml"
            cov_file = run_dir / ".coverage"
            targets_file = run_dir / "targets.txt"
            target_py = await asyncio.to_thread(
                resolve_target_python,
                self.repo_path,
                configured_python=self.config.target_python,
                require_coverage=collect_coverage,
            )
            cov_rc = (
                await asyncio.to_thread(prepare_isolated_coveragerc, workspace, run_dir)
                if collect_coverage
                else None
            )
            probed_plugins = await asyncio.to_thread(probe_target_pytest_plugins, target_py)
            combined_extra = [*self.config.sandbox_pytest_args, *(extra_pytest_args or [])]
            pytest_args, used_targets_file = _build_pytest_args(
                workspace=workspace,
                junit_path=str(junit_path),
                tests=tests,
                collect_coverage=collect_coverage,
                cov_target=cov_target,
                cov_context=cov_context,
                fail_fast=fail_fast,
                extra_pytest_args=combined_extra or None,
                targets_file=targets_file,
                cache_dir_arg=str(run_cache),
                basetemp_arg=str(run_basetemp),
                probed_plugins=probed_plugins,
                cov_config_arg=str(cov_rc) if cov_rc is not None else None,
            )
            pytest_cmd = _build_pytest_cmd(
                target_py,
                pytest_args,
                targets_file_arg=str(targets_file) if used_targets_file else None,
            )

            env = dict(os.environ)
            env["COVERAGE_FILE"] = str(cov_file)
            if cov_rc is not None:
                env["COVERAGE_RCFILE"] = str(cov_rc)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["TMP"] = str(run_tmp)
            env["TEMP"] = str(run_tmp)
            env["TMPDIR"] = str(run_tmp)
            pp_parts = [str(workspace)]
            top_src = workspace / "src"
            if top_src.is_dir():
                pp_parts.insert(0, str(top_src))
            elif (
                "/" not in self.config.src_dir
                and "\\" not in self.config.src_dir
                and self.config.src_dir not in (".", "")
                and not (workspace / self.config.src_dir / "__init__.py").is_file()
            ):
                src_sub = workspace / self.config.src_dir
                if src_sub.is_dir() and str(src_sub) not in pp_parts:
                    pp_parts.insert(0, str(src_sub))
            if hook_dir is not None and overrides_json is not None:
                pp_parts.insert(0, str(hook_dir))
                env["DIFFGUARD_OVERRIDES_JSON"] = str(overrides_json)
                if sentinel_path is not None:
                    env["DIFFGUARD_HIT_SENTINEL"] = str(sentinel_path)
                if self.config.sandbox_policy == "audit-ro":
                    env["DIFFGUARD_AUDIT_REPO_ROOT"] = str(self.repo_path)
                    env["DIFFGUARD_AUDIT_TMP_ROOT"] = str(run_dir)
                    env["DIFFGUARD_AUDIT_LOG"] = str(audit_log_path)
            if env.get("PYTHONPATH"):
                pp_parts.append(env["PYTHONPATH"])
            env["PYTHONPATH"] = os.pathsep.join(pp_parts)

            exit_code, stdout, stderr, timed_out = await _run_subprocess_with_tree_kill_async(
                pytest_cmd,
                cwd=workspace,
                env=env,
                timeout_sec=effective_timeout,
            )

            audit_violations = _read_audit_violations(audit_log_path)
            hook_hit = True
            if (
                use_zero_copy
                and file_overrides
                and not timed_out
                and sentinel_path is not None
                and not sentinel_path.is_file()
            ):
                hook_hit = False

            if (
                use_zero_copy
                and file_overrides
                and self.config.fallback_worktree
                and (audit_violations or (not timed_out and exit_code == 0 and not hook_hit))
            ):
                needs_worktree_fallback = True
                logger.warning(
                    "Falling back to isolated worktree for %s (audit_violations=%d, hook_hit=%s).",
                    sorted(file_overrides.keys()),
                    len(audit_violations),
                    hook_hit,
                )

            if not needs_worktree_fallback:
                duration_ms = int((time.perf_counter() - t0) * 1000)
                passed, failed, failures = parse_junit_xml(junit_path)
                durations_ms = parse_junit_durations_ms(junit_path)
                if exit_code != 0 and not timed_out and not failures and (passed + failed == 0):
                    passed, failed, failures = parse_pytest_stdout_fallback(stdout, stderr)
                if timed_out and not failures:
                    failures = [
                        {
                            "test_name": tests[0] if tests else "<sandbox>",
                            "message": f"Execution exceeded timeout of {effective_timeout}s",
                            "traceback": stdout[-2000:] + "\n" + stderr[-1000:],
                        }
                    ]
                    failed = max(failed, 1)

                persisted_cov: Path | None = None
                if collect_coverage and cov_file.is_file():
                    persisted_cov = self._artifact_dir / f"cov_{uuid.uuid4().hex}.sqlite"
                    shutil.copy2(cov_file, persisted_cov)

                result = SandboxResult(
                    exit_code=exit_code,
                    passed_count=passed,
                    failed_count=failed,
                    duration_ms=duration_ms,
                    stdout_tail="\n".join(stdout.splitlines()[-40:]),
                    stderr_tail="\n".join(stderr.splitlines()[-30:]),
                    timed_out=timed_out,
                )
                return SandboxExecutionOutput(
                    result=result,
                    raw_failures=failures,
                    coverage_data_path=persisted_cov,
                    hook_fallback_used=force_copy,
                    audit_violations=audit_violations,
                    hook_hit=hook_hit,
                    test_durations_ms=durations_ms,
                )
        finally:
            if pooled_workspace is not None:
                self._workspace_pool.restore_and_release(
                    pooled_workspace,
                    undo_log,
                    poisoned=timed_out,
                )
            shutil.rmtree(run_dir, ignore_errors=True)

        with self._pool_lock:
            self.hook_fallback_count += 1
        return await self._run_in_worktree_async(
            tests=tests,
            extra_files=extra_files,
            file_overrides=file_overrides,
            collect_coverage=collect_coverage,
            cov_target=cov_target,
            cov_context=cov_context,
            fail_fast=fail_fast,
            extra_pytest_args=extra_pytest_args,
            timeout_sec=timeout_sec,
        )


def create_sandbox_runner(
    repo_path: Path,
    config: DiffGuardConfig | None = None,
) -> LocalSandboxRunner:
    """Instantiate isolated `LocalSandboxRunner` (`audit-ro` by default)."""
    return LocalSandboxRunner(repo_path=repo_path, config=config or DiffGuardConfig())
