"""Sandbox execution, pytest report parsing, and incremental coverage analysis."""

from diffguard.sandbox.coverage_parser import (
    IncrementalCoverageResult,
    compute_incremental_coverage,
)
from diffguard.sandbox.pytest_parser import parse_junit_xml, parse_pytest_stdout_fallback
from diffguard.sandbox.runner import (
    BaseSandboxRunner,
    DockerSandboxRunner,
    LocalSandboxRunner,
    SandboxExecutionOutput,
    create_sandbox_runner,
    is_docker_available,
)

__all__ = [
    "BaseSandboxRunner",
    "DockerSandboxRunner",
    "IncrementalCoverageResult",
    "LocalSandboxRunner",
    "SandboxExecutionOutput",
    "compute_incremental_coverage",
    "create_sandbox_runner",
    "is_docker_available",
    "parse_junit_xml",
    "parse_pytest_stdout_fallback",
]
