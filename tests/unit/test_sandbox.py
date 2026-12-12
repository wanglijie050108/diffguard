"""Unit tests for sandbox runners, JUnit/stdout parsers, and incremental coverage."""

from pathlib import Path
from unittest.mock import MagicMock

from diffguard.config import DiffGuardConfig
from diffguard.models.diff import ChangeType, FileDiff
from diffguard.sandbox import (
    DockerSandboxRunner,
    LocalSandboxRunner,
    compute_incremental_coverage,
    parse_junit_xml,
    parse_pytest_stdout_fallback,
)


def test_parse_junit_xml_and_stdout_fallback(tmp_path: Path) -> None:
    xml_path = tmp_path / "junit.xml"
    xml_path.write_text(
        """<testsuites>
  <testsuite name="pytest" tests="2" failures="1">
    <testcase classname="tests.test_x" name="test_ok" time="0.01"/>
    <testcase classname="tests.test_x" name="test_fail" time="0.01">
      <failure message="AssertionError: assert 1 == 2">Traceback: assert 1 == 2</failure>
    </testcase>
  </testsuite>
</testsuites>""",
        encoding="utf-8",
    )
    passed, failed, failures = parse_junit_xml(xml_path)
    assert passed == 1
    assert failed == 1
    assert len(failures) == 1
    assert failures[0]["test_name"] == "tests.test_x::test_fail"

    p2, f2, fail2 = parse_pytest_stdout_fallback(
        "ImportError while importing test module\nE   ModuleNotFoundError: No module named 'foo'",
        "",
    )
    assert p2 == 0
    assert f2 == 1
    assert "ModuleNotFoundError" in fail2[0]["message"]


def test_local_sandbox_isolation_overrides_and_incremental_coverage(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "billing.py").write_text(
        "def fee(amount: int) -> int:\n    if amount > 100:\n        return 0\n    return 10\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_billing.py").write_text(
        "from src.billing import fee\ndef test_fee_small():\n    assert fee(50) == 10\n",
        encoding="utf-8",
    )

    cfg = DiffGuardConfig(sandbox_mode="local", src_dir="src")
    with LocalSandboxRunner(tmp_path, cfg) as sandbox:
        # Run with coverage: line 3 (return 0) is uncovered!
        out = sandbox.run_pytest(collect_coverage=True, cov_target="src")
        assert out.result.exit_code == 0
        assert out.coverage_data_path is not None

        diffs = [
            FileDiff(
                file_path="src/billing.py",
                change_type=ChangeType.MODIFIED,
                added_lines=[2, 3, 4],
            )
        ]
        cov_res = compute_incremental_coverage(out.coverage_data_path, tmp_path, diffs)
        assert cov_res.uncovered_lines_by_file == {"src/billing.py": [3]}
        assert 0.5 < cov_res.line_coverage < 1.0

        # File override in sandbox must NOT mutate host repo
        override_out = sandbox.run_pytest(
            file_overrides={"src/billing.py": "def fee(amount: int) -> int:\n    return 999\n"},
            fail_fast=True,
        )
        assert override_out.result.exit_code != 0
        assert "return 10" in (tmp_path / "src" / "billing.py").read_text(encoding="utf-8")


def test_docker_sandbox_runner_hardened_configuration(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    mock_container = MagicMock()

    def _fake_exec_run(cmd, workdir, environment, demux):
        # Simulate pytest creating junit.xml inside host_out_dir
        junit_arg = next(a for a in cmd if a.startswith("--junitxml="))
        container_junit = junit_arg.split("=", 1)[1]
        # Map /tmp/sandbox_out/<run_id>/junit.xml back to host_out_dir
        run_id = container_junit.split("/")[3]
        host_junit = runner._host_out_dir / run_id / "junit.xml"
        host_junit.write_text(
            '<testsuite><testcase classname="t" name="test_ok"/></testsuite>',
            encoding="utf-8",
        )
        return MagicMock(exit_code=0, output=(b"1 passed\n", b""))

    mock_container.exec_run.side_effect = _fake_exec_run
    mock_client = MagicMock()
    mock_client.containers.run.return_value = mock_container

    cfg = DiffGuardConfig(sandbox_mode="docker", sandbox_timeout_sec=10)
    runner = DockerSandboxRunner(tmp_path, cfg, docker_client=mock_client)
    with runner:
        out = runner.run_pytest(tests=["tests/test_x.py"])

    assert out.result.exit_code == 0
    assert out.result.passed_count == 1
    run_kwargs = mock_client.containers.run.call_args.kwargs
    assert run_kwargs["network_disabled"] is True
    assert run_kwargs["mem_limit"] == "512m"
    assert run_kwargs["user"] == "1000:1000"
    assert run_kwargs["volumes"][str(tmp_path.resolve())]["mode"] == "ro"
    mock_container.remove.assert_called_once_with(force=True)


def test_docker_sandbox_runner_detects_timeout_sigkill_exit_137(tmp_path: Path) -> None:
    """Regression test: container.kill() causing exec_run exit_code=137 sets timed_out=True."""
    import time

    (tmp_path / "src").mkdir()
    mock_container = MagicMock()

    def _slow_exec_run(cmd, workdir, environment, demux):
        time.sleep(1.5)
        return MagicMock(exit_code=137, output=(b"", b""))

    mock_container.exec_run.side_effect = _slow_exec_run
    mock_client = MagicMock()
    mock_client.containers.run.return_value = mock_container

    cfg = DiffGuardConfig(sandbox_mode="docker", sandbox_timeout_sec=1)
    runner = DockerSandboxRunner(tmp_path, cfg, docker_client=mock_client)
    with runner:
        out = runner.run_pytest(tests=["tests/test_x.py"], timeout_sec=1)

    assert out.result.timed_out is True
    assert out.result.exit_code == 124
    mock_container.kill.assert_called_once()
    mock_container.remove.assert_called_once_with(force=True)
