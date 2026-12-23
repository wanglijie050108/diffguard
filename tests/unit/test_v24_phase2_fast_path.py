"""Unit tests for DiffGuard v2.4 Phase 2 fast path, warm worker, sys.monitoring & Schemata."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from diffguard.impact.call_graph import CallGraphEngine, clear_call_graph_mem_cache
from diffguard.mcp.server import DiffGuardMCPServer
from diffguard.mutation.generator import MutantGenerator
from diffguard.mutation.schemata import build_schemata_plan
from diffguard.sandbox.warm_worker import WarmWorkerPool


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _init_repo(repo: Path, files: dict[str, str]) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(repo, "init")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")


def _pid_alive(pid: int) -> bool:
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


def test_schemata_line_map_aligns_baseline_and_post_function_lines(tmp_path: Path) -> None:
    """Line map must translate shifted Schemata baseline lines back to exact original lines."""
    src_file = tmp_path / "src" / "calc.py"
    src_file.parent.mkdir(parents=True, exist_ok=True)
    orig = (
        "def alpha(x: int) -> int:\n"
        '    """Docstring."""\n'
        "    if x > 0:\n"
        "        return x + 1\n"
        "    return 0\n"
        "\n"
        "def beta(y: int) -> int:\n"
        "    return y * 2\n"
    )
    src_file.write_text(orig, encoding="utf-8")
    gen = MutantGenerator(include_v15=True)
    mutants, _ = gen.generate_for_source(orig, "src/calc.py", [3, 4])
    assert mutants

    plan = build_schemata_plan(tmp_path, mutants)
    abs_str = str(src_file.resolve())
    assert abs_str in plan.file_overrides
    lmap = plan.line_maps_by_abs[abs_str]
    schemata_lines = plan.file_overrides[abs_str].splitlines()

    # Every mapped baseline line must point to the exact same text as the original source line
    # (ignoring the +4 indentation inside the `if _dg_mut_state.current == 0:` branch).
    orig_lines = orig.splitlines()
    for s_ln, o_ln in lmap.items():
        assert schemata_lines[s_ln - 1].strip() == orig_lines[o_ln - 1].strip()

    # Line 8 (`return y * 2`) after the mutated function must remain mapped accurately.
    assert 8 in lmap.values()


@pytest.mark.asyncio
async def test_warm_worker_single_use_pid_changes_no_leak_and_close_cleanup(
    tmp_path: Path,
) -> None:
    """Each warm worker executes exactly 1 task, exits immediately, and close() kills idle."""
    if not hasattr(sys, "monitoring"):
        pytest.skip("PEP 669 sys.monitoring requires Python >= 3.12")
    pool = WarmWorkerPool()
    test_file = tmp_path / "test_one.py"
    test_file.write_text(
        "import sys\n"
        "def test_no_leak():\n"
        "    assert '_dg_leak_marker' not in sys.modules\n"
        "    sys.modules['_dg_leak_marker'] = object()\n",
        encoding="utf-8",
    )
    payload = {
        "cwd": str(tmp_path),
        "pythonpath": [str(tmp_path)],
        "run_tmp": str(tmp_path / "rt"),
        "pytest_args": ["-q", "-o", f"cache_dir={tmp_path / 'pc'}", "test_one.py::test_no_leak"],
        "file_overrides": {},
        "target_lines_by_file": {},
        "line_maps_by_file": {},
        "exec_changed_by_file": {},
        "mutant_meta": [],
        "batch_budget_sec": None,
    }
    try:
        pool.prewarm(sys.executable)
        r1, t1 = await pool.execute_task(sys.executable, payload, timeout_sec=10.0, replenish=True)
        r2, t2 = await pool.execute_task(sys.executable, payload, timeout_sec=10.0, replenish=True)
        assert not t1 and r1 is not None and r1["baseline_passed"] is True
        assert not t2 and r2 is not None and r2["baseline_passed"] is True
        assert r1["pid"] != r2["pid"]

        # Let replacement worker spawn, then close pool and confirm zero leftover idle process.
        time.sleep(0.25)
        idle_pid = pool._slot.proc.pid if pool._slot is not None else None
        pool.close()
        if idle_pid is not None:
            for _ in range(20):
                if not _pid_alive(idle_pid):
                    break
                time.sleep(0.05)
            assert not _pid_alive(idle_pid)
    finally:
        pool.close()


@pytest.mark.asyncio
async def test_fast_path_bypasses_call_graph_reports_honest_partial_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FAST_ADDED_NODEIDS skips CallGraph cold build and marks unrun tests as PARTIAL."""
    if not hasattr(sys, "monitoring"):
        pytest.skip("PEP 669 sys.monitoring requires Python >= 3.12")
    clear_call_graph_mem_cache()
    base = {
        "src/app.py": "def classify(x: int) -> int:\n    return 0\n",
        "tests/test_app.py": (
            "from app import classify\n\ndef test_existing_unmodified() -> None:\n    assert True\n"
        ),
    }
    _init_repo(tmp_path, base)
    (tmp_path / "src" / "app.py").write_text(
        "def classify(x: int) -> int:\n    if x > 10:\n        return 1\n    return 0\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_app.py").write_text(
        base["tests/test_app.py"]
        + "\ndef test_new_boundaries() -> None:\n"
        + "    assert classify(11) == 1\n"
        + "    assert classify(10) == 0\n",
        encoding="utf-8",
    )

    cg_builds = 0
    orig_load_or_build = CallGraphEngine.load_or_build

    def _spy_cg(*args: object, **kwargs: object) -> CallGraphEngine:
        nonlocal cg_builds
        cg_builds += 1
        return orig_load_or_build(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(CallGraphEngine, "load_or_build", _spy_cg)

    pool = WarmWorkerPool()
    server = DiffGuardMCPServer(default_repo_path=tmp_path, warm_pool=pool)
    try:
        res = await server.call_tool_async(
            "diffguard_check_diff", {"repo_path": str(tmp_path), "working_tree": True}
        )
    finally:
        server.close()

    assert cg_builds == 0
    assert res["execution_scope"] == "FAST_ADDED_NODEIDS"
    assert res["unrun_scope_note"]
    assert res["verdict"] == "PARTIAL"
    assert any("PARTIAL_FAST_NODEID_SCOPE" in r for r in res["summary_reasons"])
    assert res["incremental_line_coverage"] == 1.0
    assert res["incremental_branch_coverage"] is None
    assert res["cached_killed_total"] == 0
    assert res["mutation"]["survived"] == 0
    assert res["mutation"]["killed"] >= 1


@pytest.mark.asyncio
async def test_schemata_matches_disabled_path_across_killed_survived_nocov_and_same_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Schemata and DIFFGUARD_DISABLE_SCHEMATA=1 must match 100% on all outcome categories."""
    if not hasattr(sys, "monitoring"):
        pytest.skip("PEP 669 sys.monitoring requires Python >= 3.12")
    base = {
        "src/app.py": "def flags(x: int, hit: bool):\n    return (False, False)\n",
        "tests/test_app.py": "from app import flags\n\ndef test_old():\n    assert True\n",
    }
    diff_src = (
        "def flags(x: int, hit: bool):\n"
        "    if hit:\n"
        "        return (x > 0, x > 0)\n"
        "    return (True, False)\n"
    )
    new_test = (
        "from app import flags\n\n"
        "def test_old():\n"
        "    assert True\n\n"
        "def test_partial_flags():\n"
        "    assert flags(0, True)[0] is False\n"
    )
    _init_repo(tmp_path, base)
    (tmp_path / "src" / "app.py").write_text(diff_src, encoding="utf-8")
    (tmp_path / "tests" / "test_app.py").write_text(new_test, encoding="utf-8")

    pool = WarmWorkerPool()
    try:
        monkeypatch.delenv("DIFFGUARD_DISABLE_SCHEMATA", raising=False)
        srv_on = DiffGuardMCPServer(default_repo_path=tmp_path, warm_pool=pool)
        res_on = await srv_on.call_tool_async(
            "diffguard_check_diff", {"repo_path": str(tmp_path), "working_tree": True}
        )
        monkeypatch.setenv("DIFFGUARD_DISABLE_SCHEMATA", "1")
        srv_off = DiffGuardMCPServer(default_repo_path=tmp_path, warm_pool=pool)
        res_off = await srv_off.call_tool_async(
            "diffguard_check_diff", {"repo_path": str(tmp_path), "working_tree": True}
        )
    finally:
        pool.close()

    assert res_on["incremental_line_coverage"] == res_off["incremental_line_coverage"]
    assert res_on["uncovered_lines_by_file"] == res_off["uncovered_lines_by_file"]
    assert res_on["incremental_branch_coverage"] is None
    for key in ("killed", "survived", "no_coverage", "hook_missed", "invalid"):
        assert res_on["mutation"][key] == res_off["mutation"][key]
    assert res_on["mutation"]["killed"] >= 1
    assert res_on["mutation"]["survived"] >= 1
    assert res_on["mutation"]["no_coverage"] >= 1


def test_schemata_red_lines_static_filters(tmp_path: Path) -> None:
    """Static filters must reject import-time, local-binding change, and inspect.getsource."""
    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)

    # 1. is_import_time=True rejected
    imp_src = "THRESHOLD = 10\n"
    imp_file = src_dir / "imp.py"
    imp_file.write_text(imp_src, encoding="utf-8")
    gen = MutantGenerator(include_v15=True)
    imp_muts, _ = gen.generate_for_source(imp_src, "src/imp.py", [1])
    assert imp_muts and all(gm.is_import_time for gm in imp_muts)
    imp_plan = build_schemata_plan(tmp_path, imp_muts)
    assert not imp_plan.entries
    assert all(imp_plan.fallback_reasons[gm.mutant.mutant_id] == "import_time" for gm in imp_muts)

    # 2. inspect.getsource in test file rejects entire plan
    ok_src = "def check(x: int) -> bool:\n    return x > 0\n"
    ok_file = src_dir / "ok.py"
    ok_file.write_text(ok_src, encoding="utf-8")
    ok_muts, _ = gen.generate_for_source(ok_src, "src/ok.py", [2])
    sens_test = tests_dir / "test_ok.py"
    sens_test.write_text(
        "import inspect\n"
        "from ok import check\n"
        "def test_s():\n"
        "    assert inspect.getsource(check)\n",
        encoding="utf-8",
    )
    sens_plan = build_schemata_plan(tmp_path, ok_muts, test_files=["tests/test_ok.py"])
    assert not sens_plan.entries
    assert all(
        sens_plan.fallback_reasons[gm.mutant.mutant_id] == "source_sensitive_test" for gm in ok_muts
    )

    # 3. Scope / local binding change rejected
    orig_gm = ok_muts[0]
    from diffguard.mutation.generator import GeneratedMutant

    bad_scope_gm = GeneratedMutant(
        mutant=orig_gm.mutant.model_copy(update={"mutant_id": "bad_scope"}),
        mutated_source="def check(x: int) -> bool:\n    extra_local = 1\n    return x > 0\n",
        is_import_time=False,
    )
    scope_plan = build_schemata_plan(tmp_path, [bad_scope_gm])
    assert not scope_plan.entries
    assert scope_plan.fallback_reasons["bad_scope"] == "scope_or_generator_change"

    # 4. DIFFGUARD_DISABLE_SCHEMATA=1 rejects all
    old_val = os.environ.get("DIFFGUARD_DISABLE_SCHEMATA")
    os.environ["DIFFGUARD_DISABLE_SCHEMATA"] = "1"
    try:
        dis_plan = build_schemata_plan(tmp_path, ok_muts)
        assert not dis_plan.entries
        assert len(dis_plan.fallback_mutants) == len(ok_muts)
    finally:
        if old_val is None:
            os.environ.pop("DIFFGUARD_DISABLE_SCHEMATA", None)
        else:
            os.environ["DIFFGUARD_DISABLE_SCHEMATA"] = old_val


@pytest.mark.asyncio
async def test_schemata_aborts_to_independent_process_on_session_fixture_and_timeout(
    tmp_path: Path,
) -> None:
    """User session fixture aborts Schemata cleanly; tight timeout truncates within budget."""
    if not hasattr(sys, "monitoring"):
        pytest.skip("PEP 669 sys.monitoring requires Python >= 3.12")
    base = {
        "src/app.py": "def is_pos(x: int) -> bool:\n    return False\n",
        "tests/test_app.py": (
            "import pytest\n"
            "from app import is_pos\n\n"
            "@pytest.fixture(scope='session')\n"
            "def sess_val() -> int:\n"
            "    return 0\n\n"
            "def test_old(sess_val: int) -> None:\n"
            "    assert sess_val == 0\n"
        ),
    }
    _init_repo(tmp_path, base)
    (tmp_path / "src" / "app.py").write_text(
        "def is_pos(x: int) -> bool:\n    return x > 0\n", encoding="utf-8"
    )
    (tmp_path / "tests" / "test_app.py").write_text(
        base["tests/test_app.py"]
        + "\ndef test_new(sess_val: int) -> None:\n"
        + "    assert is_pos(sess_val) is False\n",
        encoding="utf-8",
    )

    pool = WarmWorkerPool()
    try:
        server = DiffGuardMCPServer(default_repo_path=tmp_path, warm_pool=pool)
        res = await server.call_tool_async(
            "diffguard_check_diff", {"repo_path": str(tmp_path), "working_tree": True}
        )
        assert res["execution_scope"] == "FAST_ADDED_NODEIDS"
        assert res["mutation"]["killed"] == 2
        assert res["mutation"]["survived"] == 0

        # Tight deadline must still truncate cleanly without exceeding budget bounds.
        t0 = time.monotonic()
        tight = await server.call_tool_async(
            "diffguard_check_diff",
            {"repo_path": str(tmp_path), "working_tree": True, "time_budget_sec": 0.05},
        )
        assert (time.monotonic() - t0) < 3.0
        assert tight["truncated"] is True
        assert tight["gate_status"] == "PARTIAL"
    finally:
        pool.close()
