"""Unit tests for local sandbox runner, async tree-kill, JUnit parsers, and coverage."""

import os
import subprocess
import time
from pathlib import Path

import pytest

from diffguard.config import DiffGuardConfig
from diffguard.models.diff import ChangeType, FileDiff
from diffguard.sandbox import (
    LocalSandboxRunner,
    compute_incremental_coverage,
    parse_junit_xml,
    parse_pytest_stdout_fallback,
)


def _pid_is_alive(pid: int) -> bool:
    if os.name == "nt":
        proc = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
        )
        return str(pid) in proc.stdout
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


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

    cfg = DiffGuardConfig(src_dir="src")
    with LocalSandboxRunner(tmp_path, cfg) as sandbox:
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

        override_out = sandbox.run_pytest(
            file_overrides={"src/billing.py": "def fee(amount: int) -> int:\n    return 999\n"},
            fail_fast=True,
        )
        assert override_out.result.exit_code != 0
        assert "return 10" in (tmp_path / "src" / "billing.py").read_text(encoding="utf-8")


def test_workspace_pool_reuses_workers_without_full_recopy_and_isolates_overlays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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

    cfg = DiffGuardConfig(mutation_workers=2)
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
                out = sandbox.run_pytest(tests=["tests/test_calc.py"])
                assert out.result.exit_code == 0

        assert copy_calls <= 2
        assert sandbox._artifact_dir is not None
        for worker_dir in (sandbox._artifact_dir / "pool").glob("worker_*"):
            assert not (worker_dir / "repo" / "tests" / "test_ephemeral.py").exists()
            assert "x * 2" in (worker_dir / "repo" / "src" / "calc.py").read_text(encoding="utf-8")


def test_root_package_src_dir_pythonpath(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
    cfg = DiffGuardConfig(src_dir="httpx")
    with LocalSandboxRunner(tmp_path, cfg) as sandbox:
        out = sandbox.run_pytest(tests=["tests/test_pkg.py"])
    assert out.result.exit_code == 0
    assert captured_pythonpaths
    pp_entries = captured_pythonpaths[0].split(os.pathsep)
    assert not any(entry.replace("\\", "/").endswith("/httpx") for entry in pp_entries)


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
    cfg = DiffGuardConfig(sandbox_pytest_args=["-m", "not network"])
    with LocalSandboxRunner(tmp_path, cfg) as sandbox:
        out = sandbox.run_pytest(tests=["tests/test_net.py"])
    assert out.result.exit_code == 0
    assert out.result.passed_count == 1


def test_audit_ro_blocks_writes_and_side_channel_survives_except_swallow(tmp_path: Path) -> None:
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
        "    assert subprocess.run([sys.executable, '-c', 'pass']).returncode == 0\n"
        "    assert subprocess.run(['git', 'status', '--short']).returncode == 0\n",
        encoding="utf-8",
    )

    muts, _ = MutantGenerator(operators=(BoundaryCompareSwap(),)).generate_for_source(
        (repo / "src" / "mod.py").read_text(encoding="utf-8"),
        "src/mod.py",
        [2],
    )
    cfg = DiffGuardConfig(sandbox_policy="audit-ro", mutation_workers=1)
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
    cfg = DiffGuardConfig(sandbox_policy="audit-ro")
    with LocalSandboxRunner(repo, cfg) as sandbox:
        out = sandbox.run_pytest(
            tests=["tests/test_sub.py::test_bad_cmd"],
            file_overrides={"src/mod.py": "def f() -> int:\n    return 1\n"},
        )
    assert any(v.get("event") == "subprocess.Popen" for v in out.audit_violations)


def test_plugin_safe_pytest_args_with_addopts_cov_and_cache_fixture(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "calc.py").write_text(
        "def inc(x: int) -> int:\n    return x + 1\n", encoding="utf-8"
    )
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
    cfg = DiffGuardConfig(src_dir="src")
    with LocalSandboxRunner(tmp_path, cfg) as sandbox:
        out = sandbox.run_pytest(
            tests=["tests/test_cache.py::test_with_cache"],
            file_overrides={"src/calc.py": "def inc(x: int) -> int:\n    return x + 1\n"},
            collect_coverage=False,
        )
    assert out.result.exit_code == 0
    assert out.result.passed_count == 1


@pytest.mark.asyncio
async def test_run_pytest_async_timeout_kills_process_tree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    pid_file = tmp_path / "async_grandchild.pid"
    (repo / "tests" / "test_hang.py").write_text(
        "import subprocess, sys, time\n"
        "from pathlib import Path\n\n"
        "def test_spawn_and_hang():\n"
        f"    pid_path = Path({str(pid_file)!r})\n"
        "    code = (\n"
        "        'import os, sys, time; from pathlib import Path; '\n"
        "        'Path(sys.argv[1]).write_text(str(os.getpid()), encoding=\"utf-8\"); '\n"
        "        'time.sleep(30)'\n"
        "    )\n"
        "    proc = subprocess.Popen([sys.executable, '-c', code, str(pid_path)])\n"
        "    for _ in range(50):\n"
        "        if pid_path.is_file():\n"
        "            break\n"
        "        time.sleep(0.05)\n"
        "    proc.wait()\n",
        encoding="utf-8",
    )
    cfg = DiffGuardConfig(sandbox_timeout_sec=2)
    with LocalSandboxRunner(repo, cfg) as sandbox:
        out = await sandbox.run_pytest_async(
            tests=["tests/test_hang.py::test_spawn_and_hang"], timeout_sec=2
        )
    assert out.result.timed_out is True
    assert out.result.exit_code == 124
    assert pid_file.is_file()
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and _pid_is_alive(grandchild_pid):
        time.sleep(0.1)
    assert not _pid_is_alive(grandchild_pid)


def test_build_pytest_args_fail_fast_uses_tb_no_and_preserves_junit_killing_test(
    tmp_path: Path,
) -> None:
    from diffguard.sandbox.runner import _build_pytest_args

    args, _ = _build_pytest_args(
        workspace=tmp_path,
        junit_path=str(tmp_path / "junit.xml"),
        tests=["tests/test_x.py"],
        collect_coverage=False,
        cov_target="src",
        fail_fast=True,
        extra_pytest_args=None,
    )
    assert "-x" in args
    assert "--tb=no" in args
    assert "-q" in args

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_fail.py").write_text(
        "def test_first_fail():\n    assert 1 == 2\n\ndef test_second_skip():\n    assert 3 == 4\n",
        encoding="utf-8",
    )
    with LocalSandboxRunner(tmp_path, DiffGuardConfig()) as sandbox:
        out = sandbox.run_pytest(tests=["tests/test_fail.py"], fail_fast=True)
    assert out.result.exit_code == 1
    assert out.raw_failures
    assert out.raw_failures[0]["test_name"].endswith("test_first_fail")


def test_build_pytest_args_cov_fail_under_zero_and_cov_context_toggle(tmp_path: Path) -> None:
    from diffguard.sandbox.runner import _build_pytest_args

    args_ctx, _ = _build_pytest_args(
        workspace=tmp_path,
        junit_path=str(tmp_path / "junit.xml"),
        tests=["tests/test_a.py"],
        collect_coverage=True,
        cov_target="src",
        cov_context=True,
        fail_fast=False,
        extra_pytest_args=None,
    )
    assert "--cov-context=test" in args_ctx
    assert "--cov-fail-under=0" in args_ctx

    args_no_ctx, _ = _build_pytest_args(
        workspace=tmp_path,
        junit_path=str(tmp_path / "junit.xml"),
        tests=["tests/test_a.py"],
        collect_coverage=True,
        cov_target="src",
        cov_context=False,
        fail_fast=False,
        extra_pytest_args=None,
    )
    assert "--cov-context=test" not in args_no_ctx
    assert "--cov-fail-under=0" in args_no_ctx

    args_explicit, _ = _build_pytest_args(
        workspace=tmp_path,
        junit_path=str(tmp_path / "junit.xml"),
        tests=["tests/test_a.py"],
        collect_coverage=True,
        cov_target="src",
        cov_context=True,
        fail_fast=False,
        extra_pytest_args=["--cov-fail-under=85"],
    )
    assert "--cov-fail-under=0" not in args_explicit
    assert "--cov-fail-under=85" in args_explicit

    # Partial run against repo with pyproject.toml fail_under = 100 must still exit 0
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "pyproject.toml").write_text(
        "[tool.coverage.report]\nfail_under = 100\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "pkg.py").write_text(
        "def covered() -> int:\n    return 1\n\ndef uncovered() -> int:\n    return 2\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_pkg.py").write_text(
        "from src.pkg import covered\ndef test_covered():\n    assert covered() == 1\n",
        encoding="utf-8",
    )
    with LocalSandboxRunner(tmp_path, DiffGuardConfig(src_dir="src")) as sandbox:
        out = sandbox.run_pytest(
            tests=["tests/test_pkg.py"],
            collect_coverage=True,
            cov_target="src",
            cov_context=False,
        )
    assert out.result.exit_code == 0
    assert out.result.passed_count == 1
    assert out.coverage_data_path is not None


def test_local_sandbox_falls_back_to_repo_diffguard_tmp_on_mkdtemp_permission_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tempfile

    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "pkg.py").write_text("def val() -> int:\n    return 42\n", encoding="utf-8")
    (tmp_path / "tests" / "test_pkg.py").write_text(
        "from src.pkg import val\ndef test_val():\n    assert val() == 42\n",
        encoding="utf-8",
    )

    def _deny_mkdtemp(*args: object, **kwargs: object) -> str:
        raise PermissionError("temp dir denied")

    monkeypatch.setattr(tempfile, "mkdtemp", _deny_mkdtemp)

    fallback_root = tmp_path / ".diffguard" / "tmp"
    with LocalSandboxRunner(tmp_path, DiffGuardConfig(src_dir="src")) as sandbox:
        assert sandbox._artifact_dir is not None
        assert sandbox._artifact_dir.parent == fallback_root
        assert sandbox._artifact_dir.is_dir()
        artifact_dir = sandbox._artifact_dir
        out = sandbox.run_pytest(tests=["tests/test_pkg.py"])
        assert out.result.exit_code == 0
        assert out.result.passed_count == 1

    assert not artifact_dir.exists()


def test_local_sandbox_falls_back_to_repo_diffguard_tmp_when_gettempdir_inside_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tempfile

    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "pkg.py").write_text("def val() -> int:\n    return 7\n", encoding="utf-8")
    (tmp_path / "tests" / "test_pkg.py").write_text(
        "from src.pkg import val\ndef test_val():\n    assert val() == 7\n",
        encoding="utf-8",
    )

    mkdtemp_called = False

    def _fail_if_mkdtemp_called(*args: object, **kwargs: object) -> str:
        nonlocal mkdtemp_called
        mkdtemp_called = True
        raise AssertionError("tempfile.mkdtemp must not be called when gettempdir is inside repo")

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(tempfile, "mkdtemp", _fail_if_mkdtemp_called)

    fallback_root = tmp_path / ".diffguard" / "tmp"
    with LocalSandboxRunner(tmp_path, DiffGuardConfig(src_dir="src")) as sandbox:
        assert sandbox._artifact_dir is not None
        assert sandbox._artifact_dir.parent == fallback_root
        assert sandbox._artifact_dir.is_dir()
        artifact_dir = sandbox._artifact_dir
        out = sandbox.run_pytest(tests=["tests/test_pkg.py"])
        assert out.result.exit_code == 0
        assert out.result.passed_count == 1

    assert mkdtemp_called is False
    assert not artifact_dir.exists()


def test_compute_incremental_coverage_branchless_returns_none(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "pure.py").write_text(
        "def is_pos(x: int) -> bool:\n    return x > 0\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_pure.py").write_text(
        "from src.pure import is_pos\ndef test_is_pos():\n    assert is_pos(1) is True\n",
        encoding="utf-8",
    )

    cfg = DiffGuardConfig(src_dir="src")
    with LocalSandboxRunner(tmp_path, cfg) as sandbox:
        out = sandbox.run_pytest(collect_coverage=True, cov_target="src")
        assert out.result.exit_code == 0
        assert out.coverage_data_path is not None

        diffs = [
            FileDiff(
                file_path="src/pure.py",
                change_type=ChangeType.MODIFIED,
                added_lines=[2],
            )
        ]
        cov_res = compute_incremental_coverage(out.coverage_data_path, tmp_path, diffs)
        assert cov_res.line_coverage == 1.0
        assert cov_res.branch_coverage is None
