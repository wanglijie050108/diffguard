"""Unit & integration tests for v2.0 deterministic DiffGuard core and official async MCP."""

import importlib.metadata
import json
import os
import py_compile
import subprocess
import time
from pathlib import Path
from unittest.mock import MagicMock

import anyio
import pytest
from typer.testing import CliRunner

from diffguard.cli.main import app as cli_app
from diffguard.config import DiffGuardConfig
from diffguard.diff_engine import enrich_file_diffs, parse_repo_diff
from diffguard.impact import CallGraphEngine, CoverageMapIndex, ImpactSelector
from diffguard.mcp.server import (
    DiffGuardMCPServer,
    build_official_mcp_server,
    extract_test_exemplars,
)
from diffguard.models.execution import SandboxResult
from diffguard.models.mutation import MutantStatus
from diffguard.models.pipeline import GateStatus, RunConfig
from diffguard.mutation import (
    BoundaryCompareSwap,
    MutantGenerator,
    MutantRunner,
    NumberOffset,
    ReturnNoneMutator,
    select_stratified_mutants,
)
from diffguard.pipeline import PipelineOrchestrator
from diffguard.reporters.markdown import render_markdown_report
from diffguard.sandbox import LocalSandboxRunner
from diffguard.sandbox.runner import SandboxExecutionOutput
from diffguard.utils import detect_repo_src_dir, resolve_target_python


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return proc.stdout.strip()


def test_zero_copy_sitecustomize_loader_bypasses_pyc_without_copying_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Zero-copy sandbox must copy 0 repo files and still override pre-compiled .pyc modules."""
    import diffguard.sandbox.runner as runner_mod

    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    src_file = tmp_path / "src" / "engine.py"
    src_file.write_text("def compute(x: int) -> int:\n    return x + 10\n", encoding="utf-8")
    py_compile.compile(str(src_file), doraise=True)
    assert any((tmp_path / "src" / "__pycache__").glob("engine.*.pyc"))

    (tmp_path / "tests" / "test_engine.py").write_text(
        "from src.engine import compute\ndef test_compute():\n    assert compute(5) == 15\n",
        encoding="utf-8",
    )

    copy_count = 0
    orig_copy = runner_mod._copy_repo_tree

    def _fail_if_copied(s: Path, d: Path) -> None:
        nonlocal copy_count
        copy_count += 1
        orig_copy(s, d)

    monkeypatch.setattr(runner_mod, "_copy_repo_tree", _fail_if_copied)

    cfg = DiffGuardConfig(src_dir="src")
    with LocalSandboxRunner(tmp_path, cfg) as sandbox:
        mut_out = sandbox.run_pytest(
            tests=["tests/test_engine.py"],
            file_overrides={"src/engine.py": "def compute(x: int) -> int:\n    return x - 999\n"},
            fail_fast=True,
        )
        assert mut_out.result.exit_code != 0

        ok_out = sandbox.run_pytest(tests=["tests/test_engine.py"])
        assert ok_out.result.exit_code == 0

    assert copy_count == 0
    assert "x + 10" in src_file.read_text(encoding="utf-8")


def test_mutant_runner_zero_ms_uncovered_skip_and_per_line_exact_routing() -> None:
    """Uncovered lines must take 0 subprocesses; covered lines must run ONLY exact line tests."""
    src = "def f(x: int) -> int:\n    if x > 10:\n        return x + 1\n    return 0\n"
    gen = MutantGenerator(operators=(BoundaryCompareSwap(), ReturnNoneMutator()))
    mutants, _ = gen.generate_for_source(src, "src/f.py", [2, 3])
    line2_muts = [m for m in mutants if m.mutant.line_no == 2]
    line3_muts = [m for m in mutants if m.mutant.line_no == 3]
    assert len(line2_muts) >= 1
    assert len(line3_muts) >= 1

    called_tests_list: list[list[str] | None] = []
    fake_sandbox = MagicMock()

    def _fake_run_pytest(**kwargs: object) -> SandboxExecutionOutput:
        tests_arg = kwargs.get("tests")
        assert tests_arg is None or isinstance(tests_arg, list)
        called_tests_list.append(tests_arg)
        return SandboxExecutionOutput(
            result=SandboxResult(exit_code=1, failed_count=1, duration_ms=12),
            raw_failures=[{"test_name": "tests/test_f.py::test_line2", "message": "killed"}],
        )

    fake_sandbox.run_pytest.side_effect = _fake_run_pytest

    summary = MutantRunner(DiffGuardConfig(mutation_workers=1)).run(
        mutants=mutants,
        sandbox=fake_sandbox,
        selected_tests=[f"tests/test_other.py::test_{i}" for i in range(50)],
        uncovered_lines_by_file={"src/f.py": [3]},
        line_to_tests_by_file={
            "src/f.py": {2: ["tests/test_integration.py::test_slow", "tests/test_f.py::test_line2"]}
        },
    )

    assert len(called_tests_list) == len(line2_muts)
    assert summary.no_coverage == len(line3_muts)
    assert summary.survived == 0
    assert summary.killed == len(line2_muts)
    assert len(summary.no_coverage_mutants) == len(line3_muts)
    expected_total_score = round(len(line2_muts) / (len(line2_muts) + len(line3_muts)), 4)
    assert summary.mutation_score == expected_total_score
    assert summary.covered_mutation_score == 1.0
    for nc in summary.no_coverage_mutants:
        assert nc.status == MutantStatus.NO_COVERAGE
        assert nc.line_no == 3
        assert nc.duration_ms == 0
        assert "No test executed line 3" in nc.kill_hint

    for targets in called_tests_list:
        assert targets == ["tests/test_f.py::test_line2", "tests/test_integration.py::test_slow"]


@pytest.mark.asyncio
async def test_zero_config_flat_package_autodetect_self_warming_cache_and_static_only(
    tmp_path: Path,
) -> None:
    """Flat-layout repo auto-detects src_dir, self-warms cache, and returns PARTIAL on static."""
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "dev@example.com")
    _git(tmp_path, "config", "user.name", "Dev")

    (tmp_path / "myhttp").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "myhttp" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "myhttp" / "client.py").write_text(
        "def status_ok(code: int) -> bool:\n    return 200 <= code < 300\n",
        encoding="utf-8",
    )
    (tmp_path / "myhttp" / "other.py").write_text(
        "def ping() -> str:\n    return 'pong'\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_client.py").write_text(
        "from myhttp.client import status_ok\n"
        "def test_status():\n"
        "    assert status_ok(200) is True\n"
        "    assert status_ok(299) is True\n"
        "    assert status_ok(199) is False\n"
        "    assert status_ok(300) is False\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_other.py").write_text(
        "from myhttp.other import ping\ndef test_ping():\n    assert ping() == 'pong'\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "init flat package")

    assert detect_repo_src_dir(tmp_path) == "myhttp"

    (tmp_path / "myhttp" / "client.py").write_text(
        "def status_ok(code: int) -> bool:\n    return 200 <= code <= 299\n",
        encoding="utf-8",
    )

    # 1. `--static-only` on cold repo skips full-suite fallback AND honestly reports PARTIAL!
    orch = PipelineOrchestrator(config=DiffGuardConfig())
    static_verdict = await orch.run(
        RunConfig(repo_path=tmp_path, base_ref="HEAD", working_tree=True, static_only=True)
    )
    assert static_verdict.impact.fallback_full_run is False
    assert static_verdict.recall_confidence == "LOW_STATIC_ONLY"
    assert static_verdict.status == GateStatus.PARTIAL
    assert static_verdict.impact.selected_tests == ["tests/test_client.py::test_status"]
    assert not CoverageMapIndex.default_cache_path(tmp_path).is_file()

    # 2. Normal dirty run updates `.diffguard/index.db` WITHOUT polluting `coverage_map.json`
    v1 = await orch.run(RunConfig(repo_path=tmp_path, base_ref="HEAD", working_tree=True))
    assert v1.impact.fallback_full_run is True
    assert not CoverageMapIndex.default_cache_path(tmp_path).is_file()
    assert (tmp_path / ".diffguard" / "index.db").is_file()

    # 3. Clean committed run warms `coverage_map.json` + `indexed_commit`
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "commit client change")
    v_clean = await orch.run(RunConfig(repo_path=tmp_path, base_ref="HEAD~1", head_ref="HEAD"))
    assert v_clean.impact.fallback_full_run is True
    assert CoverageMapIndex.default_cache_path(tmp_path).is_file()

    v2 = await orch.run(RunConfig(repo_path=tmp_path, base_ref="HEAD~1", head_ref="HEAD"))
    assert v2.impact.fallback_full_run is False
    assert v2.recall_confidence == "HIGH_DYNAMIC"
    assert v2.impact.selected_tests == ["tests/test_client.py::test_status"]
    assert v2.status == GateStatus.PASS


def test_working_tree_and_untracked_diff_plus_hunk_line_shift_rts(tmp_path: Path) -> None:
    """Verify live uncommitted working-tree diffing AND base-line shift immunity in RTS."""
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "dev@example.com")
    _git(tmp_path, "config", "user.name", "Dev")

    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "calc.py").write_text(
        "def alpha(x: int) -> int:\n"
        "    return x + 1\n\n"
        "def beta(x: int) -> int:\n"
        "    res = x * 2\n"
        "    return res\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_calc.py").write_text(
        "from src.calc import alpha, beta\n\n"
        "def test_alpha():\n    assert alpha(1) == 2\n\n"
        "def test_beta():\n    assert beta(3) == 6\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "base")

    cg = CallGraphEngine()
    cg.build(tmp_path)
    cov_idx = CoverageMapIndex.run_and_build(tmp_path, src_dir="src")

    shifted_header = "".join(f"# header comment {i}\n" for i in range(30))
    (tmp_path / "src" / "calc.py").write_text(
        shifted_header + "def alpha(x: int) -> int:\n"
        "    return x + 1\n\n"
        "def beta(x: int) -> int:\n"
        "    res = x * 2\n"
        "    if x < 0:\n"
        "        return 0\n"
        "    return res\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "new_untracked.py").write_text(
        "def clamp_pos(v: int) -> int:\n    return v if v > 0 else 0\n",
        encoding="utf-8",
    )

    diffs = enrich_file_diffs(
        tmp_path,
        parse_repo_diff(tmp_path, base="HEAD", working_tree=True),
    )
    by_path = {d.file_path: d for d in diffs}
    assert "src/calc.py" in by_path
    assert "src/new_untracked.py" in by_path
    assert 5 in by_path["src/calc.py"].base_lookup_lines

    selector = ImpactSelector(call_graph=cg, coverage_index=cov_idx)
    impact = selector.select(tmp_path, diffs, working_tree=True)
    assert impact.fallback_full_run is False
    assert "tests/test_calc.py::test_beta" in impact.selected_tests
    assert "tests/test_calc.py::test_alpha" not in impact.selected_tests


def test_stratified_mutant_sampling() -> None:
    gen = MutantGenerator(include_v15=True)
    src_a = "\n".join(
        [
            f"def fa_{i}(x: int) -> bool:\n    return x > {i} and x != {i + 10}\n"
            for i in range(1, 7)
        ]
    )
    src_b = "def fb(x: int) -> bool:\n    return x >= 100\n"
    muts_a, _ = gen.generate_for_source(src_a, "src/file_a.py", list(range(1, 20)))
    muts_b, _ = gen.generate_for_source(src_b, "src/file_b.py", [1, 2])
    combined = [*muts_a, *muts_b]
    assert len(muts_a) > 10
    assert len(muts_b) >= 2
    assert all(m.mutant.kill_hint for m in combined)

    sampled = select_stratified_mutants(combined, max_mutants=4)
    assert len(sampled) == 4
    assert {m.mutant.file_path for m in sampled} == {"src/file_a.py", "src/file_b.py"}


def test_extract_test_exemplars_strips_context_suffix_and_reads_fixtures(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_sample.py").write_text(
        "import pytest\n\n"
        "@pytest.mark.parametrize('val', [1, 2])\n"
        "def test_param(tmp_path, val):\n"
        "    assert val > 0\n\n"
        "async def test_async_case(client):\n"
        "    assert client is not None\n",
        encoding="utf-8",
    )
    exemplars = extract_test_exemplars(
        tmp_path,
        [
            "tests/test_sample.py::test_param[1]|run",
            "tests/test_sample.py::test_async_case|setup",
            "tests/test_sample.py::test_param[1]|teardown",
        ],
    )
    assert len(exemplars) == 2
    assert exemplars[0]["test_node_id"] == "tests/test_sample.py::test_param[1]"
    assert exemplars[0]["fixtures"] == ["tmp_path"]
    assert exemplars[0]["start_line"] == 4
    assert exemplars[0]["is_async"] is False
    assert exemplars[1]["test_node_id"] == "tests/test_sample.py::test_async_case"
    assert exemplars[1]["fixtures"] == ["client"]
    assert exemplars[1]["is_async"] is True


@pytest.mark.asyncio
async def test_init_onboarding_cli_agent_and_official_mcp_sdk_roundtrip(tmp_path: Path) -> None:
    """Verify `diffguard init`, `check --static-only -f agent`, and official mcp SDK server."""
    from mcp.client.session import ClientSession
    from mcp.shared.memory import create_client_server_memory_streams

    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "dev@example.com")
    _git(tmp_path, "config", "user.name", "Dev")

    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"existing": {"command": "node", "args": ["s.js"]}}}),
        encoding="utf-8",
    )

    init_res = CliRunner().invoke(
        cli_app,
        ["init", "--repo", str(tmp_path), "--pre-push"],
    )
    assert init_res.exit_code == 0
    claude_mcp = json.loads((tmp_path / ".mcp.json").read_text(encoding="utf-8"))
    assert "existing" in claude_mcp["mcpServers"]
    assert "diffguard" in claude_mcp["mcpServers"]
    assert (tmp_path / ".cursor" / "mcp.json").is_file()
    assert (tmp_path / ".cursor" / "rules" / "diffguard.mdc").is_file()
    agy_rule = tmp_path / ".agents" / "rules" / "diffguard.md"
    assert agy_rule.is_file()
    assert "diffguard_check_diff" in agy_rule.read_text(encoding="utf-8")
    assert (tmp_path / ".git" / "hooks" / "pre-push").is_file()
    assert ".diffguard/" in (tmp_path / ".gitignore").read_text(encoding="utf-8")

    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "quota.py").write_text(
        "def allow(used: int, limit: int) -> bool:\n    return used < limit\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_quota.py").write_text(
        "from src.quota import allow\n\ndef test_allow_basic():\n    assert allow(1, 10) is True\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "initial")

    (tmp_path / "src" / "quota.py").write_text(
        "def allow(used: int, limit: int) -> bool:\n    return used <= limit\n",
        encoding="utf-8",
    )

    raw_sel = CliRunner().invoke(
        cli_app,
        ["select", "--repo", str(tmp_path), "--working-tree", "--static-only", "--raw"],
    )
    assert raw_sel.exit_code == 0
    assert raw_sel.stdout.strip() == "tests/test_quota.py::test_allow_basic"

    agent_out = await anyio.to_thread.run_sync(
        lambda: CliRunner().invoke(
            cli_app,
            [
                "check",
                "--repo",
                str(tmp_path),
                "--static-only",
                "--format",
                "agent",
                "--max-mutants",
                "5",
            ],
        )
    )
    assert agent_out.exit_code == 0
    assert "DIFFGUARD_STATUS: PARTIAL" in agent_out.stdout
    assert "RECALL_CONFIDENCE: LOW_STATIC_ONLY" in agent_out.stdout
    assert "SURVIVED_MUTANTS:" in agent_out.stdout
    assert "tests/test_quota.py" in agent_out.stdout
    assert "KILL_HINT:" in agent_out.stdout

    # Official mcp Python SDK in-memory round-trip with dynamic version & progress events
    server = build_official_mcp_server(repo_path=tmp_path, config=DiffGuardConfig())
    progress_events: list[tuple[float, float | None, str | None]] = []

    async with create_client_server_memory_streams() as (
        (client_read, client_write),
        (server_read, server_write),
    ):

        async def _run_server() -> None:
            await server.run(
                server_read,
                server_write,
                server.create_initialization_options(),
            )

        async def _run_client() -> None:
            async with ClientSession(client_read, client_write) as session:
                init_info = await session.initialize()
                expected_ver = importlib.metadata.version("diffguard")
                assert init_info.server_info.version == expected_ver

                listed = await session.list_tools()
                names = {t.name for t in listed.tools}
                assert {
                    "diffguard_mutation_hints",
                    "diffguard_select_tests",
                    "diffguard_check_diff",
                    "diffguard_index_repo",
                } <= names

                async def _on_prog(
                    progress: float, total: float | None, message: str | None
                ) -> None:
                    progress_events.append((progress, total, message))

                call_res = await session.call_tool(
                    "diffguard_check_diff",
                    arguments={
                        "repo_path": str(tmp_path),
                        "working_tree": True,
                        "static_only": True,
                        "max_mutants": 5,
                    },
                    progress_callback=_on_prog,
                )
                assert call_res.is_error is False
                payload = call_res.structured_content
                assert payload is not None
                assert payload["gate_status"] == "PARTIAL"
                assert payload["recall_confidence"] == "LOW_STATIC_ONLY"
                assert payload["mutation"]["survived"] >= 1
                assert payload["exemplars"]
                assert all("|run" not in e["test_node_id"] for e in payload["exemplars"])
                assert progress_events

        async with anyio.create_task_group() as tg:
            tg.start_soon(_run_server)
            await _run_client()
            tg.cancel_scope.cancel()

    assert resolve_target_python(tmp_path, configured_python="custom_py") == "custom_py"
    assert MutantStatus.SURVIVED.value == "survived"


@pytest.mark.asyncio
async def test_mcp_check_diff_enforces_time_budget_truncation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When time_budget_sec expires mid-run, MCP returns truncated=True gracefully."""
    import diffguard.mutation.runner as mut_runner_mod

    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "dev@example.com")
    _git(tmp_path, "config", "user.name", "Dev")
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "m.py").write_text(
        "def calc(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8"
    )
    (tmp_path / "tests" / "test_m.py").write_text(
        "from src.m import calc\ndef test_calc():\n    assert calc(1, 2) == 3\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "base")
    (tmp_path / "src" / "m.py").write_text(
        "def calc(a: int, b: int) -> int:\n"
        "    if a > 0 and b > 0:\n"
        "        return a + b\n"
        "    if a < 0 or b < 0:\n"
        "        return a - b\n"
        "    return 0\n",
        encoding="utf-8",
    )

    orig_run_async = mut_runner_mod.MutantRunner.run_async

    async def _slow_run_async(self, *args, **kwargs):
        return await orig_run_async(
            self,
            *args,
            **{**kwargs, "time_budget_sec": 0.001},
        )

    monkeypatch.setattr(mut_runner_mod.MutantRunner, "run_async", _slow_run_async)
    # Wait briefly by setting a negative deadline via a monkeypatched monotonic only during mutation
    server = DiffGuardMCPServer(
        default_repo_path=tmp_path,
        config=DiffGuardConfig(mutation_workers=1),
    )
    payload = await server.call_tool_async(
        "diffguard_check_diff",
        {
            "repo_path": str(tmp_path),
            "working_tree": True,
            "static_only": True,
            "max_mutants": 6,
            "time_budget_sec": 1,
        },
    )
    assert payload["truncated"] is True
    assert payload["gate_status"] in ("PARTIAL", "WARN", "FAIL")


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


def test_zero_copy_hook_sentinel_chainload_and_auto_copy_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify downstream sitecustomize chain-load, sentinel hit, and unhit copy fallback."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "mathx.py").write_text("def inc(x: int) -> int:\n    return x + 1\n", "utf-8")
    (repo / "tests" / "test_mathx.py").write_text(
        "from src.mathx import inc\n\ndef test_inc():\n    assert inc(1) == 2\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_noop.py").write_text(
        "def test_noop():\n    assert True\n",
        encoding="utf-8",
    )

    downstream_dir = tmp_path / "downstream_site"
    downstream_dir.mkdir()
    chain_marker = tmp_path / "chain_loaded.txt"
    (downstream_dir / "sitecustomize.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(chain_marker)!r}).write_text('ok', encoding='utf-8')\n",
        encoding="utf-8",
    )
    existing_pp = os.environ.get("PYTHONPATH", "")
    monkeypatch.setenv(
        "PYTHONPATH",
        f"{downstream_dir}{os.pathsep}{existing_pp}" if existing_pp else str(downstream_dir),
    )

    cfg = DiffGuardConfig(src_dir="src")
    mutated = "def inc(x: int) -> int:\n    return x - 1\n"
    with LocalSandboxRunner(repo, cfg) as sandbox:
        hit_out = sandbox.run_pytest(
            tests=["tests/test_mathx.py::test_inc"],
            file_overrides={"src/mathx.py": mutated},
        )
        assert hit_out.result.exit_code == 1
        assert hit_out.hook_fallback_used is False
        assert chain_marker.read_text(encoding="utf-8") == "ok"
        assert sandbox.hook_fallback_count == 0

        miss_out = sandbox.run_pytest(
            tests=["tests/test_noop.py::test_noop"],
            file_overrides={"src/mathx.py": mutated},
        )
        assert miss_out.result.exit_code == 0
        assert miss_out.hook_hit is False
        assert miss_out.hook_fallback_used is False
        assert sandbox.hook_fallback_count == 0

    fb_cfg = DiffGuardConfig(src_dir="src", fallback_worktree=True)
    with LocalSandboxRunner(repo, fb_cfg) as fb_sandbox:
        fb_out = fb_sandbox.run_pytest(
            tests=["tests/test_noop.py::test_noop"],
            file_overrides={"src/mathx.py": mutated},
        )
        assert fb_out.result.exit_code == 0
        assert fb_out.hook_fallback_used is True
        assert fb_sandbox.hook_fallback_count == 1


def test_local_sandbox_timeout_kills_descendant_process_tree(tmp_path: Path) -> None:
    """Timed-out test spawning a grandchild sleeper must not leave orphan processes."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    pid_file = tmp_path / "grandchild.pid"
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
        out = sandbox.run_pytest(tests=["tests/test_hang.py::test_spawn_and_hang"], timeout_sec=2)

    assert out.result.timed_out is True
    assert out.result.exit_code == 124
    assert pid_file.is_file()
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and _pid_is_alive(grandchild_pid):
        time.sleep(0.1)
    assert not _pid_is_alive(grandchild_pid)


def test_no_coverage_exempts_import_time_lines_from_zero_ms_shortcut() -> None:
    """Module/class/decorator import-time lines must bypass 0ms NO_COVERAGE shortcut."""
    src = (
        "LIMIT = 10\n\n"
        "def dec(v: int):\n"
        "    return lambda fn: fn\n\n"
        "@dec(1)\n"
        "def work(x: int) -> int:\n"
        "    return x + 1\n"
    )
    gen = MutantGenerator(operators=(NumberOffset(),))
    mutants, _ = gen.generate_for_source(src, "src/m.py", [1, 6, 8])
    by_line = {m.mutant.line_no: m for m in mutants}
    assert by_line[1].is_import_time is True
    assert by_line[6].is_import_time is True
    assert by_line[8].is_import_time is False

    executed_lines: list[int] = []
    fake_sandbox = MagicMock()

    def _fake_run(**kwargs: object) -> SandboxExecutionOutput:
        overrides = kwargs.get("file_overrides") or {}
        assert isinstance(overrides, dict)
        code = next(iter(overrides.values()))
        for gm in mutants:
            if gm.mutated_source == code:
                executed_lines.append(gm.mutant.line_no)
        return SandboxExecutionOutput(
            result=SandboxResult(exit_code=1, failed_count=1, duration_ms=5),
            raw_failures=[{"test_name": "tests/test_m.py::test_work", "message": "killed"}],
        )

    fake_sandbox.run_pytest.side_effect = _fake_run

    summary = MutantRunner(DiffGuardConfig(mutation_workers=1)).run(
        mutants=mutants,
        sandbox=fake_sandbox,
        selected_tests=["tests/test_m.py::test_work"],
        uncovered_lines_by_file={"src/m.py": [1, 6, 8]},
    )

    assert sorted(executed_lines) == [1, 6]
    assert summary.killed == 2
    assert summary.no_coverage == 1
    assert summary.no_coverage_mutants[0].line_no == 8


@pytest.mark.asyncio
async def test_non_py_changes_visibility_warning_and_na_scores(tmp_path: Path) -> None:
    """Verify non-.py changes never yield silent green 100% PASS and respect critical globs."""
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "dev@example.com")
    _git(tmp_path, "config", "user.name", "Dev")

    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "app.py").write_text("def ok() -> int:\n    return 1\n", encoding="utf-8")
    (tmp_path / "tests" / "test_app.py").write_text(
        "from src.app import ok\n\ndef test_ok():\n    assert ok() == 1\n",
        encoding="utf-8",
    )
    (tmp_path / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "base")

    (tmp_path / "README.md").write_text("# Demo\nUpdated docs.\n", encoding="utf-8")
    doc_verdict = await PipelineOrchestrator(config=DiffGuardConfig(src_dir="src")).run(
        RunConfig(repo_path=tmp_path, base_ref="HEAD", working_tree=True)
    )
    assert doc_verdict.status == GateStatus.PASS
    assert doc_verdict.untracked_non_py_files == []
    assert doc_verdict.incremental_line_coverage is None
    assert "N/A" in render_markdown_report(doc_verdict)

    (tmp_path / "schema.sql").write_text("CREATE TABLE users(id INT);\n", encoding="utf-8")
    sql_verdict = await PipelineOrchestrator(config=DiffGuardConfig(src_dir="src")).run(
        RunConfig(repo_path=tmp_path, base_ref="HEAD", working_tree=True)
    )
    assert sql_verdict.status == GateStatus.WARN
    assert sql_verdict.untracked_non_py_files == ["schema.sql"]
    assert sql_verdict.incremental_line_coverage is None
    assert any("UNTRACKED_NON_PY_CHANGES" in r for r in sql_verdict.summary_reasons)
    assert "UNTRACKED_NON_PY_CHANGES" in render_markdown_report(sql_verdict)

    crit_verdict = await PipelineOrchestrator(
        config=DiffGuardConfig(src_dir="src", critical_file_globs=["**/*.sql"])
    ).run(RunConfig(repo_path=tmp_path, base_ref="HEAD", working_tree=True))
    assert crit_verdict.impact.fallback_full_run is True
    assert crit_verdict.untracked_non_py_files == []

    (tmp_path / "src" / "app.py").write_text("def ok() -> int:\n    return 2\n", encoding="utf-8")
    (tmp_path / "tests" / "test_app.py").write_text(
        "from src.app import ok\n\ndef test_ok():\n    assert ok() == 2\n",
        encoding="utf-8",
    )
    mixed_verdict = await PipelineOrchestrator(config=DiffGuardConfig(src_dir="src")).run(
        RunConfig(
            repo_path=tmp_path,
            base_ref="HEAD",
            working_tree=True,
            static_only=True,
        )
    )
    assert mixed_verdict.untracked_non_py_files == ["schema.sql"]
    assert mixed_verdict.status == GateStatus.PARTIAL
    assert any("UNTRACKED_NON_PY_CHANGES" in r for r in mixed_verdict.summary_reasons)


def test_local_unsafe_side_effect_guard_narrow_scope(caplog: pytest.LogCaptureFixture) -> None:
    """Narrow guard warns only on rmtree/os.system/destructive SQL, not subprocess/unlink."""
    src = (
        "import os, shutil, subprocess\n"
        "from pathlib import Path\n\n"
        "def wipe_dir(n: int, p: Path) -> int:\n"
        "    if n > 0:\n"
        "        shutil.rmtree(p)\n"
        "        return 1\n"
        "    return 0\n\n"
        "def drop_sql(n: int) -> str:\n"
        "    if n > 0:\n"
        "        return 'DROP TABLE users'\n"
        "    return ''\n\n"
        "def run_cli(n: int, f: Path) -> int:\n"
        "    if n > 0:\n"
        "        f.unlink(missing_ok=True)\n"
        "        return subprocess.run(['echo']).returncode + 1\n"
        "    return 0\n"
    )
    muts, _ = MutantGenerator(operators=(BoundaryCompareSwap(),)).generate_for_source(
        src, "src/ops.py", [5, 11, 16]
    )
    by_line = {m.mutant.line_no: m for m in muts}
    assert by_line[5].unsafe_side_effects == ["shutil.rmtree"]
    assert by_line[11].unsafe_side_effects == ["SQL DROP TABLE"]
    assert by_line[16].unsafe_side_effects == []

    fake_sandbox = MagicMock()
    fake_sandbox.is_local = True
    fake_sandbox.run_pytest.return_value = SandboxExecutionOutput(
        result=SandboxResult(exit_code=1, failed_count=1, duration_ms=5),
        raw_failures=[{"test_name": "tests/test_ops.py::test_wipe", "message": "killed"}],
    )

    caplog.set_level("WARNING")
    default_sum = MutantRunner(DiffGuardConfig(mutation_workers=1, skip_unsafe_local=False)).run(
        mutants=muts,
        sandbox=fake_sandbox,
        selected_tests=["tests/test_ops.py::test_wipe"],
    )
    assert len(default_sum.unsafe_warnings) == 2
    assert any("shutil.rmtree" in w for w in default_sum.unsafe_warnings)
    assert any("DROP TABLE" in w for w in default_sum.unsafe_warnings)
    assert default_sum.unsafe_skipped == 0
    assert default_sum.killed == 3

    skip_sum = MutantRunner(DiffGuardConfig(mutation_workers=1, skip_unsafe_local=True)).run(
        mutants=muts,
        sandbox=fake_sandbox,
        selected_tests=["tests/test_ops.py::test_wipe"],
    )
    assert skip_sum.unsafe_skipped == 2
    assert skip_sum.killed == 1
    assert len(skip_sum.unsafe_warnings) == 2


@pytest.mark.asyncio
async def test_mcp_check_diff_on_demand_local_coverage_and_turn2_reuse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MCP default runs on-demand local coverage, avoids unrelated tests, and reuses CallGraph."""
    from diffguard.impact.call_graph import clear_call_graph_mem_cache

    clear_call_graph_mem_cache()
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "dev@example.com")
    _git(tmp_path, "config", "user.name", "Dev")

    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "mod_a.py").write_text(
        "def check_limit(x: int) -> bool:\n    return x > 10\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "mod_b.py").write_text(
        "def unrelated() -> int:\n    return 42\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_mod_a.py").write_text(
        "from src.mod_a import check_limit\n\n"
        "def test_check_limit_high():\n    assert check_limit(20) is True\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_mod_b.py").write_text(
        "from src.mod_b import unrelated\n\ndef test_unrelated():\n    assert unrelated() == 42\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "base")

    (tmp_path / "src" / "mod_a.py").write_text(
        "def check_limit(x: int) -> bool:\n    return x >= 10\n",
        encoding="utf-8",
    )

    build_calls = 0
    orig_build = CallGraphEngine.build

    def _spy_build(self, repo_path, cache_path=None):
        nonlocal build_calls
        build_calls += 1
        return orig_build(self, repo_path, cache_path=cache_path)

    executed_target_lists: list[list[str] | None] = []
    orig_run_async = LocalSandboxRunner.run_pytest_async

    async def _spy_run_async(self, **kwargs):
        executed_target_lists.append(kwargs.get("tests"))
        return await orig_run_async(self, **kwargs)

    monkeypatch.setattr(CallGraphEngine, "build", _spy_build)
    monkeypatch.setattr(LocalSandboxRunner, "run_pytest_async", _spy_run_async)

    server = DiffGuardMCPServer(default_repo_path=tmp_path, config=DiffGuardConfig())
    turn1 = await server.call_tool_async(
        "diffguard_check_diff",
        {
            "repo_path": str(tmp_path),
            "working_tree": True,
            "max_mutants": 6,
            "time_budget_sec": 30,
            "mutation_workers": 2,
        },
    )
    assert build_calls == 1
    assert turn1["recall_confidence"] == "ON_DEMAND_LOCAL"
    assert turn1["rts"]["fallback_full_run"] is False
    assert turn1["truncated"] is False
    assert turn1["mutation"] is not None
    assert turn1["mutation"]["mutation_score"] is not None
    assert (tmp_path / ".diffguard" / "index.db").is_file()
    for targets in executed_target_lists:
        assert targets is not None
        assert all("test_mod_b" not in t for t in targets)

    # Turn 2: edit ONLY test_mod_a.py -> CallGraph must reuse cached instance (0 rebuilds).
    (tmp_path / "tests" / "test_mod_a.py").write_text(
        "from src.mod_a import check_limit\n\n"
        "def test_check_limit_high():\n    assert check_limit(20) is True\n\n"
        "def test_check_limit_boundary():\n"
        "    assert check_limit(10) is True\n"
        "    assert check_limit(9) is False\n",
        encoding="utf-8",
    )
    turn2 = await server.call_tool_async(
        "diffguard_check_diff",
        {
            "repo_path": str(tmp_path),
            "working_tree": True,
            "max_mutants": 6,
            "time_budget_sec": 30,
        },
    )
    assert build_calls == 1
    assert turn2["recall_confidence"] == "ON_DEMAND_LOCAL"
    assert turn2["truncated"] is False
    assert turn2["mutation"]["mutation_score"] is not None
    assert turn2["mutation"]["mutation_score"] >= turn1["mutation"]["mutation_score"]


@pytest.mark.asyncio
async def test_mcp_check_diff_no_coverage_boundary_never_runs_full_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When no related test matches, MCP returns NO_COVERAGE with 0 pytest subprocess calls."""
    from diffguard.impact.call_graph import clear_call_graph_mem_cache

    clear_call_graph_mem_cache()
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "dev@example.com")
    _git(tmp_path, "config", "user.name", "Dev")

    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "orphan.py").write_text(
        "def gate(n: int) -> bool:\n    return n > 5\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_unrelated.py").write_text(
        "def test_unrelated():\n    assert True\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "base")

    (tmp_path / "src" / "orphan.py").write_text(
        "def gate(n: int) -> bool:\n    return n >= 5\n",
        encoding="utf-8",
    )

    pytest_calls = 0

    async def _fail_if_called(self, **kwargs):
        nonlocal pytest_calls
        pytest_calls += 1
        raise AssertionError("run_pytest_async must NOT be called on NO_COVERAGE boundary")

    monkeypatch.setattr(LocalSandboxRunner, "run_pytest_async", _fail_if_called)

    server = DiffGuardMCPServer(default_repo_path=tmp_path, config=DiffGuardConfig())
    payload = await server.call_tool_async(
        "diffguard_check_diff",
        {
            "repo_path": str(tmp_path),
            "working_tree": True,
            "max_mutants": 6,
            "time_budget_sec": 30,
        },
    )
    assert pytest_calls == 0
    assert payload["recall_confidence"] == "NO_COVERAGE"
    assert payload["gate_status"] != "PASS"
    assert payload["truncated"] is False
    assert payload["rts"]["fallback_full_run"] is False
    assert payload["mutation"] is not None
    assert payload["mutation"]["mutation_score"] == 0.0
    assert payload["mutation"]["no_coverage"] >= 1
    assert all(m["kill_hint"] for m in payload["mutation"]["no_coverage_mutants"])
    assert any("NO_COVERAGE" in r for r in payload["summary_reasons"])


@pytest.mark.asyncio
async def test_on_demand_prioritizes_changed_test_and_falls_back_from_cov_context_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ON_DEMAND_LOCAL picks only changed test file and retries without cov_context on timeout."""
    from diffguard.impact.call_graph import clear_call_graph_mem_cache

    # Explicitly disable Phase 2 FAST_ADDED_NODEIDS so this test exercises the whole-file
    # `cov_context` timeout retry path (single-func test edits otherwise use the fast path).
    monkeypatch.setenv("DIFFGUARD_DISABLE_FAST_PATH", "1")
    clear_call_graph_mem_cache()
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "dev@example.com")
    _git(tmp_path, "config", "user.name", "Dev")

    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "alpha.py").write_text(
        "def f(x: int) -> bool:\n    return x > 0\n", encoding="utf-8"
    )
    (tmp_path / "src" / "beta.py").write_text(
        "def g(x: int) -> bool:\n    return x < 10\n", encoding="utf-8"
    )
    (tmp_path / "tests" / "test_alpha.py").write_text(
        "from src.alpha import f\n\ndef test_f():\n    assert f(1) is True\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_beta.py").write_text(
        "from src.beta import g\n\ndef test_g():\n    assert g(1) is True\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "base")

    # Modify both alpha.py & beta.py, but edit ONLY tests/test_alpha.py.
    (tmp_path / "src" / "alpha.py").write_text(
        "def f(x: int) -> bool:\n    return x >= 0\n", encoding="utf-8"
    )
    (tmp_path / "src" / "beta.py").write_text(
        "def g(x: int) -> bool:\n    return x <= 10\n", encoding="utf-8"
    )
    (tmp_path / "tests" / "test_alpha.py").write_text(
        "from src.alpha import f\n\ndef test_f():\n    assert f(0) is True\n",
        encoding="utf-8",
    )

    cov_calls: list[tuple[list[str] | None, bool]] = []
    orig_run_async = LocalSandboxRunner.run_pytest_async

    async def _timeout_first_cov(self, **kwargs):
        if kwargs.get("collect_coverage"):
            ctx_flag = bool(kwargs.get("cov_context", True))
            cov_calls.append((kwargs.get("tests"), ctx_flag))
            if ctx_flag:
                return SandboxExecutionOutput(
                    result=SandboxResult(exit_code=124, timed_out=True, duration_ms=10000),
                )
        return await orig_run_async(self, **kwargs)

    monkeypatch.setattr(LocalSandboxRunner, "run_pytest_async", _timeout_first_cov)

    server = DiffGuardMCPServer(default_repo_path=tmp_path, config=DiffGuardConfig())
    payload = await server.call_tool_async(
        "diffguard_check_diff",
        {
            "repo_path": str(tmp_path),
            "working_tree": True,
            "max_mutants": 4,
            "time_budget_sec": 30,
        },
    )
    assert payload["recall_confidence"] == "ON_DEMAND_LOCAL"
    # First call tried ONLY changed test file (not test_beta.py) with cov_context=True,
    # timed out, then retried with cov_context=False and succeeded.
    assert cov_calls == [
        (["tests/test_alpha.py"], True),
        (["tests/test_alpha.py"], False),
    ]
    assert payload["incremental_line_coverage"] is not None
    assert payload["baseline_failures"] == []


@pytest.mark.asyncio
async def test_mcp_exposes_version_package_path_and_no_applicable_mutants_signal(
    tmp_path: Path,
) -> None:
    """MCP responses include version/package path and honest NO_APPLICABLE_MUTANTS hints."""
    import diffguard
    from diffguard.impact.call_graph import clear_call_graph_mem_cache
    from diffguard.pipeline.gate import GateEvaluator
    from diffguard.reporters.markdown import render_markdown_report

    clear_call_graph_mem_cache()
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "dev@example.com")
    _git(tmp_path, "config", "user.name", "Dev")

    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "fmt.py").write_text(
        "def render(fn, x):\n    fn(\n        x,\n    )\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_fmt.py").write_text(
        "from src.fmt import render\n"
        "def test_render():\n"
        "    seen = []\n"
        "    render(lambda v, **kw: seen.append((v, kw)), 1)\n"
        "    assert seen == [(1, {})]\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "base")

    # Kwargs-only diff: 0 AST mutation candidates, with test updated for new kwargs behavior.
    (tmp_path / "src" / "fmt.py").write_text(
        "def render(fn, x):\n    fn(\n        x,\n        word_wrap=True,\n    )\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_fmt.py").write_text(
        "from src.fmt import render\n"
        "def test_render():\n"
        "    seen = []\n"
        "    render(lambda v, **kw: seen.append((v, kw)), 1)\n"
        "    assert seen == [(1, {'word_wrap': True})]\n",
        encoding="utf-8",
    )

    server = DiffGuardMCPServer(default_repo_path=tmp_path, config=DiffGuardConfig())
    expected_pkg = str(Path(diffguard.__file__).resolve()) if diffguard.__file__ else ""

    hints = await server.call_tool_async(
        "diffguard_mutation_hints",
        {"repo_path": str(tmp_path), "working_tree": True},
    )
    assert hints["diffguard_version"] == diffguard.get_diffguard_version()
    assert hints["package_path"] == expected_pkg
    assert hints["total_candidate_mutants"] == 0
    assert hints["mutation_status"] == "NO_APPLICABLE_MUTANTS"
    assert hints["semantic_blind_spot_hint"]
    assert "NO_APPLICABLE_MUTANTS" in hints["semantic_blind_spot_hint"]

    chk = await server.call_tool_async(
        "diffguard_check_diff",
        {
            "repo_path": str(tmp_path),
            "working_tree": True,
            "max_mutants": 6,
            "time_budget_sec": 30,
        },
    )
    assert chk["diffguard_version"] == diffguard.get_diffguard_version()
    assert chk["package_path"] == expected_pkg
    assert chk["mutation"] is None
    assert chk["mutation_status"] == "NO_APPLICABLE_MUTANTS"
    assert chk["semantic_blind_spot_hint"]
    assert any("NO_APPLICABLE_MUTANTS" in r for r in chk["summary_reasons"])

    # Verify GateEvaluator + Markdown report surface NO_APPLICABLE_MUTANTS cleanly.
    from diffguard.models.pipeline import GateStatus, GateVerdict, ImpactResult

    status, reasons = GateEvaluator().evaluate(
        baseline_passed=True,
        incremental_line_coverage=1.0,
        incremental_branch_coverage=1.0,
        mutation_summary=None,
        suspected_bugs=[],
        changed_files=["src/fmt.py"],
        recall_confidence="ON_DEMAND_LOCAL",
        truncated=False,
    )
    assert status == GateStatus.PASS
    assert any("NO_APPLICABLE_MUTANTS" in r for r in reasons)
    md = render_markdown_report(
        GateVerdict(
            run_id="t0",
            status=status,
            impact=ImpactResult(
                selected_tests=[],
                selection_reasons=[],
                total_tests_in_repo=1,
                fallback_full_run=False,
                recall_confidence="ON_DEMAND_LOCAL",
                reduction_ratio=0.0,
            ),
            recall_confidence="ON_DEMAND_LOCAL",
            mutation_summary=None,
            summary_reasons=reasons,
        )
    )
    assert "NO_APPLICABLE_MUTANTS" in md


@pytest.mark.asyncio
async def test_v23_warm_turn_skips_cov_context_injects_new_nodeid_no_cache_skip(
    tmp_path: Path,
) -> None:
    """Warm turn uses cov_context=False, prioritizes new test nodeid, and never skips execution."""
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "dev@example.com")
    _git(tmp_path, "config", "user.name", "Dev")

    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    src_file = tmp_path / "src" / "calc.py"
    test_file = tmp_path / "tests" / "test_calc.py"
    src_file.write_text("def check(x: int) -> int:\n    return 0\n", encoding="utf-8")
    test_file.write_text(
        "from src.calc import check\n\n"
        "def helper_base() -> int:\n"
        "    return 10\n\n"
        "def test_basic() -> None:\n"
        "    assert check(20) == 1\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "base")

    # Introduce boundary diff: `x > 10` (test_basic kills ReturnNone/Eq maybe, survives Gt->GtE)
    src_file.write_text(
        "def check(x: int) -> int:\n    if x > 10:\n        return 1\n    return 0\n",
        encoding="utf-8",
    )
    server = DiffGuardMCPServer(
        default_repo_path=tmp_path,
        config=DiffGuardConfig(src_dir="src", mutation_workers=1),
    )

    # Turn 1 (cold small file): cov_context=True warms IndexStore + kills some mutants.
    t1 = await server.call_tool_async(
        "diffguard_check_diff",
        {"repo_path": str(tmp_path), "working_tree": True, "max_mutants": 12},
    )
    assert t1["cov_context_used"] is True
    assert t1["cached_killed_total"] == 0
    assert t1["mutation"]["killed"] >= 1
    assert t1["mutation"]["survived"] >= 1
    t1_killed = t1["mutation"]["killed"]

    # Turn 2 (warm): add a boundary test killing `x > 10 -> x >= 10` and `x > 10 -> x > 11`.
    test_file.write_text(
        test_file.read_text(encoding="utf-8")
        + "\ndef test_new_fix() -> None:\n"
        + "    assert check(helper_base()) == 0\n"
        + "    assert check(11) == 1\n",
        encoding="utf-8",
    )
    t2 = await server.call_tool_async(
        "diffguard_check_diff",
        {"repo_path": str(tmp_path), "working_tree": True, "max_mutants": 12},
    )
    assert t2["cov_context_used"] is False
    assert t2["cached_killed_total"] == 0
    assert t2["mutation"]["killed"] > t1_killed
    assert t2["mutation"]["survived"] == 0

    # Turn 3 (append unrelated test): all mutants still re-execute (cached_killed_total == 0).
    t2_killed = t2["mutation"]["killed"]
    test_file.write_text(
        test_file.read_text(encoding="utf-8")
        + "\ndef test_unrelated_ok() -> None:\n    assert True\n",
        encoding="utf-8",
    )
    t3 = await server.call_tool_async(
        "diffguard_check_diff",
        {"repo_path": str(tmp_path), "working_tree": True, "max_mutants": 12},
    )
    assert t3["cov_context_used"] is False
    assert t3["cached_killed_total"] == 0
    assert t3["mutation"]["killed"] == t2_killed
    assert t3["test_exemplars"] == []
    assert "test_exemplars_note" not in t3


def test_v23_test_exemplars_priority_parametrize_fold_and_cap(tmp_path: Path) -> None:
    """`build_code_test_exemplars` folds long parametrize lists and stays <= 1,200 chars."""
    from diffguard.mcp.server import (
        _rank_exemplar_candidate_files,
        build_code_test_exemplars,
    )

    (tmp_path / "tests").mkdir()
    real_test = tmp_path / "tests" / "test_real.py"
    other_test = tmp_path / "tests" / "test_other.py"
    big_items = ", ".join(f"({i}, {i * 2})" for i in range(15))
    real_test.write_text(
        "import pytest\n\n"
        f"@pytest.mark.parametrize('x,expected', [{big_items}])\n"
        "def test_target_func(x, expected, monkeypatch):\n"
        "    monkeypatch.setenv('FLAG', '1')\n"
        "    assert target_func(x) == expected\n\n"
        "def test_long_second(tmp_path):\n"
        + "".join(f"    v_{i} = {i}\n" for i in range(80))
        + "    assert v_0 == 0\n",
        encoding="utf-8",
    )
    other_test.write_text("def test_other():\n    assert True\n", encoding="utf-8")

    ranked = _rank_exemplar_candidate_files(
        tmp_path,
        selected_tests=["tests/test_real.py::test_target_func", "tests/test_real.py::test_other"],
        index_covering_files=["tests/test_other.py"],
        recommended_files=["tests/test_missing_fallback.py"],
    )
    assert ranked[0] == "tests/test_real.py"
    assert "tests/test_missing_fallback.py" not in ranked

    exemplars = build_code_test_exemplars(
        tmp_path, ranked, ["MyCls.target_func"], max_exemplars=2, max_total_chars=1200
    )
    assert len(exemplars) >= 1
    assert exemplars[0]["test_node_id"] == "tests/test_real.py::test_target_func"
    assert "truncated (15 total)" in exemplars[0]["code"]
    assert sum(len(e["code"]) for e in exemplars) <= 1200


def test_v23_deleted_logic_alerts_hits_and_non_false_positives(tmp_path: Path) -> None:
    """Detect removed bool clause & removed guard; do not flag refactors or pure additions."""
    from diffguard.diff_engine.context import DiffContext
    from diffguard.diff_engine.deleted_logic import detect_deleted_logic_alerts

    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "dev@example.com")
    _git(tmp_path, "config", "user.name", "Dev")

    (tmp_path / "src").mkdir()
    mod = tmp_path / "src" / "logic.py"
    mod.write_text(
        "def parse(tok, flag):\n"
        "    if tok is None or not tok or '===' in tok:\n"
        "        return None\n"
        "    try:\n"
        "        return int(tok)\n"
        "    except ValueError:\n"
        "        return -1\n\n"
        "def order(items, seen):\n"
        "    s = set(items)\n"
        "    s.difference_update(seen)\n"
        "    return list(s)\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "base")

    mod.write_text(
        "def parse(tok, flag):\n"
        "    if tok is None or not tok:\n"
        "        return None\n"
        "    return int(tok)\n\n"
        "def order(items, seen):\n"
        "    s = dict.fromkeys(items)\n"
        "    for x in seen:\n"
        "        s.pop(x, None)\n"
        "    return list(s)\n",
        encoding="utf-8",
    )
    ctx = DiffContext.build(tmp_path, base_ref="HEAD", working_tree=True)
    alerts = detect_deleted_logic_alerts(tmp_path, ctx, max_alerts=3)
    kinds = [a["kind"] for a in alerts]
    assert "removed_bool_clause" in kinds
    assert "removed_guard" in kinds
    assert any("'===' in tok" in a["removed_snippet"] for a in alerts)
    assert any("except ValueError" in a["removed_snippet"] for a in alerts)
    assert not any(
        "dict.fromkeys" in a["removed_snippet"] or "set(" in a["removed_snippet"] for a in alerts
    )


async def test_v231_mutation_hints_cold_repo_returns_test_exemplars_and_note(
    tmp_path: Path,
) -> None:
    """`diffguard_mutation_hints` returns exemplars + note on cold repo without pytest."""
    from diffguard.mcp.server import TEST_EXEMPLARS_NOTE

    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "dev@example.com")
    _git(tmp_path, "config", "user.name", "Dev")

    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    calc = tmp_path / "src" / "calc.py"
    calc.write_text("def clamp(x):\n    return 0 if x < 0 else x\n", encoding="utf-8")
    (tmp_path / "tests" / "test_calc.py").write_text(
        "from src.calc import clamp\n\n"
        "def test_clamp_basic(monkeypatch):\n"
        "    assert clamp(5) == 5\n"
        "    assert clamp(-1) == 0\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "base")

    calc.write_text("def clamp(x):\n    return 0 if x <= 0 else x\n", encoding="utf-8")

    server = DiffGuardMCPServer(default_repo_path=tmp_path, config=DiffGuardConfig())
    # Default `include_exemplars=False`: must omit exemplars and note.
    hints_default = await server.call_tool_async(
        "diffguard_mutation_hints",
        {
            "repo_path": str(tmp_path),
            "working_tree": True,
            "target_test_files": ["tests/test_calc.py"],
        },
    )
    assert "test_exemplars" not in hints_default
    assert "test_exemplars_note" not in hints_default
    assert not (tmp_path / ".diffguard" / "index.db").exists()

    # Opt-in `include_exemplars=True`: returns real exemplars + note on cold repo.
    hints = await server.call_tool_async(
        "diffguard_mutation_hints",
        {
            "repo_path": str(tmp_path),
            "working_tree": True,
            "target_test_files": ["tests/test_calc.py"],
            "include_exemplars": True,
        },
    )
    exemplars = hints["test_exemplars"]
    assert exemplars
    assert exemplars[0]["file_path"] == "tests/test_calc.py"
    total_chars = sum(len(e["code"]) for e in exemplars)
    assert 0 < total_chars <= 1200
    assert hints["test_exemplars_note"] == TEST_EXEMPLARS_NOTE
    assert not (tmp_path / ".diffguard" / "index.db").exists()


async def test_v231_mutation_hints_static_symbol_discovery_without_target_test_files(
    tmp_path: Path,
) -> None:
    """Without target_test_files, opt-in static symbol scan locates non-co-named test file."""
    from diffguard.mcp.server import TEST_EXEMPLARS_NOTE

    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "dev@example.com")
    _git(tmp_path, "config", "user.name", "Dev")

    (tmp_path / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "tests").mkdir()
    eng = tmp_path / "src" / "pkg" / "_internal_engine.py"
    eng.write_text(
        "def normalize_token(raw):\n    return raw.strip() if raw else ''\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_other.py").write_text(
        "def test_unrelated():\n    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_pipeline_tokens.py").write_text(
        "from src.pkg._internal_engine import normalize_token\n\n"
        "def test_tokens_trimmed():\n"
        "    assert normalize_token('  abc ') == 'abc'\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "base")

    eng.write_text(
        "def normalize_token(raw):\n    return raw.strip().lower() if raw else ''\n",
        encoding="utf-8",
    )

    server = DiffGuardMCPServer(default_repo_path=tmp_path, config=DiffGuardConfig())
    # Default omits exemplars.
    hints_default = await server.call_tool_async(
        "diffguard_mutation_hints",
        {"repo_path": str(tmp_path), "working_tree": True},
    )
    assert "test_exemplars" not in hints_default
    assert "test_exemplars_note" not in hints_default

    hints = await server.call_tool_async(
        "diffguard_mutation_hints",
        {"repo_path": str(tmp_path), "working_tree": True, "include_exemplars": True},
    )
    exemplars = hints["test_exemplars"]
    assert exemplars
    assert exemplars[0]["file_path"] == "tests/test_pipeline_tokens.py"
    assert sum(len(e["code"]) for e in exemplars) <= 1200
    assert hints["test_exemplars_note"] == TEST_EXEMPLARS_NOTE
    assert not (tmp_path / ".diffguard" / "index.db").exists()


def _init_minimal_repo(repo: Path, files: dict[str, str]) -> None:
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


@pytest.mark.asyncio
async def test_v24_p0_same_line_identical_expr_no_warm_cache_false_pass(
    tmp_path: Path,
) -> None:
    """Counterexample 1: `(x > 0, x > 0)` testing only `[0]` must WARN on cold, warm, and clean."""
    base = {
        "src/app.py": "def flags(x):\n    return (False, False)\n",
        "tests/test_app.py": (
            "from app import flags\n\ndef test_flags():\n    assert flags(0)[0] is False\n"
        ),
    }
    diff_src = "def flags(x):\n    return (x > 0, x > 0)\n"

    r_main = tmp_path / "main"
    _init_minimal_repo(r_main, base)
    (r_main / "src" / "app.py").write_text(diff_src, encoding="utf-8")
    srv = DiffGuardMCPServer(default_repo_path=r_main)
    cold = await srv.call_tool_async(
        "diffguard_check_diff", {"repo_path": str(r_main), "working_tree": True}
    )
    warm = await srv.call_tool_async(
        "diffguard_check_diff", {"repo_path": str(r_main), "working_tree": True}
    )

    r_clean = tmp_path / "clean"
    _init_minimal_repo(r_clean, base)
    (r_clean / "src" / "app.py").write_text(diff_src, encoding="utf-8")
    srv_clean = DiffGuardMCPServer(default_repo_path=r_clean)
    clean = await srv_clean.call_tool_async(
        "diffguard_check_diff", {"repo_path": str(r_clean), "working_tree": True}
    )

    for res in (cold, warm, clean):
        assert res["verdict"] == "WARN"
        assert res["cached_killed_total"] == 0
        assert res["incremental_line_coverage"] == 1.0
        assert res["incremental_branch_coverage"] is None
        assert res["mutation"]["killed"] == 2
        assert res["mutation"]["survived"] == 1


@pytest.mark.asyncio
async def test_v24_p0_conftest_change_invalidates_and_marks_partial_scope(
    tmp_path: Path,
) -> None:
    """Counterexample 2: editing `tests/conftest.py` invalidates verdict and flags scope."""
    base = {
        "src/app.py": "def is_pos(x):\n    return False\n",
        "tests/conftest.py": "import pytest\n\n@pytest.fixture\ndef sample_x():\n    return 0\n",
        "tests/test_app.py": (
            "from app import is_pos\n\n"
            "def test_is_pos(sample_x):\n"
            "    assert is_pos(sample_x) is False\n"
        ),
    }
    diff_src = "def is_pos(x):\n    return x > 0\n"
    conftest_minus_one = "import pytest\n\n@pytest.fixture\ndef sample_x():\n    return -1\n"

    r_main = tmp_path / "main"
    _init_minimal_repo(r_main, base)
    (r_main / "src" / "app.py").write_text(diff_src, encoding="utf-8")
    srv = DiffGuardMCPServer(default_repo_path=r_main)
    cold = await srv.call_tool_async(
        "diffguard_check_diff", {"repo_path": str(r_main), "working_tree": True}
    )
    assert cold["verdict"] == "PASS"
    assert cold["cached_killed_total"] == 0
    assert cold["mutation"]["killed"] == 2
    assert cold["mutation"]["survived"] == 0

    (r_main / "tests" / "conftest.py").write_text(conftest_minus_one, encoding="utf-8")
    warm = await srv.call_tool_async(
        "diffguard_check_diff", {"repo_path": str(r_main), "working_tree": True}
    )

    r_clean = tmp_path / "clean"
    _init_minimal_repo(r_clean, base)
    (r_clean / "src" / "app.py").write_text(diff_src, encoding="utf-8")
    (r_clean / "tests" / "conftest.py").write_text(conftest_minus_one, encoding="utf-8")
    srv_clean = DiffGuardMCPServer(default_repo_path=r_clean)
    clean = await srv_clean.call_tool_async(
        "diffguard_check_diff", {"repo_path": str(r_clean), "working_tree": True}
    )

    for res in (warm, clean):
        assert res["verdict"] == "WARN"
        assert res["cached_killed_total"] == 0
        assert res["mutation"]["killed"] == 1
        assert res["mutation"]["survived"] == 1
        assert any("conftest.py" in r for r in res["summary_reasons"])

    # When conftest.py changes without breaking local mutants, on-demand mode must return PARTIAL.
    r_partial = tmp_path / "partial"
    _init_minimal_repo(r_partial, base)
    (r_partial / "src" / "app.py").write_text(diff_src, encoding="utf-8")
    (r_partial / "tests" / "conftest.py").write_text(
        "import pytest\n\n@pytest.fixture\ndef sample_x():\n    return 0  # touched\n",
        encoding="utf-8",
    )
    srv_partial = DiffGuardMCPServer(default_repo_path=r_partial)
    partial_res = await srv_partial.call_tool_async(
        "diffguard_check_diff", {"repo_path": str(r_partial), "working_tree": True}
    )
    assert partial_res["verdict"] == "PARTIAL"
    assert any("PARTIAL_LOCAL_SCOPE" in r for r in partial_res["summary_reasons"])
    assert any("conftest.py" in r for r in partial_res["summary_reasons"])


@pytest.mark.asyncio
async def test_v24_p0_historical_routes_never_whitewash_zero_coverage(
    tmp_path: Path,
) -> None:
    """Counterexample 3: changing test body to `assert True` reports 0% cov & no_coverage."""
    base = {
        "src/app.py": "def is_pos(x):\n    return False\n",
        "tests/test_app.py": (
            "from app import is_pos\n\ndef test_is_pos():\n    assert is_pos(0) is False\n"
        ),
    }
    diff_src = "def is_pos(x):\n    return x > 0\n"
    empty_test = "from app import is_pos\n\ndef test_is_pos():\n    assert True\n"

    r_main = tmp_path / "main"
    _init_minimal_repo(r_main, base)
    (r_main / "src" / "app.py").write_text(diff_src, encoding="utf-8")
    srv = DiffGuardMCPServer(default_repo_path=r_main)
    cold = await srv.call_tool_async(
        "diffguard_check_diff", {"repo_path": str(r_main), "working_tree": True}
    )
    assert cold["verdict"] == "PASS"
    assert cold["incremental_line_coverage"] == 1.0
    assert cold["incremental_branch_coverage"] is None

    (r_main / "tests" / "test_app.py").write_text(empty_test, encoding="utf-8")
    warm = await srv.call_tool_async(
        "diffguard_check_diff", {"repo_path": str(r_main), "working_tree": True}
    )

    r_clean = tmp_path / "clean"
    _init_minimal_repo(r_clean, base)
    (r_clean / "src" / "app.py").write_text(diff_src, encoding="utf-8")
    (r_clean / "tests" / "test_app.py").write_text(empty_test, encoding="utf-8")
    srv_clean = DiffGuardMCPServer(default_repo_path=r_clean)
    clean = await srv_clean.call_tool_async(
        "diffguard_check_diff", {"repo_path": str(r_clean), "working_tree": True}
    )

    for res in (warm, clean):
        assert res["verdict"] == "FAIL"
        assert res["cached_killed_total"] == 0
        assert res["incremental_line_coverage"] == 0.0
        assert res["incremental_branch_coverage"] is None
        assert res["uncovered_lines_by_file"] == {"src/app.py": [2]}
        assert res["mutation"]["no_coverage"] == 2
        assert res["mutation"]["survived"] == 0


@pytest.mark.asyncio
async def test_v24_p0_entry_deadline_truncates_promptly_without_floor_overrun(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Entry deadline bounds total run time and never inflates sandbox timeouts to 5s/8s floors."""
    import time as time_mod

    base = {
        "src/app.py": "def is_pos(x):\n    return False\n",
        "tests/test_app.py": (
            "from app import is_pos\n\ndef test_is_pos():\n    assert is_pos(0) is False\n"
        ),
    }
    r_tight = tmp_path / "tight"
    _init_minimal_repo(r_tight, base)
    (r_tight / "src" / "app.py").write_text("def is_pos(x):\n    return x > 0\n", encoding="utf-8")

    srv = DiffGuardMCPServer(default_repo_path=r_tight, config=DiffGuardConfig(mutation_workers=1))
    t0 = time_mod.monotonic()
    tight_res = await srv.call_tool_async(
        "diffguard_check_diff",
        {"repo_path": str(r_tight), "working_tree": True, "time_budget_sec": 0.05},
    )
    elapsed = time_mod.monotonic() - t0
    assert elapsed < 3.0
    assert tight_res["truncated"] is True
    assert tight_res["gate_status"] == "PARTIAL"
    assert any("TIME_BUDGET_TRUNCATED" in r for r in tight_res["summary_reasons"])

    # Verify passed timeout_sec never exceeds remaining budget (no 5s/8s hardcoded floor).
    r_spy = tmp_path / "spy"
    _init_minimal_repo(r_spy, base)
    (r_spy / "src" / "app.py").write_text("def is_pos(x):\n    return x > 0\n", encoding="utf-8")

    seen_timeouts: list[float | None] = []
    orig_run_async = LocalSandboxRunner.run_pytest_async

    async def _spy_run_async(self, **kwargs):
        seen_timeouts.append(kwargs.get("timeout_sec"))
        return await orig_run_async(self, **kwargs)

    monkeypatch.setattr(LocalSandboxRunner, "run_pytest_async", _spy_run_async)
    srv_spy = DiffGuardMCPServer(
        default_repo_path=r_spy, config=DiffGuardConfig(mutation_workers=1)
    )
    await srv_spy.call_tool_async(
        "diffguard_check_diff",
        {"repo_path": str(r_spy), "working_tree": True, "time_budget_sec": 1.5},
    )
    assert seen_timeouts
    for t_val in seen_timeouts:
        assert t_val is not None
        assert t_val <= 1.5
