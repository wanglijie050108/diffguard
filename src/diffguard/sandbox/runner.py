"""Isolated sandbox execution runners (Docker container pool + local temp fallback)."""

import logging
import os
import shutil
import subprocess
import sys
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
from diffguard.sandbox.pytest_parser import parse_junit_xml, parse_pytest_stdout_fallback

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


def _apply_workspace_overlays(
    workspace: Path,
    extra_files: dict[str, str] | None,
    file_overrides: dict[str, str] | None,
) -> None:
    for rel_map in (file_overrides or {}, extra_files or {}):
        for rel_path, content in rel_map.items():
            target = workspace / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")


def _build_pytest_args(
    workspace: Path,
    junit_path: str,
    tests: list[str] | None,
    collect_coverage: bool,
    cov_target: str,
    fail_fast: bool,
    extra_pytest_args: list[str] | None,
    targets_file: Path | None = None,
) -> list[str]:
    args: list[str] = [
        f"--junitxml={junit_path}",
        "-W",
        "ignore::pytest.PytestDeprecationWarning",
        "-q",
    ]
    extra_args_list = list(extra_pytest_args or [])
    if "randomly" not in extra_args_list:
        args.extend(["-p", "no:randomly"])
    if fail_fast:
        args.append("-x")
    if collect_coverage:
        target = cov_target if (workspace / cov_target).exists() else "."
        args.extend([f"--cov={target}", "--cov-branch"])
    if extra_args_list:
        args.extend(extra_args_list)
    if tests:
        if targets_file is not None and len(tests) > 15:
            targets_file.write_text("\n".join(tests) + "\n", encoding="utf-8")
            args.append(f"@{targets_file}")
        else:
            args.extend(tests)
    return args


class LocalSandboxRunner(BaseSandboxRunner):
    """Isolated temporary-directory subprocess sandbox (fallback when Docker is unavailable)."""

    def __init__(self, repo_path: Path, config: DiffGuardConfig | None = None) -> None:
        self.repo_path = repo_path.resolve()
        self.config = config or DiffGuardConfig()
        self._artifact_dir: Path | None = None

    def start(self) -> None:
        if self._artifact_dir is None:
            self._artifact_dir = Path(tempfile.mkdtemp(prefix="diffguard_local_artifacts_"))

    def stop(self) -> None:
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
    ) -> SandboxExecutionOutput:
        if self._artifact_dir is None:
            self.start()
        assert self._artifact_dir is not None

        effective_timeout = timeout_sec or self.config.sandbox_timeout_sec
        t0 = time.perf_counter()

        with tempfile.TemporaryDirectory(prefix="diffguard_sandbox_") as tmp_dir:
            workspace = Path(tmp_dir) / "repo"
            _copy_repo_tree(self.repo_path, workspace)
            _apply_workspace_overlays(workspace, extra_files, file_overrides)

            junit_path = Path(tmp_dir) / "junit.xml"
            cov_file = Path(tmp_dir) / ".coverage"
            targets_file = Path(tmp_dir) / "targets.txt"
            pytest_args = _build_pytest_args(
                workspace=workspace,
                junit_path=str(junit_path),
                tests=tests,
                collect_coverage=collect_coverage,
                cov_target=cov_target,
                fail_fast=fail_fast,
                extra_pytest_args=extra_pytest_args,
                targets_file=targets_file,
            )

            env = dict(os.environ)
            env["COVERAGE_FILE"] = str(cov_file)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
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
            ):
                src_sub = workspace / self.config.src_dir
                if src_sub.is_dir() and str(src_sub) not in pp_parts:
                    pp_parts.insert(0, str(src_sub))
            if env.get("PYTHONPATH"):
                pp_parts.append(env["PYTHONPATH"])
            env["PYTHONPATH"] = os.pathsep.join(pp_parts)

            timed_out = False
            stdout = ""
            stderr = ""
            exit_code = 1

            try:
                proc = subprocess.run(
                    [sys.executable, "-m", "pytest", *pytest_args],
                    cwd=workspace,
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=effective_timeout,
                )
                exit_code = proc.returncode
                stdout = proc.stdout
                stderr = proc.stderr
            except subprocess.TimeoutExpired as exc:
                timed_out = True
                exit_code = 124
                stdout = (
                    exc.stdout.decode("utf-8", errors="replace")
                    if isinstance(exc.stdout, bytes)
                    else (exc.stdout or "")
                )
                stderr = (
                    exc.stderr.decode("utf-8", errors="replace")
                    if isinstance(exc.stderr, bytes)
                    else (exc.stderr or "")
                )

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
            )


class DockerSandboxRunner(BaseSandboxRunner):
    """Hardened Docker container sandbox (no network, read-only repo mount, resource limits)."""

    def __init__(
        self,
        repo_path: Path,
        config: DiffGuardConfig | None = None,
        docker_client: Any | None = None,
    ) -> None:
        self.repo_path = repo_path.resolve()
        self.config = config or DiffGuardConfig()
        self._client = docker_client
        self._container: Any | None = None
        self._host_out_dir: Path | None = None
        self._container_lock = threading.Lock()

    def _get_client(self) -> Any:
        if self._client is None:
            import docker

            self._client = docker.from_env()
        return self._client

    def start(self) -> None:
        with self._container_lock:
            if self._container is not None:
                return
            client = self._get_client()
            if self._host_out_dir is None:
                self._host_out_dir = Path(tempfile.mkdtemp(prefix="diffguard_docker_out_"))
            self._container = client.containers.run(
                image=self.config.sandbox_image,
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

    def stop(self) -> None:
        if self._container is not None:
            try:
                self._container.remove(force=True)
            except Exception as exc:  # pragma: no cover - defensive cleanup
                logger.warning("Failed to remove sandbox container: %s", exc)
            self._container = None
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
        if self._container is None:
            self.start()
        container = self._container
        assert container is not None
        assert self._host_out_dir is not None

        run_id = uuid.uuid4().hex
        host_run_dir = self._host_out_dir / run_id
        host_ws_dir = host_run_dir / "repo"
        host_ws_dir.mkdir(parents=True, exist_ok=True)
        _copy_repo_tree(self.repo_path, host_ws_dir)
        _apply_workspace_overlays(host_ws_dir, extra_files, file_overrides)

        container_ws = f"/tmp/sandbox_out/{run_id}/repo"
        container_junit = f"/tmp/sandbox_out/{run_id}/junit.xml"
        container_cov = f"/tmp/sandbox_out/{run_id}/.coverage"

        pp_entries = [container_ws]
        if (host_ws_dir / "src").is_dir():
            pp_entries.insert(0, f"{container_ws}/src")
        elif (
            "/" not in self.config.src_dir
            and "\\" not in self.config.src_dir
            and self.config.src_dir not in (".", "")
            and (host_ws_dir / self.config.src_dir).is_dir()
        ):
            pp_entries.insert(0, f"{container_ws}/{self.config.src_dir}")

        pytest_args = _build_pytest_args(
            workspace=host_ws_dir,
            junit_path=container_junit,
            tests=tests,
            collect_coverage=collect_coverage,
            cov_target=cov_target,
            fail_fast=fail_fast,
            extra_pytest_args=extra_pytest_args,
        )

        effective_timeout = timeout_sec or self.config.sandbox_timeout_sec
        timed_out = False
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
                cmd=["pytest", *pytest_args],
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
                with self._container_lock:
                    if self._container is container and container is not None:
                        try:
                            container.remove(force=True)
                        except Exception:  # pragma: no cover - defensive cleanup
                            pass
                        self._container = None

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

        host_cov = host_run_dir / ".coverage"
        cov_path = host_cov if (collect_coverage and host_cov.is_file()) else None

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
            coverage_data_path=cov_path,
        )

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
