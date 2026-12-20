"""Sandbox execution, pytest report parsing, and incremental coverage analysis."""

from diffguard.sandbox.coverage_parser import (
    IncrementalCoverageResult,
    compute_incremental_coverage,
)
from diffguard.sandbox.pytest_parser import (
    parse_junit_durations_ms,
    parse_junit_xml,
    parse_pytest_stdout_fallback,
)
from diffguard.sandbox.runner import (
    BaseSandboxRunner,
    LocalSandboxRunner,
    SandboxExecutionOutput,
    create_sandbox_runner,
    terminate_process_tree,
)

__all__ = [
    "BaseSandboxRunner",
    "IncrementalCoverageResult",
    "LocalSandboxRunner",
    "SandboxExecutionOutput",
    "compute_incremental_coverage",
    "create_sandbox_runner",
    "parse_junit_durations_ms",
    "parse_junit_xml",
    "parse_pytest_stdout_fallback",
    "terminate_process_tree",
]
