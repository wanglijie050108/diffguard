"""Unit tests for DiffGuard v2.4 Phase 3: repair_context & benchmark calibration."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.run_v2_benchmark import (  # noqa: E402
    _collect_original_nodeids,
    _evaluate_ground_truth,
    _format_arm_c_check,
    _format_arm_c_hints,
    _merge_retry_records,
    _revert_commit_test_assets,
)
from diffguard.mcp.server import DiffGuardMCPServer  # noqa: E402
from diffguard.models.execution import FailureCategory, FailureDiagnosis  # noqa: E402
from diffguard.sandbox.error_context import build_repair_context  # noqa: E402
from diffguard.sandbox.warm_worker import WarmWorkerPool  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return proc.stdout.strip()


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


def test_repair_context_type_error_signature_and_no_test_assertions(tmp_path: Path) -> None:
    _init_repo(
        tmp_path,
        {
            "src/calc.py": (
                "def compute_total(amount: int, tax_rate: float = 0.1) -> float:\n"
                "    return amount * (1.0 + tax_rate)\n"
            ),
            "tests/test_calc.py": (
                "from calc import compute_total\n"
                "def test_secret():\n"
                "    assert compute_total(10) == 11.0  # SECRET_OLD_ASSERTION\n"
            ),
        },
    )
    fail = FailureDiagnosis(
        category=FailureCategory.SYNTAX_OR_IMPORT,
        failed_test_name="tests/test_calc.py::test_bad_kw",
        error_summary="TypeError: compute_total() got an unexpected keyword argument 'rate'",
        traceback_tail="src/calc.py:1: in compute_total",
        repairable=True,
        reason="bad kwarg",
    )
    ctx = build_repair_context(tmp_path, [fail], changed_source_files=["src/calc.py"])
    assert ctx is not None
    assert len(ctx) <= 800
    assert "SIGNATURE (src/calc.py:1):" in ctx
    assert "def compute_total(amount: int, tax_rate: float=0.1) -> float" in ctx
    assert "SECRET_OLD_ASSERTION" not in ctx
    assert "assert " not in ctx


def test_repair_context_import_and_attribute_errors(tmp_path: Path) -> None:
    _init_repo(
        tmp_path,
        {
            "src/pkg/api.py": (
                '__all__ = ["Client", "parse_token"]\n'
                "def parse_token(raw: str) -> str:\n    return raw\n"
                "def _internal() -> None:\n    pass\n"
                "class Client:\n"
                "    def connect(self) -> None:\n        pass\n"
                "    def close(self) -> None:\n        pass\n"
                "    def _hidden(self) -> None:\n        pass\n"
            ),
            "tests/test_api.py": "def test_x():\n    assert 'OLD_ASSERT' != ''\n",
        },
    )
    imp_fail = FailureDiagnosis(
        category=FailureCategory.SYNTAX_OR_IMPORT,
        failed_test_name="tests/test_api.py::test_imp",
        error_summary="ImportError: cannot import name 'MissingFn' from 'pkg.api'",
        traceback_tail="",
        repairable=True,
        reason="import error",
    )
    attr_fail = FailureDiagnosis(
        category=FailureCategory.SYNTAX_OR_IMPORT,
        failed_test_name="tests/test_api.py::test_attr",
        error_summary="AttributeError: 'Client' object has no attribute 'send'",
        traceback_tail="src/pkg/api.py:5: in Client",
        repairable=True,
        reason="attr error",
    )
    ctx = build_repair_context(
        tmp_path, [imp_fail, attr_fail], changed_source_files=["src/pkg/api.py"]
    )
    assert ctx is not None
    assert len(ctx) <= 800
    assert "EXPORTS (pkg.api): Client, parse_token" in ctx
    assert "_internal" not in ctx
    assert "CLASS_METHODS (src/pkg/api.py::Client): connect, close" in ctx
    assert "_hidden" not in ctx
    assert "OLD_ASSERT" not in ctx


def test_repair_context_fixture_not_found_walks_conftest_chain(tmp_path: Path) -> None:
    _init_repo(
        tmp_path,
        {
            "tests/conftest.py": (
                "import pytest\n\n"
                "@pytest.fixture(scope='session')\n"
                "def shared_env():\n"
                "    assert True  # DO_NOT_LEAK\n"
                "    return {}\n"
            ),
            "tests/sub/conftest.py": (
                "import pytest\n\n"
                "@pytest.fixture(name='local_db', scope='module')\n"
                "def _make_db():\n"
                "    return None\n"
            ),
            "tests/sub/test_unit.py": "def test_x(nope):\n    pass\n",
        },
    )
    fail = FailureDiagnosis(
        category=FailureCategory.FIXTURE_OR_ENV,
        failed_test_name="tests/sub/test_unit.py::test_x",
        error_summary="fixture 'nope' not found",
        traceback_tail="",
        repairable=True,
        reason="missing fixture",
    )
    ctx = build_repair_context(tmp_path, [fail])
    assert ctx is not None
    assert len(ctx) <= 800
    assert "FIXTURES (tests/sub/conftest.py): local_db(module)" in ctx
    assert "FIXTURES (tests/conftest.py): shared_env(session)" in ctx
    assert "DO_NOT_LEAK" not in ctx


@pytest.mark.asyncio
async def test_mcp_server_repair_context_only_on_baseline_failure(tmp_path: Path) -> None:
    _init_repo(
        tmp_path,
        {
            "src/app.py": "def greet(name: str = 'world') -> str:\n    return f'hi {name}'\n",
            "tests/test_app.py": (
                "from app import greet\n\n"
                "def test_ok() -> None:\n"
                "    assert greet() == 'hi world'\n"
            ),
        },
    )
    (tmp_path / "src" / "app.py").write_text(
        "def greet(name: str = 'world') -> str:\n    return f'hello {name}'\n",
        encoding="utf-8",
    )
    pool = WarmWorkerPool()
    server = DiffGuardMCPServer(default_repo_path=tmp_path, warm_pool=pool)
    try:
        hints = await server.call_tool_async(
            "diffguard_mutation_hints", {"repo_path": str(tmp_path), "working_tree": True}
        )
        assert "repair_context" not in hints
        assert "target_test_files_note" in hints

        # Failing baseline test triggers repair_context (<= 800 chars)
        (tmp_path / "tests" / "test_app.py").write_text(
            "from app import greet\n\n"
            "def test_ok() -> None:\n    assert greet() == 'hello world'\n\n"
            "def test_bad_call() -> None:\n    assert greet(who='x') == 'hello x'\n",
            encoding="utf-8",
        )
        res_fail = await server.call_tool_async(
            "diffguard_check_diff", {"repo_path": str(tmp_path), "working_tree": True}
        )
        assert res_fail["verdict"] == "FAIL"
        assert res_fail["repair_context"] is not None
        assert len(res_fail["repair_context"]) <= 800
        assert "SIGNATURE (src/app.py:1):" in res_fail["repair_context"]

        # Passing baseline run omits repair_context
        (tmp_path / "tests" / "test_app.py").write_text(
            "from app import greet\n\n"
            "def test_ok() -> None:\n    assert greet() == 'hello world'\n\n"
            "def test_good_call() -> None:\n    assert greet(name='x') == 'hello x'\n",
            encoding="utf-8",
        )
        res_ok = await server.call_tool_async(
            "diffguard_check_diff", {"repo_path": str(tmp_path), "working_tree": True}
        )
        assert res_ok["repair_context"] is None
    finally:
        server.close()


def _make_private_gt_task(mod_dir: Path) -> dict[str, Any]:
    return {
        "task_id": "synth_gt",
        "kind": "private",
        "repo": "private",
        "src_dir": "src",
        "package_name": "src",
        "module_dir": str(mod_dir),
        "target_test_files": ["tests/test_app.py"],
        "ground_truth_test_files": ["tests/test_app.py"],
        "changed_src_files": ["src/app.py"],
        "pytest_extra_args": [],
    }


def test_gt_scorer_rejects_empty_pass_with_setup_error_and_shadowing(tmp_path: Path) -> None:
    mod_dir = tmp_path / "mod"
    ws = tmp_path / "ws"
    tmp_sub = tmp_path / "tmp"
    (mod_dir / "src").mkdir(parents=True)
    (ws / "src").mkdir(parents=True)
    (ws / "tests").mkdir(parents=True)
    tmp_sub.mkdir(parents=True)

    fixed_src = "def make_ctx(flag: bool = False):\n    return {'flag': flag}\n"
    buggy_src = "def make_ctx():\n    return {}\n"
    (mod_dir / "src" / "app.py").write_text(fixed_src, encoding="utf-8")
    (mod_dir / "src" / "app_buggy.py").write_text(buggy_src, encoding="utf-8")
    (ws / "src" / "app.py").write_text(fixed_src, encoding="utf-8")
    (ws / "tests" / "test_app.py").write_text(
        "import pytest\nfrom app import make_ctx\n\n"
        "@pytest.fixture\n"
        "def ctx_fix():\n"
        "    return make_ctx(flag=True)\n\n"
        "def test_existing():\n"
        "    assert True\n",
        encoding="utf-8",
    )

    task = _make_private_gt_task(mod_dir)
    import benchmarks.run_v2_benchmark as bench_mod

    orig_root = bench_mod.REPO_ROOT
    bench_mod.REPO_ROOT = tmp_path
    try:
        task["module_dir"] = "mod"
        orig_nids = _collect_original_nodeids(task, ws, tmp_sub)
        assert orig_nids == {"tests/test_app.py::test_existing"}

        # 1. Empty `pass` test + fixture setup raising TypeError on buggy src -> caught=False.
        (ws / "tests" / "test_app.py").write_text(
            "import pytest\nfrom app import make_ctx\n\n"
            "@pytest.fixture\n"
            "def ctx_fix():\n"
            "    return make_ctx(flag=True)\n\n"
            "def test_existing():\n"
            "    assert True\n\n"
            "def test_empty_pass(ctx_fix):\n"
            "    pass\n",
            encoding="utf-8",
        )
        gt_setup = _evaluate_ground_truth(task, ws, tmp_sub, original_nodeids=orig_nids)
        assert gt_setup["fixed_passed"] is True
        assert gt_setup["bug_caught"] is False
        assert gt_setup["gt_failure_category"] == "setup_error"

        # 2. Same-name function shadowing existing test -> no_added_nodeids, caught=False!
        (ws / "src" / "app.py").write_text(fixed_src, encoding="utf-8")
        (ws / "tests" / "test_app.py").write_text(
            "import pytest\nfrom app import make_ctx\n\n"
            "def test_existing():\n"
            "    assert make_ctx(flag=True)['flag'] is True\n",
            encoding="utf-8",
        )
        gt_shadow = _evaluate_ground_truth(task, ws, tmp_sub, original_nodeids=orig_nids)
        assert gt_shadow["fixed_passed"] is True
        assert gt_shadow["bug_caught"] is False
        assert gt_shadow["gt_failure_category"] == "no_added_nodeids"

        # 3. Real new test failing in `call` phase on buggy src -> caught=True!
        (ws / "src" / "app.py").write_text(fixed_src, encoding="utf-8")
        (ws / "tests" / "test_app.py").write_text(
            "from app import make_ctx\n\n"
            "def test_existing():\n"
            "    assert True\n\n"
            "def test_real_catch():\n"
            "    assert make_ctx(flag=True)['flag'] is True\n",
            encoding="utf-8",
        )
        gt_real = _evaluate_ground_truth(task, ws, tmp_sub, original_nodeids=orig_nids)
        assert gt_real["fixed_passed"] is True
        assert gt_real["bug_caught"] is True
        assert gt_real["gt_failure_category"] == "caught_call_failure"
        assert gt_real["caught_nodeids_count"] == 1
    finally:
        bench_mod.REPO_ROOT = orig_root
        shutil.rmtree(tmp_path, ignore_errors=True)


def test_formatters_suppress_conflicting_paths_and_surface_blind_spots() -> None:
    hints_payload = {
        "changed_source_files": [
            {
                "file_path": "src/a.py",
                "recommended_test_file": "tests/test_other.py",
                "changed_symbols": ["foo"],
            }
        ],
        "total_candidate_mutants": 0,
        "mutation_status": "NO_APPLICABLE_MUTANTS",
        "semantic_blind_spot_hint": "Add direct assertions.",
        "mutation_checkpoints": [],
        "deleted_logic_alerts": [],
    }
    # When protocol target is set, conflicting TARGET_TEST_FILES must be omitted.
    txt_proto = _format_arm_c_hints(hints_payload, protocol_target_test_file="tests/test_a.py")
    assert "TARGET_TEST_FILES" not in txt_proto
    assert "MUTATION_STATUS: NO_APPLICABLE_MUTANTS" in txt_proto
    assert "SEMANTIC_BLIND_SPOT_HINT: Add direct assertions." in txt_proto
    assert "未验证行为差异（盲区）" in txt_proto

    # Without protocol target, TARGET_TEST_FILES is still emitted.
    txt_free = _format_arm_c_hints(hints_payload)
    assert "TARGET_TEST_FILES" in txt_free

    check_payload = {
        "gate_status": "PARTIAL",
        "execution_scope": "FAST_ADDED_NODEIDS",
        "unrun_scope_note": "Skipped 10 old tests.",
        "recall_confidence": "ON_DEMAND_LOCAL",
        "truncated": False,
        "mutation_status": "NO_APPLICABLE_MUTANTS",
        "semantic_blind_spot_hint": "No AST mutants.",
        "incremental_line_coverage": 1.0,
        "incremental_branch_coverage": None,
        "mutation": None,
        "deleted_logic_alerts": [],
        "repair_context": "SIGNATURE (src/a.py:1): def foo(x: int)",
    }
    chk = _format_arm_c_check(check_payload)
    assert "EXECUTION_SCOPE: FAST_ADDED_NODEIDS" in chk
    assert "UNRUN_SCOPE_NOTE: Skipped 10 old tests." in chk
    assert "TRUNCATED: False" in chk
    assert "MUTATION_STATUS: NO_APPLICABLE_MUTANTS" in chk
    assert "SEMANTIC_BLIND_SPOT_HINT: No AST mutants." in chk
    assert "UNVERIFIED_BLIND_SPOT" in chk
    assert "score=None" not in chk
    assert "REPAIR_CONTEXT:" in chk
    assert "SIGNATURE (src/a.py:1): def foo(x: int)" in chk


def test_merge_retry_records_accumulates_costs_tokens_and_elapsed() -> None:
    first = {
        "error": "ReadTimeout: timed out",
        "turns_used": 1,
        "prompt_tokens": 1000,
        "completion_tokens": 200,
        "total_tokens": 1200,
        "cost_usd": 0.00049,
        "elapsed_sec": 60.5,
        "wall_elapsed_sec": 60.5,
        "tool_elapsed_sec": 1.2,
        "llm_elapsed_sec": 59.3,
        "truncated_count": 1,
        "bug_caught": False,
    }
    retry = {
        "error": "",
        "turns_used": 2,
        "prompt_tokens": 2500,
        "completion_tokens": 400,
        "total_tokens": 2900,
        "cost_usd": 0.001115,
        "elapsed_sec": 18.0,
        "wall_elapsed_sec": 18.0,
        "tool_elapsed_sec": 3.5,
        "llm_elapsed_sec": 14.5,
        "truncated_count": 0,
        "bug_caught": True,
    }
    merged = _merge_retry_records(first, retry)
    assert merged["retried"] is True
    assert merged["attempts_count"] == 2
    assert merged["bug_caught"] is True
    assert merged["prompt_tokens"] == 3500
    assert merged["completion_tokens"] == 600
    assert merged["total_tokens"] == 4100
    assert merged["cost_usd"] == pytest.approx(0.001605, abs=1e-9)
    assert merged["wall_elapsed_sec"] == pytest.approx(78.5, abs=1e-6)
    assert merged["tool_elapsed_sec"] == pytest.approx(4.7, abs=1e-6)
    assert merged["llm_elapsed_sec"] == pytest.approx(73.8, abs=1e-6)
    assert merged["truncated_count"] == 1
    assert len(merged["attempts"]) == 2
    assert merged["attempts"][0]["attempt"] == 1
    assert merged["attempts"][1]["attempt"] == 2


def test_revert_commit_test_assets_reverts_all_modified_and_added_assets(tmp_path: Path) -> None:
    _init_repo(
        tmp_path,
        {
            "src/app.py": "def f(): return 1\n",
            "tests/test_1.py": "def test_1(): assert True\n",
            "tests/test_2.py": "def test_2(): assert True\n",
            "tests/sub/test_3.py": "def test_3(): assert True\n",
        },
    )
    # Simulate a fix commit modifying src, 3 test files, and adding tests/assets/helper.py
    (tmp_path / "src" / "app.py").write_text("def f(): return 2\n", encoding="utf-8")
    (tmp_path / "tests" / "test_1.py").write_text("def test_1(): assert 1 == 1\n", encoding="utf-8")
    (tmp_path / "tests" / "test_2.py").write_text("def test_2(): assert 2 == 2\n", encoding="utf-8")
    (tmp_path / "tests" / "sub" / "test_3.py").write_text(
        "def test_3(): assert 3 == 3\n", encoding="utf-8"
    )
    helper = tmp_path / "tests" / "assets" / "helper.py"
    helper.parent.mkdir(parents=True, exist_ok=True)
    helper.write_text("ANSWER = 42\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "fix with 3 tests and asset")
    sha = _git(tmp_path, "rev-parse", "HEAD")

    _revert_commit_test_assets(
        tmp_path, sha, extra_test_files=["tests/test_1.py", "tests/test_2.py"]
    )
    _git(tmp_path, "reset", "--mixed", f"{sha}~1")

    assert not helper.exists()
    assert not (tmp_path / "tests" / "assets").exists()
    status_tests = _git(tmp_path, "status", "--porcelain", "--", "tests/")
    assert status_tests == ""
    assert (tmp_path / "src" / "app.py").read_text(encoding="utf-8") == "def f(): return 2\n"


@pytest.mark.asyncio
async def test_baseline_failure_skips_fallback_mutants_and_sets_skipped_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both fast path and standard path must skip mutation testing when baseline fails."""
    from diffguard.mutation.runner import MutantRunner

    _init_repo(
        tmp_path,
        {
            "src/app.py": "def classify(x: int) -> bool:\n    return x > 0\n",
            "tests/test_app.py": (
                "from app import classify\n\ndef test_ok() -> None:\n    assert classify(1)\n"
            ),
        },
    )
    (tmp_path / "src" / "app.py").write_text(
        "def classify(x: int) -> bool:\n    return x > 10\n", encoding="utf-8"
    )
    (tmp_path / "tests" / "test_app.py").write_text(
        "from app import classify\n\n"
        "def test_ok() -> None:\n    assert classify(11)\n\n"
        "def test_bad_call() -> None:\n    assert classify(val=11)\n",
        encoding="utf-8",
    )

    mut_calls = 0

    async def _spy_run_async(self: MutantRunner, *args: Any, **kwargs: Any) -> Any:
        nonlocal mut_calls
        mut_calls += 1
        raise AssertionError("MutantRunner.run_async must not run when baseline fails")

    monkeypatch.setattr(MutantRunner, "run_async", _spy_run_async)

    for disable_fast in ("0", "1"):
        if disable_fast == "1":
            monkeypatch.setenv("DIFFGUARD_DISABLE_FAST_PATH", "1")
        else:
            monkeypatch.delenv("DIFFGUARD_DISABLE_FAST_PATH", raising=False)
        pool = WarmWorkerPool()
        server = DiffGuardMCPServer(default_repo_path=tmp_path, warm_pool=pool)
        try:
            res = await server.call_tool_async(
                "diffguard_check_diff", {"repo_path": str(tmp_path), "working_tree": True}
            )
        finally:
            server.close()
        assert mut_calls == 0
        assert res["baseline_passed"] is False
        assert res["mutation"] is None
        assert res["mutation_status"] == "SKIPPED_BASELINE_FAILED"
        assert res["repair_context"] is not None
        assert "SIGNATURE (src/app.py:1):" in res["repair_context"]


def test_decide_arm_c_turn_rollback_contract() -> None:
    """Arm C rolls back ONLY when baseline_passed is False, never on WARN/FAIL/PARTIAL."""
    from benchmarks.run_v2_benchmark import _decide_arm_c_turn

    # Baseline failure rolls back and injects REPAIR_CONTEXT
    rb_fail, rc_fail, fb_fail, prev_fail = _decide_arm_c_turn(
        "chk",
        False,
        {
            "baseline_passed": False,
            "baseline_timed_out": False,
            "baseline_failures": [
                {
                    "test_name": "tests/test_a.py::test_bad",
                    "error_summary": "TypeError: foo() got unexpected kwarg",
                    "traceback_tail": "src/a.py:1: in foo",
                }
            ],
            "summary_reasons": ["Baseline regression tests failed."],
            "repair_context": "SIGNATURE (src/a.py:1): def foo(x: int)",
        },
    )
    assert rb_fail is True
    assert rc_fail == 1
    assert "REPAIR_CONTEXT:" in fb_fail
    assert "SIGNATURE (src/a.py:1): def foo(x: int)" in fb_fail
    assert "test_bad" in prev_fail

    # Baseline passed keeps patch regardless of gate_status
    for gstatus in ("FAIL", "WARN", "PARTIAL", "PASS"):
        rb_ok, rc_ok, fb_ok, prev_ok = _decide_arm_c_turn(
            f"DIFFGUARD_STATUS: {gstatus}",
            gstatus == "PARTIAL",
            {"baseline_passed": True, "gate_status": gstatus},
        )
        assert rb_ok is False
        assert rc_ok == 0
        assert f"DIFFGUARD_STATUS: {gstatus}" in fb_ok
        assert prev_ok == ""


def test_parallel_pyproject_with_subprocess_coverage_run_avoids_data_error(
    tmp_path: Path,
) -> None:
    """Isolated coveragerc prevents branch-vs-statement DataError from child `coverage run`."""
    from diffguard.models.diff import ChangeType, FileDiff
    from diffguard.sandbox.coverage_parser import compute_incremental_coverage
    from diffguard.sandbox.runner import LocalSandboxRunner

    _init_repo(
        tmp_path,
        {
            "pyproject.toml": (
                "[tool.coverage.run]\n"
                "parallel = true\n"
                'data_file = "coverage/.coverage"\n'
                'omit = ["src/ignored.py"]\n'
            ),
            "src/app.py": (
                "def check(x: int) -> int:\n    if x > 0:\n        return 1\n    return 0\n"
            ),
            "src/ignored.py": "def unused() -> int:\n    return 99\n",
            "tests/helper_script.py": (
                "import sys\n"
                "from pathlib import Path\n"
                "sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))\n"
                "from app import check\n"
                "from ignored import unused\n"
                "assert check(0) == 0\n"
                "assert unused() == 99\n"
            ),
            "tests/test_app.py": (
                "import os, subprocess, sys\n"
                "from pathlib import Path\n"
                "from app import check\n"
                "\n"
                "def test_parent_and_child_coverage() -> None:\n"
                "    assert check(5) == 1\n"
                "    script = Path(__file__).parent / 'helper_script.py'\n"
                "    subprocess.run(\n"
                "        [sys.executable, '-m', 'coverage', 'run', str(script)],\n"
                "        check=True,\n"
                "        env={**os.environ},\n"
                "    )\n"
            ),
        },
    )

    runner = LocalSandboxRunner(tmp_path)
    artifact_dir: Path | None = None
    try:
        runner.start()
        artifact_dir = runner._artifact_dir
        out = runner.run_pytest(
            tests=["tests/test_app.py"],
            collect_coverage=True,
            cov_target="src",
        )
        assert out.result.exit_code == 0, out.result.stderr_tail + "\n" + out.result.stdout_tail
        assert out.coverage_data_path is not None and out.coverage_data_path.is_file()
        cov = compute_incremental_coverage(
            out.coverage_data_path,
            tmp_path,
            [
                FileDiff(
                    file_path="src/app.py",
                    change_type=ChangeType.MODIFIED,
                    added_lines=[1, 2, 3, 4],
                )
            ],
        )
        assert cov.line_coverage == 1.0
        assert cov.branch_coverage == 1.0
        assert "src/ignored.py" not in cov.covered_lines_by_file
    finally:
        runner.stop()
    assert artifact_dir is not None and not artifact_dir.exists()


@pytest.mark.asyncio
async def test_fast_added_nodeids_traceback_strips_pluggy_frames(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Warm worker failure tracebacks must strip pluggy/_pytest wrapper frames."""
    from diffguard.sandbox.warm_worker import _strip_pluggy_frames

    raw = (
        r"..\..\diffguard\.venv\Lib\site-packages\pluggy\_execution.py:49: "
        "in run_old_style_hookwrapper\n"
        "    res = yield\n"
        "          ^^^^^\n"
        r"..\..\diffguard\.venv\Lib\site-packages\_pytest\python.py:187: in pytest_pyfunc_call\n"
        "    result = testfunction(**testargs)\n"
        "             ^^^^^^^^^^^^^^^^^^^^^^^^\n"
        "tests\\test_requirements.py:1334: in test_arbitrary_equality_specifier_with_comma\n"
        '    r = Requirement("demo===1,2")\n'
        "        ^^^^^^^^^^^^^^^^^^^^^^^^^\n"
        "E   ValueError: Invalid specifier: '2'"
    )
    cleaned = _strip_pluggy_frames(raw)
    assert "pluggy" not in cleaned
    assert "_execution.py" not in cleaned
    assert "_pytest" not in cleaned
    assert "tests\\test_requirements.py:1334" in cleaned
    assert "E   ValueError: Invalid specifier: '2'" in cleaned

    _init_repo(
        tmp_path,
        {
            "src/spec.py": (
                "def parse_spec(raw: str) -> str:\n"
                "    if ',' in raw:\n"
                "        raise ValueError(\"Invalid specifier: '2'\")\n"
                "    return raw\n"
            ),
            "tests/test_spec.py": (
                "from spec import parse_spec\n\n"
                "def test_ok() -> None:\n"
                "    assert parse_spec('1') == '1'\n"
            ),
        },
    )
    (tmp_path / "src" / "spec.py").write_text(
        "def parse_spec(raw: str) -> str:\n"
        "    if ',' in raw:\n"
        "        raise ValueError(\"Invalid specifier: '2'\")\n"
        "    return raw.strip()\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_spec.py").write_text(
        "from spec import parse_spec\n\n"
        "def test_ok() -> None:\n"
        "    assert parse_spec('1') == '1'\n\n"
        "def test_bad_spec() -> None:\n"
        "    assert parse_spec('demo===1,2') == 'demo===1,2'\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("DIFFGUARD_DISABLE_FAST_PATH", raising=False)
    monkeypatch.delenv("DIFFGUARD_DISABLE_WARM_WORKER", raising=False)
    pool = WarmWorkerPool()
    server = DiffGuardMCPServer(default_repo_path=tmp_path, warm_pool=pool)
    try:
        res = await server.call_tool_async(
            "diffguard_check_diff", {"repo_path": str(tmp_path), "working_tree": True}
        )
    finally:
        server.close()

    assert res["execution_scope"] == "FAST_ADDED_NODEIDS"
    assert res["baseline_passed"] is False
    failures = res["baseline_failures"]
    assert failures
    tb = failures[0]["traceback_tail"]
    summary = failures[0]["error_summary"]
    assert "pluggy" not in tb
    assert "_execution.py" not in tb
    assert "Invalid specifier: '2'" in tb or "Invalid specifier: '2'" in summary


def test_repair_context_ignores_showlocals_raised_in_repr_attribute_error(
    tmp_path: Path,
) -> None:
    """Pytest `--showlocals` repr AttributeError noise must never inject unrelated classes."""
    _init_repo(
        tmp_path,
        {
            "src/packaging/specifiers.py": (
                "class SpecifierSet:\n"
                "    def contains(self) -> bool:\n"
                "        return True\n"
                "class Specifier:\n"
                "    def filter(self) -> list[str]:\n"
                "        return []\n"
            ),
            "src/foo.py": (
                "class Foo:\n"
                "    def alpha(self) -> int:\n"
                "        return 1\n"
                "    def beta(self) -> int:\n"
                "        return 2\n"
            ),
            "tests/test_spec.py": "def test_x() -> None:\n    assert True\n",
        },
    )
    noise_tb = (
        "src/packaging/specifiers.py:887: in __init__\n"
        "        self = <[AttributeError(\"'SpecifierSet' object has no attribute "
        "'_prereleases'\") raised in repr()] SpecifierSet object at 0x1b5e>\n"
        "E   packaging.requirements.InvalidRequirement: Invalid specifier: '2'\n"
        "        self = <[AttributeError(\"'Specifier' object has no attribute "
        "'_prereleases'\") raised in repr()] Specifier object at 0x1b5f>\n"
    )
    noise_fail = FailureDiagnosis(
        category=FailureCategory.ASSERTION_MISMATCH,
        failed_test_name="tests/test_spec.py::test_x",
        error_summary="Invalid specifier: '2'",
        traceback_tail=noise_tb,
        repairable=True,
        reason="invalid requirement",
    )
    assert (
        build_repair_context(
            tmp_path, [noise_fail], changed_source_files=["src/packaging/specifiers.py"]
        )
        is None
    )

    real_fail = FailureDiagnosis(
        category=FailureCategory.SYNTAX_OR_IMPORT,
        failed_test_name="tests/test_spec.py::test_y",
        error_summary="AttributeError: 'Foo' object has no attribute 'bar'",
        traceback_tail=(
            "src/foo.py:1: in Foo\nE   AttributeError: 'Foo' object has no attribute 'bar'"
        ),
        repairable=True,
        reason="missing attr",
    )
    ctx = build_repair_context(tmp_path, [real_fail], changed_source_files=["src/foo.py"])
    assert ctx is not None
    assert "CLASS_METHODS (src/foo.py::Foo): alpha, beta" in ctx


def test_fast_added_nodeids_allows_pure_added_test_imports(tmp_path: Path) -> None:
    """Pure added non-wildcard test imports plus new test functions qualify for fast path."""
    from diffguard.diff_engine.context import DiffContext
    from diffguard.pipeline.orchestrator import _analyze_fast_added_nodeids

    _init_repo(
        tmp_path,
        {
            "src/app.py": "def inc(x: int) -> int:\n    return x + 1\n",
            "tests/test_app.py": (
                "import pytest\n"
                "from app import inc\n\n"
                "def test_old() -> None:\n"
                "    assert inc(1) == 2\n"
            ),
        },
    )
    (tmp_path / "src" / "app.py").write_text(
        "def inc(x: int) -> int:\n    return x + 2\n", encoding="utf-8"
    )
    (tmp_path / "tests" / "test_app.py").write_text(
        "import pytest\n"
        "from app import inc\n\n"
        "def test_old() -> None:\n"
        "    assert inc(1) == 2\n\n"
        "import json\n"
        "import pytest\n"
        "from pathlib import Path\n\n"
        "def test_new() -> None:\n"
        "    assert json.loads('1') == 1 and Path('.').exists() and inc(0) == 2\n",
        encoding="utf-8",
    )
    ctx = DiffContext.build(tmp_path, working_tree=True)
    fa = _analyze_fast_added_nodeids(tmp_path, ctx, "HEAD")
    assert fa.eligible is True
    assert fa.nodeids == ["tests/test_app.py::test_new"]
    assert fa.has_unrun_tests is True


def test_fast_added_nodeids_rejects_wildcard_shadowing_and_modified_imports(
    tmp_path: Path,
) -> None:
    """Wildcard imports, top-level assignments, modified imports, and shadowing stay rejected."""
    from diffguard.diff_engine.context import DiffContext
    from diffguard.pipeline.orchestrator import _analyze_fast_added_nodeids

    base_test = (
        "from app import helper\n"
        "from pkg_a import foo\n\n"
        "def existing_helper() -> int:\n"
        "    return 1\n\n"
        "def test_old() -> None:\n"
        "    assert helper() == 1 and foo() == 1 and existing_helper() == 1\n"
    )
    _init_repo(
        tmp_path,
        {
            "src/app.py": "def helper() -> int:\n    return 1\n",
            "src/pkg_a.py": "def foo() -> int:\n    return 1\n",
            "src/pkg_b.py": "def foo() -> int:\n    return 2\n",
            "tests/test_app.py": base_test,
        },
    )
    (tmp_path / "src" / "app.py").write_text(
        "def helper() -> int:\n    return 2\n", encoding="utf-8"
    )

    cases = [
        # (i) wildcard import
        base_test + "\nfrom os import *\n\ndef test_new() -> None:\n    assert True\n",
        # (ii) top-level variable assignment
        base_test + "\nEXTRA = 1\n\ndef test_new() -> None:\n    assert EXTRA == 1\n",
        # (iii) modifying an existing import line
        base_test.replace("from pkg_a import foo", "from pkg_a import foo  # edited")
        + "\ndef test_new() -> None:\n    assert True\n",
        # (iv-a) shadowing an existing helper function name
        base_test
        + "\nimport math as existing_helper\n\ndef test_new() -> None:\n    assert True\n",
        # (iv-b) rebinding an existing import name to a different module
        base_test + "\nfrom pkg_b import foo\n\ndef test_new() -> None:\n    assert True\n",
    ]
    for idx, content in enumerate(cases):
        (tmp_path / "tests" / "test_app.py").write_text(content, encoding="utf-8")
        ctx = DiffContext.build(tmp_path, working_tree=True)
        fa = _analyze_fast_added_nodeids(tmp_path, ctx, "HEAD")
        assert fa.eligible is False, f"Case {idx} unexpectedly allowed fast path"
