"""Unit tests for sandbox runners, JUnit/stdout parsers, and incremental coverage."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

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


def test_workspace_pool_reuses_workers_without_full_recopy_and_isolates_overlays(
    tmp_path: Path, monkeypatch
) -> None:
    import diffguard.sandbox.runner as runner_mod

    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "calc.py").write_text(
        "def mul(x: int) -> int:\n    return x * 2\n", encoding="utf-8"
    )
    (tmp_path / "tests" / "test_calc.py").write_text(
        "from src.calc import mul\ndef test_mul():\n    assert mul(3) == 6\n",
        encoding="utf-8",
    )

    copy_calls = 0
    orig_copy = runner_mod._copy_repo_tree

    def _counting_copy(src_root: Path, dst_root: Path) -> None:
        nonlocal copy_calls
        copy_calls += 1
        orig_copy(src_root, dst_root)

    monkeypatch.setattr(runner_mod, "_copy_repo_tree", _counting_copy)

    cfg = DiffGuardConfig(sandbox_mode="local", mutation_workers=2)
    with LocalSandboxRunner(tmp_path, cfg) as sandbox:
        for i in range(6):
            if i % 2 == 0:
                out = sandbox.run_pytest(
                    tests=["tests/test_calc.py"],
                    file_overrides={"src/calc.py": "def mul(x: int) -> int:\n    return 0\n"},
                    extra_files={"tests/test_ephemeral.py": "def test_ok():\n    assert True\n"},
                )
                assert out.result.exit_code != 0
            else:
                # Overlays from previous run must be byte-exact restored and unlinked
                out = sandbox.run_pytest(tests=["tests/test_calc.py"])
                assert out.result.exit_code == 0

        # Ensure ephemeral extra_file never lingered in any worker workspace
        assert copy_calls <= 2
        for worker_dir in (sandbox._artifact_dir / "pool").glob("worker_*"):  # type: ignore[union-attr]
            assert not (worker_dir / "repo" / "tests" / "test_ephemeral.py").exists()
            assert "x * 2" in (worker_dir / "repo" / "src" / "calc.py").read_text(encoding="utf-8")


def test_env_builder_dependency_fingerprint_and_cached_image_reuse(tmp_path: Path) -> None:
    from diffguard.sandbox import compute_dependency_fingerprint, ensure_repo_sandbox_image

    # No manifests -> empty fingerprint -> use base image directly
    fp0, specs0, meta0 = compute_dependency_fingerprint(tmp_path)
    assert fp0 == ""
    assert specs0 == []
    assert meta0 is None

    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo-app"\nversion = "1.2.3"\n'
        'dependencies = ["httpx>=0.27"]\n\n'
        '[project.optional-dependencies]\ntest = ["pytest-mock>=3.14"]\n',
        encoding="utf-8",
    )
    (tmp_path / "requirements.txt").write_text("# comment\npydantic>=2.0\n", encoding="utf-8")

    fp1, specs1, meta1 = compute_dependency_fingerprint(tmp_path)
    assert len(fp1) == 64
    assert specs1 == ["httpx>=0.27", "pytest-mock>=3.14", "pydantic>=2.0"]
    assert meta1 == ("demo-app", "1.2.3")

    expected_tag = f"diffguard-env:{fp1[:12]}"

    # Cache hit skips build
    hit_client = MagicMock()
    hit_client.images.get.return_value = MagicMock()
    assert (
        ensure_repo_sandbox_image(tmp_path, "diffguard-sandbox:latest", hit_client) == expected_tag
    )
    hit_client.images.build.assert_not_called()

    # Cache miss builds image
    miss_client = MagicMock()
    miss_client.images.get.side_effect = KeyError("not found")
    assert (
        ensure_repo_sandbox_image(tmp_path, "diffguard-sandbox:latest", miss_client) == expected_tag
    )
    miss_client.images.build.assert_called_once()
    assert miss_client.images.build.call_args.kwargs["tag"] == expected_tag

    # Build failure falls back gracefully to base image
    fail_client = MagicMock()
    fail_client.images.get.side_effect = KeyError("not found")
    fail_client.images.build.side_effect = RuntimeError("network offline")
    assert (
        ensure_repo_sandbox_image(tmp_path, "diffguard-sandbox:latest", fail_client)
        == "diffguard-sandbox:latest"
    )


def test_root_package_src_dir_pythonpath_and_requirements_filtering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import subprocess

    from diffguard.sandbox import compute_dependency_fingerprint

    # Root-level package `httpx/` containing `__init__.py` must NOT be added directly to PYTHONPATH
    (tmp_path / "httpx").mkdir()
    (tmp_path / "httpx" / "__init__.py").write_text("VALUE = 42\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_pkg.py").write_text(
        "import httpx\ndef test_val():\n    assert httpx.VALUE == 42\n",
        encoding="utf-8",
    )

    captured_pythonpaths: list[str] = []
    orig_popen = subprocess.Popen

    def _spy_popen(*args: object, **kwargs: object) -> subprocess.Popen[str]:
        env = kwargs.get("env")
        if isinstance(env, dict) and "PYTHONPATH" in env:
            captured_pythonpaths.append(env["PYTHONPATH"])
        return orig_popen(*args, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(subprocess, "Popen", _spy_popen)
    cfg = DiffGuardConfig(sandbox_mode="local", src_dir="httpx")
    with LocalSandboxRunner(tmp_path, cfg) as sandbox:
        out = sandbox.run_pytest(tests=["tests/test_pkg.py"])
    assert out.result.exit_code == 0
    assert captured_pythonpaths
    pp_entries = captured_pythonpaths[0].split(os.pathsep)
    assert not any(entry.replace("\\", "/").endswith("/httpx") for entry in pp_entries)

    # Requirements filtering skips editable/local lines and dev-only docs tools like mkdocs
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo-pkg"\nversion = "0.1.0"\n'
        'dependencies = ["anyio"]\n\n'
        "[project.optional-dependencies]\n"
        'http2 = ["h2>=3,<5"]\n'
        'docs = ["mkdocs>=1.6"]\n'
        'all = ["demo-pkg[http2]"]\n',
        encoding="utf-8",
    )
    (tmp_path / "requirements.txt").write_text(
        "-e .\n"
        ".\n"
        "anyio==4.4.0\n"
        "mkdocs==1.6.0\n"
        "mkautodoc==0.2.0\n"
        "mkdocs-material>=9.5\n"
        "httpcore>=1.0.0 # core dep\n",
        encoding="utf-8",
    )
    _, specs, _ = compute_dependency_fingerprint(tmp_path)
    assert specs == ["anyio", "h2>=3,<5", "anyio==4.4.0", "httpcore>=1.0.0"]


def test_build_pytest_args_large_test_list_uses_python_wrapper(tmp_path: Path) -> None:
    from diffguard.sandbox.runner import _build_pytest_args, _build_pytest_cmd

    tf = tmp_path / "targets.txt"
    many_tests = [f"tests/test_mod.py::test_case_{i}" for i in range(210)]
    args, used_tf = _build_pytest_args(
        workspace=tmp_path,
        junit_path="junit.xml",
        tests=many_tests,
        collect_coverage=False,
        cov_target="src",
        fail_fast=False,
        extra_pytest_args=None,
        targets_file=tf,
    )
    assert used_tf is True
    assert not any(a.startswith("@") for a in args)
    assert len(tf.read_text(encoding="utf-8").splitlines()) == 210
    cmd = _build_pytest_cmd("python", args, targets_file_arg=str(tf))
    assert cmd[:2] == ["python", "-c"]
    assert cmd[3] == str(tf)


def test_sandbox_pytest_args_filters_network_marker(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_net.py").write_text(
        "import pytest\n\n"
        "@pytest.mark.network\n"
        "def test_live():\n"
        "    raise AssertionError('should be skipped')\n\n"
        "def test_offline():\n"
        "    assert True\n",
        encoding="utf-8",
    )
    cfg = DiffGuardConfig(sandbox_mode="local", sandbox_pytest_args=["-m", "not network"])
    with LocalSandboxRunner(tmp_path, cfg) as sandbox:
        out = sandbox.run_pytest(tests=["tests/test_net.py"])
    assert out.result.exit_code == 0
    assert out.result.passed_count == 1


def test_audit_ro_blocks_writes_and_side_channel_survives_except_swallow(tmp_path: Path) -> None:
    import subprocess

    from diffguard.models.mutation import MutantStatus
    from diffguard.mutation import BoundaryCompareSwap, MutantGenerator, MutantRunner

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    victim = repo / "victim.txt"
    victim.write_text("safe", encoding="utf-8")
    (repo / "src" / "mod.py").write_text(
        "def f(x: int) -> int:\n    return 1 if x > 0 else 0\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_audit.py").write_text(
        "import os, sqlite3, subprocess, sys\n"
        "from pathlib import Path\n"
        "from src.mod import f\n\n"
        "def test_swallowed_write():\n"
        "    assert f(1) == 1\n"
        "    try:\n"
        f"        Path({str(victim)!r}).write_text('pwned', encoding='utf-8')\n"
        "    except Exception:\n"
        "        pass\n"
        "    try:\n"
        f"        os.remove({str(victim)!r})\n"
        "    except Exception:\n"
        "        pass\n"
        "    try:\n"
        f"        os.rename({str(victim)!r}, {str(repo / 'moved.txt')!r})\n"
        "    except Exception:\n"
        "        pass\n"
        "    try:\n"
        f"        sqlite3.connect({str(repo / 'db.sqlite')!r})\n"
        "    except Exception:\n"
        "        pass\n"
        "    # Read-only git and python child are allowed\n"
        "    assert subprocess.run([sys.executable, '-c', 'pass']).returncode == 0\n"
        "    assert subprocess.run(['git', 'status', '--short']).returncode == 0\n",
        encoding="utf-8",
    )

    muts, _ = MutantGenerator(operators=(BoundaryCompareSwap(),)).generate_for_source(
        (repo / "src" / "mod.py").read_text(encoding="utf-8"),
        "src/mod.py",
        [2],
    )
    cfg = DiffGuardConfig(sandbox_mode="local", sandbox_policy="audit-ro", mutation_workers=1)
    with LocalSandboxRunner(repo, cfg) as sandbox:
        summary = MutantRunner(cfg).run(
            muts, sandbox, selected_tests=["tests/test_audit.py::test_swallowed_write"]
        )
    assert victim.read_text(encoding="utf-8") == "safe"
    assert not (repo / "db.sqlite").exists()
    assert summary.unsafe_local == 1
    assert summary.killed == 0
    assert summary.survived == 0
    assert summary.covered_mutation_score is None
    assert MutantStatus.UNSAFE_LOCAL.value == "unsafe_local"


def test_audit_ro_blocks_non_whitelisted_subprocess(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "mod.py").write_text("def f() -> int:\n    return 1\n", encoding="utf-8")
    (repo / "tests" / "test_sub.py").write_text(
        "import subprocess\n"
        "from src.mod import f\n\n"
        "def test_bad_cmd():\n"
        "    assert f() == 1\n"
        "    try:\n"
        "        subprocess.run(['cmd', '/c', 'echo', 'nope'])\n"
        "    except PermissionError:\n"
        "        return\n"
        "    raise AssertionError('expected audit-ro block')\n",
        encoding="utf-8",
    )
    cfg = DiffGuardConfig(sandbox_mode="local", sandbox_policy="audit-ro")
    with LocalSandboxRunner(repo, cfg) as sandbox:
        out = sandbox.run_pytest(
            tests=["tests/test_sub.py::test_bad_cmd"],
            file_overrides={"src/mod.py": "def f() -> int:\n    return 1\n"},
        )
    assert any(v.get("event") == "subprocess.Popen" for v in out.audit_violations)


def test_plugin_safe_pytest_args_with_addopts_cov_and_cache_fixture(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (repo_calc := tmp_path / "src" / "calc.py").write_text(
        "def inc(x: int) -> int:\n    return x + 1\n", encoding="utf-8"
    )
    assert repo_calc.is_file()
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\naddopts = "--cov=src"\n',
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_cache.py").write_text(
        "from src.calc import inc\n\n"
        "def test_with_cache(cache):\n"
        "    cache.set('k', inc(1))\n"
        "    assert cache.get('k', None) == 2\n",
        encoding="utf-8",
    )
    cfg = DiffGuardConfig(sandbox_mode="local", src_dir="src")
    with LocalSandboxRunner(tmp_path, cfg) as sandbox:
        out = sandbox.run_pytest(
            tests=["tests/test_cache.py::test_with_cache"],
            file_overrides={"src/calc.py": "def inc(x: int) -> int:\n    return x + 1\n"},
            collect_coverage=False,
        )
    assert out.result.exit_code == 0
    assert out.result.passed_count == 1
