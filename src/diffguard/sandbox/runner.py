"""Isolated sandbox execution runners (Docker container pool + local temp fallback)."""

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
from diffguard.sandbox.env_builder import ensure_repo_sandbox_image
from diffguard.sandbox.pytest_parser import parse_junit_xml, parse_pytest_stdout_fallback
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
    """沙箱单次执行的完整输出（含结构化 SandboxResult、原始失败详情与覆盖率文件路径）。"""

    result: SandboxResult
    raw_failures: list[dict[str, str]] = field(default_factory=list)
    coverage_data_path: Path | None = None
    hook_fallback_used: bool = False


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
        fail_fast: bool = False,
        extra_pytest_args: list[str] | None = None,
        timeout_sec: int | None = None,
    ) -> SandboxExecutionOutput:
        """Run pytest inside an isolated environment without mutating the host repository."""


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
) -> tuple[list[str], bool]:
    args: list[str] = [
        f"--junitxml={junit_path}",
        "-W",
        "ignore::pytest.PytestDeprecationWarning",
        "-q",
    ]
    if cache_dir_arg is not None:
        args.extend(["-o", f"cache_dir={cache_dir_arg}"])
    extra_args_list = list(extra_pytest_args or [])
    if "randomly" not in extra_args_list:
        args.extend(["-p", "no:randomly"])
    if fail_fast:
        args.append("-x")
    if collect_coverage:
        target = cov_target if (workspace / cov_target).exists() else "."
        args.extend(
            [
                f"--cov={target}",
                "--cov-branch",
                "--cov-context=test",
                "-W",
                "ignore::coverage.exceptions.CoverageWarning",
            ]
        )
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
import sys

_hook_dir = os.path.normcase(os.path.realpath(os.path.dirname(__file__)))
_cfg_path = os.environ.get("DIFFGUARD_OVERRIDES_JSON", "")
_sentinel_path = os.environ.get("DIFFGUARD_HIT_SENTINEL", "")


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

# Chain-load any downstream environment sitecustomize.py if present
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
"""


def _prepare_zero_copy_hook(
    repo_root: Path,
    run_dir: Path,
    file_overrides: dict[str, str],
) -> tuple[Path, Path, Path]:
    """Create a `sitecustomize.py` hook overriding Python sources in-memory + hit sentinel."""
    import json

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
            )
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        killpg_fn = getattr(os, "killpg", None)
        sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
        if killpg_fn is not None:
            try:
                killpg_fn(proc.pid, sigkill)
            except OSError:
                pass

    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass


def _run_subprocess_with_tree_kill(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    timeout_sec: int,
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
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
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

    def start(self) -> None:
        with self._pool_lock:
            self.hook_fallback_count = 0
            if self._artifact_dir is None:
                self._artifact_dir = Path(tempfile.mkdtemp(prefix="diffguard_local_artifacts_"))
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

    def run_pytest(
        self,
        tests: list[str] | None = None,
        extra_files: dict[str, str] | None = None,
        file_overrides: dict[str, str] | None = None,
        collect_coverage: bool = False,
        cov_target: str = "src",
        fail_fast: bool = False,
        extra_pytest_args: list[str] | None = None,
        timeout_sec: int | None = None,
        force_copy: bool = False,
    ) -> SandboxExecutionOutput:
        if self._artifact_dir is None or self._workspace_pool is None:
            self.start()
        assert self._artifact_dir is not None
        assert self._workspace_pool is not None

        effective_timeout = timeout_sec or self.config.sandbox_timeout_sec
        t0 = time.perf_counter()

        run_dir = self._artifact_dir / f"run_{uuid.uuid4().hex}"
        run_tmp = run_dir / "tmp"
        run_cache = run_dir / "pytest_cache"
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
        needs_copy_fallback = False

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
            combined_extra = [*self.config.sandbox_pytest_args, *(extra_pytest_args or [])]
            pytest_args, used_targets_file = _build_pytest_args(
                workspace=workspace,
                junit_path=str(junit_path),
                tests=tests,
                collect_coverage=collect_coverage,
                cov_target=cov_target,
                fail_fast=fail_fast,
                extra_pytest_args=combined_extra or None,
                targets_file=targets_file,
                cache_dir_arg=str(run_cache),
            )
            target_py = resolve_target_python(
                self.repo_path,
                configured_python=self.config.target_python,
                require_coverage=collect_coverage,
            )
            pytest_cmd = _build_pytest_cmd(
                target_py,
                pytest_args,
                targets_file_arg=str(targets_file) if used_targets_file else None,
            )

            env = dict(os.environ)
            env["COVERAGE_FILE"] = str(cov_file)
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
            if env.get("PYTHONPATH"):
                pp_parts.append(env["PYTHONPATH"])
            env["PYTHONPATH"] = os.pathsep.join(pp_parts)

            exit_code, stdout, stderr, timed_out = _run_subprocess_with_tree_kill(
                pytest_cmd,
                cwd=workspace,
                env=env,
                timeout_sec=effective_timeout,
            )

            if (
                use_zero_copy
                and file_overrides
                and not timed_out
                and exit_code == 0
                and sentinel_path is not None
                and not sentinel_path.is_file()
            ):
                needs_copy_fallback = True
                logger.warning(
                    "Zero-copy hook was not triggered for %s; falling back to copied workspace.",
                    sorted(file_overrides.keys()),
                )

            if not needs_copy_fallback:
                duration_ms = int((time.perf_counter() - t0) * 1000)

                passed, failed, failures = parse_junit_xml(junit_path)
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
        return self.run_pytest(
            tests=tests,
            extra_files=extra_files,
            file_overrides=file_overrides,
            collect_coverage=collect_coverage,
            cov_target=cov_target,
            fail_fast=fail_fast,
            extra_pytest_args=extra_pytest_args,
            timeout_sec=timeout_sec,
            force_copy=True,
        )


@dataclass
class _DockerWorkerSlot:
    """Isolated 1-to-1 `(workspace, container)` worker slot preventing cross-mutant kill."""

    slot_id: int
    workspace: Path
    container: Any | None = None


class DockerSandboxRunner(BaseSandboxRunner):
    """Hardened Docker container pool sandbox (no network, ro mount, per-worker container)."""

    def __init__(
        self,
        repo_path: Path,
        config: DiffGuardConfig | None = None,
        docker_client: Any | None = None,
    ) -> None:
        self.repo_path = repo_path.resolve()
        self.config = config or DiffGuardConfig()
        self._client = docker_client
        self._host_out_dir: Path | None = None
        self._container_lock = threading.Lock()
        self._workspace_pool: _WorkspacePool | None = None
        self._resolved_image: str | None = None
        self._max_slots = max(1, self.config.mutation_workers)
        self._available_slots: queue.Queue[_DockerWorkerSlot] = queue.Queue()
        self._all_slots: list[_DockerWorkerSlot] = []
        self._reserved_slots = 0
        self._started = False

    def _get_client(self) -> Any:
        if self._client is None:
            import docker

            self._client = docker.from_env()
        return self._client

    def _spawn_container(self) -> Any:
        assert self._host_out_dir is not None
        assert self._resolved_image is not None
        client = self._get_client()
        return client.containers.run(
            image=self._resolved_image,
            command=["sleep", "infinity"],
            detach=True,
            network_disabled=True,
            mem_limit=self.config.sandbox_mem_limit,
            nano_cpus=self.config.sandbox_nano_cpus,
            pids_limit=self.config.sandbox_pids_limit,
            user="1000:1000",
            working_dir="/workspace",
            volumes={
                str(self.repo_path): {"bind": "/workspace", "mode": "ro"},
                str(self._host_out_dir): {"bind": "/tmp/sandbox_out", "mode": "rw"},
            },
        )

    def start(self) -> None:
        with self._container_lock:
            if self._started:
                return
            client = self._get_client()
            if self._host_out_dir is None:
                self._host_out_dir = Path(tempfile.mkdtemp(prefix="diffguard_docker_out_"))
            if self._workspace_pool is None:
                self._workspace_pool = _WorkspacePool(
                    src_root=self.repo_path,
                    pool_root=self._host_out_dir / "pool",
                    max_slots=self._max_slots,
                )
            if self._resolved_image is None:
                self._resolved_image = (
                    ensure_repo_sandbox_image(self.repo_path, self.config.sandbox_image, client)
                    if self.config.sandbox_auto_build_deps
                    else self.config.sandbox_image
                )
            ws0 = self._workspace_pool.acquire()
            c0 = self._spawn_container()
            slot0 = _DockerWorkerSlot(slot_id=0, workspace=ws0, container=c0)
            self._reserved_slots = 1
            self._all_slots = [slot0]
            self._available_slots.put(slot0)
            self._started = True

    def _acquire_slot(self) -> _DockerWorkerSlot:
        assert self._workspace_pool is not None
        slot: _DockerWorkerSlot | None = None
        try:
            slot = self._available_slots.get_nowait()
        except queue.Empty:
            new_slot_id: int | None = None
            with self._container_lock:
                try:
                    slot = self._available_slots.get_nowait()
                except queue.Empty:
                    if self._reserved_slots < self._max_slots:
                        new_slot_id = self._reserved_slots
                        self._reserved_slots += 1
            if slot is None and new_slot_id is not None:
                ws = self._workspace_pool.acquire()
                container = self._spawn_container()
                created = _DockerWorkerSlot(slot_id=new_slot_id, workspace=ws, container=container)
                with self._container_lock:
                    self._all_slots.append(created)
                slot = created

        if slot is None:
            slot = self._available_slots.get()

        if slot.container is None:
            slot.container = self._spawn_container()
        return slot

    def stop(self) -> None:
        with self._container_lock:
            slots_to_clean = list(self._all_slots)
            self._all_slots.clear()
            self._available_slots = queue.Queue()
            self._reserved_slots = 0
            self._started = False

        for slot in slots_to_clean:
            if slot.container is not None:
                try:
                    slot.container.remove(force=True)
                except Exception as exc:  # pragma: no cover - defensive cleanup
                    logger.warning(
                        "Failed to remove sandbox container (slot %d): %s", slot.slot_id, exc
                    )
                slot.container = None

        self._workspace_pool = None
        if self._host_out_dir is not None and self._host_out_dir.exists():
            shutil.rmtree(self._host_out_dir, ignore_errors=True)
            self._host_out_dir = None

    def run_pytest(
        self,
        tests: list[str] | None = None,
        extra_files: dict[str, str] | None = None,
        file_overrides: dict[str, str] | None = None,
        collect_coverage: bool = False,
        cov_target: str = "src",
        fail_fast: bool = False,
        extra_pytest_args: list[str] | None = None,
        timeout_sec: int | None = None,
    ) -> SandboxExecutionOutput:
        if not self._started or self._workspace_pool is None:
            self.start()
        assert self._host_out_dir is not None
        assert self._workspace_pool is not None

        run_id = uuid.uuid4().hex
        host_run_dir = self._host_out_dir / f"run_{run_id}"
        host_run_dir.mkdir(parents=True, exist_ok=True)

        slot = self._acquire_slot()
        container = slot.container
        assert container is not None
        host_ws_dir = slot.workspace
        worker_name = host_ws_dir.parent.name
        container_ws = f"/tmp/sandbox_out/pool/{worker_name}/repo"
        container_junit = f"/tmp/sandbox_out/run_{run_id}/junit.xml"
        container_cov = f"/tmp/sandbox_out/run_{run_id}/.coverage"
        container_targets = f"/tmp/sandbox_out/run_{run_id}/targets.txt"
        container_cache = f"/tmp/sandbox_out/run_{run_id}/pytest_cache"

        undo_log = _OverlayUndoLog()
        timed_out = False

        try:
            undo_log = self._workspace_pool.apply_and_track_overlays(
                host_ws_dir, extra_files, file_overrides
            )

            pp_entries = [container_ws]
            if (host_ws_dir / "src").is_dir():
                pp_entries.insert(0, f"{container_ws}/src")
            elif (
                "/" not in self.config.src_dir
                and "\\" not in self.config.src_dir
                and self.config.src_dir not in (".", "")
                and (host_ws_dir / self.config.src_dir).is_dir()
                and not (host_ws_dir / self.config.src_dir / "__init__.py").is_file()
            ):
                pp_entries.insert(0, f"{container_ws}/{self.config.src_dir}")

            combined_extra = [*self.config.sandbox_pytest_args, *(extra_pytest_args or [])]
            pytest_args, used_targets_file = _build_pytest_args(
                workspace=host_ws_dir,
                junit_path=container_junit,
                tests=tests,
                collect_coverage=collect_coverage,
                cov_target=cov_target,
                fail_fast=fail_fast,
                extra_pytest_args=combined_extra or None,
                targets_file=host_run_dir / "targets.txt",
                cache_dir_arg=container_cache,
            )
            pytest_cmd = _build_pytest_cmd(
                None,
                pytest_args,
                targets_file_arg=container_targets if used_targets_file else None,
            )

            effective_timeout = timeout_sec or self.config.sandbox_timeout_sec
            timeout_event = threading.Event()
            timer = threading.Timer(
                effective_timeout,
                self._kill_on_timeout,
                args=(container, timeout_event),
            )
            timer.start()
            t0 = time.perf_counter()

            try:
                exec_res = container.exec_run(
                    cmd=pytest_cmd,
                    workdir=container_ws,
                    environment={
                        "COVERAGE_FILE": container_cov,
                        "PYTHONDONTWRITEBYTECODE": "1",
                        "PYTHONPATH": ":".join(pp_entries),
                    },
                    demux=True,
                )
                exit_code = int(exec_res.exit_code)
                raw_out, raw_err = (
                    exec_res.output
                    if isinstance(exec_res.output, tuple)
                    else (
                        exec_res.output,
                        b"",
                    )
                )
                stdout = (raw_out or b"").decode("utf-8", errors="replace")
                stderr = (raw_err or b"").decode("utf-8", errors="replace")
            except Exception as exc:
                timed_out = True
                exit_code = 124
                stdout = ""
                stderr = str(exc)
            finally:
                timer.cancel()
                if timeout_event.is_set():
                    timed_out = True
                    exit_code = 124
                    try:
                        container.remove(force=True)
                    except Exception:  # pragma: no cover - defensive cleanup
                        pass
                    slot.container = None

            duration_ms = int((time.perf_counter() - t0) * 1000)

            host_junit = host_run_dir / "junit.xml"
            passed, failed, failures = parse_junit_xml(host_junit)
            if exit_code != 0 and not timed_out and not failures and (passed + failed == 0):
                passed, failed, failures = parse_pytest_stdout_fallback(stdout, stderr)
            if timed_out and not failures:
                failures = [
                    {
                        "test_name": tests[0] if tests else "<docker-sandbox>",
                        "message": (
                            f"Docker container execution exceeded timeout of {effective_timeout}s"
                        ),
                        "traceback": stderr[-1500:],
                    }
                ]
                failed = max(failed, 1)

            persisted_cov: Path | None = None
            host_cov = host_run_dir / ".coverage"
            if collect_coverage and host_cov.is_file():
                persisted_cov = self._host_out_dir / f"cov_{uuid.uuid4().hex}.sqlite"
                shutil.copy2(host_cov, persisted_cov)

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
            )
        finally:
            self._workspace_pool.restore_workspace(host_ws_dir, undo_log, poisoned=timed_out)
            self._available_slots.put(slot)
            shutil.rmtree(host_run_dir, ignore_errors=True)

    def _kill_on_timeout(self, container: Any, timeout_event: threading.Event) -> None:
        timeout_event.set()
        try:
            container.kill()
        except Exception:  # pragma: no cover - defensive timeout cleanup
            pass


def is_docker_available() -> bool:
    """Return True if Docker daemon responds to ping."""
    try:
        import docker

        client = docker.from_env()
        return bool(client.ping())
    except Exception:
        return False


def create_sandbox_runner(
    repo_path: Path,
    config: DiffGuardConfig | None = None,
) -> BaseSandboxRunner:
    """Instantiate DockerSandboxRunner or safely fall back to LocalSandboxRunner."""
    cfg = config or DiffGuardConfig()
    if cfg.sandbox_mode == "docker":
        return DockerSandboxRunner(repo_path=repo_path, config=cfg)
    if cfg.sandbox_mode == "local":
        return LocalSandboxRunner(repo_path=repo_path, config=cfg)

    if is_docker_available():
        return DockerSandboxRunner(repo_path=repo_path, config=cfg)

    logger.warning("Docker daemon is unavailable; falling back to isolated LocalSandboxRunner.")
    return LocalSandboxRunner(repo_path=repo_path, config=cfg)
