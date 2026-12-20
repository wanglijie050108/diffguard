"""Comprehensive unit & integration tests for focused developer-first DiffGuard architecture."""

import concurrent.futures
import io
import json
import os
import py_compile
import subprocess
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from diffguard.agent import ControlledHealingAgent, ModelRouter
from diffguard.agent.llm_client import BaseLLMClient, LLMResponse, estimate_cost_usd
from diffguard.cli.main import app as cli_app
from diffguard.config import DiffGuardConfig
from diffguard.context.slicer import ContextBundle
from diffguard.diff_engine import enrich_file_diffs, parse_repo_diff
from diffguard.impact import CallGraphEngine, CoverageMapIndex, ImpactSelector
from diffguard.mcp import run_mcp_stdio_server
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
from diffguard.reporters.patch_exporter import export_test_patch
from diffguard.sandbox import DockerSandboxRunner, LocalSandboxRunner
from diffguard.sandbox.runner import SandboxExecutionOutput
from diffguard.utils import (
    detect_repo_src_dir,
    merge_generated_tests_non_destructively,
    resolve_target_python,
    resolve_target_test_path,
)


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


class _ScriptedLLM(BaseLLMClient):
    def __init__(self, payloads: list[str]) -> None:
        self.payloads = list(payloads)
        self.calls: list[str] = []

    async def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        model: str,
        temperature: float = 0.0,
    ) -> LLMResponse:
        self.calls.append(model)
        raw = self.payloads.pop(0)
        return LLMResponse(
            content=raw,
            model=model,
            prompt_tokens=200,
            completion_tokens=100,
            estimated_cost_usd=0.0005,
        )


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
    # Pre-compile a .pyc file in __pycache__ to prove our SourceFileLoader.get_code hook
    # overrides bytecode cache cleanly without modifying host files!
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

    cfg = DiffGuardConfig(sandbox_mode="local", src_dir="src")
    with LocalSandboxRunner(tmp_path, cfg) as sandbox:
        # 1. Mutated override must fail test (proving mutated code ran despite cached .pyc!)
        mut_out = sandbox.run_pytest(
            tests=["tests/test_engine.py"],
            file_overrides={"src/engine.py": "def compute(x: int) -> int:\n    return x - 999\n"},
            fail_fast=True,
        )
        assert mut_out.result.exit_code != 0

        # 2. Immediate clean run must pass (host repo & .pyc untouched!)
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

    # Line 3 mutants were uncovered -> 0 subprocess calls, marked NO_COVERAGE in 0ms!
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

    # Line 2 mutants ran ONLY the 2 exact line-covering tests (NOT the 50 selected_tests!),
    # with direct unit test `tests/test_f.py::test_line2` prioritized FIRST for `pytest -x`!
    for targets in called_tests_list:
        assert targets == ["tests/test_f.py::test_line2", "tests/test_integration.py::test_slow"]


@pytest.mark.asyncio
async def test_zero_config_flat_package_autodetect_self_warming_cache_and_fast_mode(
    tmp_path: Path,
) -> None:
    """Flat-layout repo auto-detects src_dir, self-warms RTS cache, and supports --fast."""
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

    # Uncommitted edit to myhttp/client.py
    (tmp_path / "myhttp" / "client.py").write_text(
        "def status_ok(code: int) -> bool:\n    return 200 <= code <= 299\n",
        encoding="utf-8",
    )

    # 1. `--fast` mode on cold repo (no coverage_map.json yet) skips full-suite fallback!
    orch = PipelineOrchestrator(config=DiffGuardConfig(sandbox_mode="local"))
    fast_verdict = await orch.run(
        RunConfig(
            repo_path=tmp_path,
            base_ref="HEAD",
            working_tree=True,
            fast_static_only=True,
            no_ai=True,
        )
    )
    assert fast_verdict.impact.fallback_full_run is False
    assert fast_verdict.impact.selected_tests == ["tests/test_client.py::test_status"]
    assert not CoverageMapIndex.default_cache_path(tmp_path).is_file()

    # 2. Normal Run #1 (cold dirty working tree) updates `.diffguard/index.db` WITHOUT
    # polluting `coverage_map.json` stamped with HEAD!
    v1 = await orch.run(
        RunConfig(repo_path=tmp_path, base_ref="HEAD", working_tree=True, no_ai=True)
    )
    assert v1.impact.fallback_full_run is True
    assert not CoverageMapIndex.default_cache_path(tmp_path).is_file()
    assert (tmp_path / ".diffguard" / "index.db").is_file()

    # 3. Clean committed Run warms `coverage_map.json` + `index_meta['indexed_commit']`,
    # enabling instant RTS reduction on the next change!
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "commit client change")
    v_clean = await orch.run(
        RunConfig(repo_path=tmp_path, base_ref="HEAD~1", head_ref="HEAD", no_ai=True)
    )
    assert v_clean.impact.fallback_full_run is True
    assert CoverageMapIndex.default_cache_path(tmp_path).is_file()

    v2 = await orch.run(
        RunConfig(repo_path=tmp_path, base_ref="HEAD~1", head_ref="HEAD", no_ai=True)
    )
    assert v2.impact.fallback_full_run is False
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

    # Shift beta down by 30 comment lines at top AND insert inside beta without deleting lines,
    # plus create an untracked Python module without committing!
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


def test_docker_container_pool_isolates_concurrent_timeout_from_sibling_worker(
    tmp_path: Path,
) -> None:
    """Killing a timed-out mutant's container must NEVER kill concurrent sibling workers."""
    (tmp_path / "src").mkdir()
    c_slow = MagicMock(name="container_slow")
    c_fast = MagicMock(name="container_fast")
    c_replacement = MagicMock(name="container_replacement")

    both_started = threading.Event()
    slow_entered = threading.Event()

    def _slow_exec(cmd: object, workdir: object, environment: object, demux: object) -> MagicMock:
        slow_entered.set()
        both_started.wait(timeout=2.0)
        time.sleep(1.4)
        return MagicMock(exit_code=137, output=(b"", b"killed"))

    def _fast_exec(
        cmd: list[str], workdir: object, environment: object, demux: object
    ) -> MagicMock:
        slow_entered.wait(timeout=2.0)
        both_started.set()
        time.sleep(0.7)
        junit_arg = next(a for a in cmd if a.startswith("--junitxml="))
        run_dir_name = junit_arg.split("=", 1)[1].split("/")[3]
        assert runner._host_out_dir is not None
        (runner._host_out_dir / run_dir_name / "junit.xml").write_text(
            '<testsuite><testcase classname="t" name="test_fast"/></testsuite>',
            encoding="utf-8",
        )
        return MagicMock(exit_code=0, output=(b"1 passed\n", b""))

    c_slow.exec_run.side_effect = _slow_exec
    c_fast.exec_run.side_effect = _fast_exec

    mock_client = MagicMock()
    mock_client.containers.run.side_effect = [c_slow, c_fast, c_replacement]

    cfg = DiffGuardConfig(sandbox_mode="docker", mutation_workers=2, sandbox_timeout_sec=5)
    runner = DockerSandboxRunner(tmp_path, cfg, docker_client=mock_client)

    with runner:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f_slow = pool.submit(runner.run_pytest, ["tests/test_slow.py"], timeout_sec=1)
            time.sleep(0.05)
            f_fast = pool.submit(runner.run_pytest, ["tests/test_fast.py"], timeout_sec=5)
            res_slow = f_slow.result()
            res_fast = f_fast.result()

    assert res_slow.result.timed_out is True
    assert res_slow.result.exit_code == 124
    c_slow.kill.assert_called_once()
    assert res_fast.result.timed_out is False
    assert res_fast.result.exit_code == 0
    assert res_fast.result.passed_count == 1
    c_fast.kill.assert_not_called()


def test_existing_test_merge_and_modification_patch_git_apply(tmp_path: Path) -> None:
    """Evolving an existing test file preserves human tests and produces a clean git-apply diff."""
    _git(tmp_path, "init")
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "pricing.py").write_text(
        "def calc(x: int) -> int:\n    return x * 2 if x > 0 else 0\n",
        encoding="utf-8",
    )
    existing_test = (
        '"""Human tests for pricing."""\n'
        "from src.pricing import calc\n\n\n"
        "def test_positive() -> None:\n"
        "    assert calc(4) == 8\n"
    )
    test_file = tmp_path / "tests" / "test_pricing.py"
    test_file.write_text(existing_test, encoding="utf-8")

    resolved_rel = resolve_target_test_path(tmp_path, "src/pricing.py", src_dir="src")
    assert resolved_rel == "tests/test_pricing.py"

    ai_generated = (
        "import pytest\n"
        "from src.pricing import calc\n\n"
        "def test_positive() -> None:\n"
        "    assert calc(4) == 999  # attempted overwrite must be ignored!\n\n"
        "def test_zero_and_negative_boundary() -> None:\n"
        "    assert calc(0) == 0\n"
        "    assert calc(-3) == 0\n"
    )
    merged = merge_generated_tests_non_destructively(existing_test, ai_generated)
    assert "assert calc(4) == 8" in merged
    assert "999" not in merged
    assert "import pytest" in merged
    assert "def test_zero_and_negative_boundary() -> None:" in merged

    patch_path = export_test_patch(
        {"tests/test_pricing.py": merged},
        tmp_path / "evolve.patch",
        repo_root=tmp_path,
    )
    patch_text = patch_path.read_text(encoding="utf-8")
    assert "new file mode" not in patch_text
    assert "--- a/tests/test_pricing.py" in patch_text
    assert "+++ b/tests/test_pricing.py" in patch_text

    _git(tmp_path, "apply", "--check", str(patch_path))
    _git(tmp_path, "apply", str(patch_path))
    applied_disk = test_file.read_text(encoding="utf-8")
    assert "assert calc(4) == 8" in applied_disk
    assert "def test_zero_and_negative_boundary" in applied_disk


@pytest.mark.asyncio
async def test_behavioral_delta_oracle_regenerates_on_intentional_bugfix_pr(
    tmp_path: Path,
) -> None:
    """Intentional PR behavior change must NOT hard-fail when Tier-1 asserts old behavior."""
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "tax.py").write_text(
        "def tax(x: int) -> int:\n    return x * 3\n",
        encoding="utf-8",
    )

    obsolete_draft = json.dumps(
        {
            "test_code": "from src.tax import tax\ndef test_tax():\n    assert tax(5) == 10\n",
            "explanation": "mistakenly asserted old 2x formula",
        }
    )
    tier2_delta_review = json.dumps(
        {
            "likely_source_bug": False,
            "confidence": 0.92,
            "analysis": (
                "PR diff intentionally changed multiplier from 2 to 3; "
                "test asserted obsolete pre-PR behavior."
            ),
        }
    )
    corrected_regen = json.dumps(
        {
            "test_code": "from src.tax import tax\ndef test_tax():\n    assert tax(5) == 15\n",
            "explanation": "asserts new intentional 3x formula",
        }
    )

    cfg = DiffGuardConfig(
        sandbox_mode="local",
        tier1_model="deepseek-chat",
        tier2_model="deepseek-reasoner",
        max_regen_after_dismiss=1,
    )
    llm = _ScriptedLLM([obsolete_draft, tier2_delta_review, corrected_regen])
    agent = ControlledHealingAgent(router=ModelRouter(llm, cfg), config=cfg)

    ctx = ContextBundle(
        file_path="src/tax.py",
        p0_diff_and_targets="-    return x * 2\n+    return x * 3",
        p1_callee_signatures="",
        p2_style_examples="",
        prompt_text="Diff:\n-    return x * 2\n+    return x * 3",
    )
    with LocalSandboxRunner(tmp_path, cfg) as sandbox:
        outcome = await agent.generate_and_heal(
            context=ctx,
            test_file_path="tests/test_tax.py",
            sandbox=sandbox,
            base_file_overrides={"src/tax.py": "def tax(x: int) -> int:\n    return x * 2\n"},
        )

    assert outcome.accepted is True
    assert outcome.suspected_bugs == []
    assert any(t.state == "ORACLE_DISMISSED" for t in outcome.traces)
    assert any(t.state == "REGENERATE_AFTER_DISMISS" for t in outcome.traces)
    assert llm.calls == ["deepseek-chat", "deepseek-reasoner", "deepseek-chat"]


def test_stratified_mutant_sampling_and_dynamic_model_pricing() -> None:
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

    cfg = DiffGuardConfig(tier1_model="deepseek-chat", tier2_model="deepseek-reasoner")
    ds_chat_cost = estimate_cost_usd("deepseek-chat", 100_000, 10_000, cfg)
    ds_r1_cost = estimate_cost_usd("deepseek-reasoner", 100_000, 10_000, cfg)
    ds_cached_cost = estimate_cost_usd(
        "deepseek-chat", 100_000, 10_000, cfg, cached_prompt_tokens=80_000
    )
    assert ds_chat_cost == pytest.approx(0.038, rel=1e-3)
    assert ds_r1_cost == pytest.approx(0.0769, rel=1e-3)
    assert ds_cached_cost < ds_chat_cost


def test_init_onboarding_mcp_stdio_and_cli_agent_formats(tmp_path: Path) -> None:
    """Verify `diffguard init --pre-push`, `diffguard mcp`, `check -f agent`, and `select --raw`."""
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "dev@example.com")
    _git(tmp_path, "config", "user.name", "Dev")

    # Pre-populate `.mcp.json` with another MCP server to prove non-destructive merge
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

    no_agy = tmp_path / "no_agy"
    no_agy.mkdir()
    no_agy_res = CliRunner().invoke(
        cli_app,
        ["init", "--repo", str(no_agy), "--no-antigravity"],
    )
    assert no_agy_res.exit_code == 0
    assert (no_agy / ".mcp.json").is_file()
    assert not (no_agy / ".agents" / "rules" / "diffguard.md").exists()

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

    # Uncommitted edit introducing untested `<=` boundary
    (tmp_path / "src" / "quota.py").write_text(
        "def allow(used: int, limit: int) -> bool:\n    return used <= limit\n",
        encoding="utf-8",
    )

    # 1. `diffguard select --working-tree --fast --raw` outputs bare pytest node IDs
    raw_sel = CliRunner().invoke(
        cli_app,
        ["select", "--repo", str(tmp_path), "--working-tree", "--fast", "--raw"],
    )
    assert raw_sel.exit_code == 0
    assert raw_sel.stdout.strip() == "tests/test_quota.py::test_allow_basic"

    # 2. `diffguard check --fast --format agent` emits compact Coding-Agent instructions
    agent_out = CliRunner().invoke(
        cli_app,
        ["check", "--repo", str(tmp_path), "--fast", "--format", "agent", "--max-mutants", "5"],
    )
    assert agent_out.exit_code == 0
    assert "SURVIVED_MUTANTS:" in agent_out.stdout
    assert "tests/test_quota.py" in agent_out.stdout
    assert "KILL_HINT:" in agent_out.stdout

    # 3. MCP server stdio JSON-RPC round-trip
    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05"},
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "diffguard_check_diff",
                "arguments": {
                    "repo_path": str(tmp_path),
                    "working_tree": True,
                    "fast": True,
                    "max_mutants": 5,
                },
            },
        },
    ]
    in_buf = io.BytesIO("".join(json.dumps(r) + "\n" for r in requests).encode("utf-8"))
    out_buf = io.BytesIO()
    run_mcp_stdio_server(
        repo_path=tmp_path,
        config=DiffGuardConfig(sandbox_mode="local"),
        in_stream=in_buf,
        out_stream=out_buf,
    )
    responses = [
        json.loads(line.decode("utf-8")) for line in out_buf.getvalue().splitlines() if line.strip()
    ]
    assert [r["id"] for r in responses] == [1, 2]
    check_payload = responses[1]["result"]["structuredContent"]
    assert check_payload["mutation"]["survived"] >= 1
    assert MutantStatus.SURVIVED.value == "survived"


@pytest.mark.asyncio
async def test_orchestrator_apply_changes_in_place_and_target_python_resolution(
    tmp_path: Path,
) -> None:
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "dev@example.com")
    _git(tmp_path, "config", "user.name", "Dev")

    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "util.py").write_text(
        "def sign(n: int) -> int:\n    if n > 0:\n        return 1\n    return -1\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_util.py").write_text(
        "from src.util import sign\n\ndef test_pos():\n    assert sign(5) == 1\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "base")

    (tmp_path / "src" / "util.py").write_text(
        "def sign(n: int) -> int:\n"
        "    if n > 0:\n        return 1\n"
        "    if n == 0:\n        return 0\n"
        "    return -1\n",
        encoding="utf-8",
    )

    ai_addition = json.dumps(
        {
            "test_code": (
                "from src.util import sign\n\n"
                "def test_zero_and_neg():\n"
                "    assert sign(0) == 0\n"
                "    assert sign(-2) == -1\n"
            ),
            "explanation": "covers zero and negative branches",
        }
    )
    cfg = DiffGuardConfig(sandbox_mode="local", src_dir="src")
    orch = PipelineOrchestrator(config=cfg, llm_client=_ScriptedLLM([ai_addition]))
    verdict = await orch.run(
        RunConfig(
            repo_path=tmp_path,
            base_ref="HEAD",
            working_tree=True,
            apply_changes=True,
        )
    )

    assert verdict.status == GateStatus.PASS
    assert verdict.applied_test_files == ["tests/test_util.py"]
    updated_test = (tmp_path / "tests" / "test_util.py").read_text(encoding="utf-8")
    assert "def test_pos():" in updated_test
    assert "def test_zero_and_neg():" in updated_test
    assert resolve_target_python(tmp_path, configured_python="custom_py") == "custom_py"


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

    cfg = DiffGuardConfig(sandbox_mode="local", src_dir="src")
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

        # Test never imports `src/mathx.py` -> sentinel unhit -> reported as hook_hit=False
        # (never silently treated as SURVIVED) unless fallback_worktree=True is enabled.
        miss_out = sandbox.run_pytest(
            tests=["tests/test_noop.py::test_noop"],
            file_overrides={"src/mathx.py": mutated},
        )
        assert miss_out.result.exit_code == 0
        assert miss_out.hook_hit is False
        assert miss_out.hook_fallback_used is False
        assert sandbox.hook_fallback_count == 0

    fb_cfg = DiffGuardConfig(sandbox_mode="local", src_dir="src", fallback_worktree=True)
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

    cfg = DiffGuardConfig(sandbox_mode="local", sandbox_timeout_sec=2)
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

    # 1. Pure docs change -> PASS, no untracked_non_py warning, honest N/A coverage & mutation
    (tmp_path / "README.md").write_text("# Demo\nUpdated docs.\n", encoding="utf-8")
    doc_verdict = await PipelineOrchestrator(
        config=DiffGuardConfig(sandbox_mode="local", src_dir="src")
    ).run(RunConfig(repo_path=tmp_path, base_ref="HEAD", working_tree=True, no_ai=True))
    assert doc_verdict.status == GateStatus.PASS
    assert doc_verdict.untracked_non_py_files == []
    assert doc_verdict.incremental_line_coverage is None
    assert "N/A" in render_markdown_report(doc_verdict)

    # 2. Pure schema.sql untracked change -> WARN + UNTRACKED_NON_PY_CHANGES + N/A scores
    (tmp_path / "schema.sql").write_text("CREATE TABLE users(id INT);\n", encoding="utf-8")
    sql_verdict = await PipelineOrchestrator(
        config=DiffGuardConfig(sandbox_mode="local", src_dir="src")
    ).run(RunConfig(repo_path=tmp_path, base_ref="HEAD", working_tree=True, no_ai=True))
    assert sql_verdict.status == GateStatus.WARN
    assert sql_verdict.untracked_non_py_files == ["schema.sql"]
    assert sql_verdict.incremental_line_coverage is None
    assert any("UNTRACKED_NON_PY_CHANGES" in r for r in sql_verdict.summary_reasons)
    assert "UNTRACKED_NON_PY_CHANGES" in render_markdown_report(sql_verdict)

    # 3. With critical_file_globs=['**/*.sql'], `schema.sql` escalates to fallback_full_run
    crit_verdict = await PipelineOrchestrator(
        config=DiffGuardConfig(
            sandbox_mode="local",
            src_dir="src",
            critical_file_globs=["**/*.sql"],
        )
    ).run(RunConfig(repo_path=tmp_path, base_ref="HEAD", working_tree=True, no_ai=True))
    assert crit_verdict.impact.fallback_full_run is True
    assert crit_verdict.untracked_non_py_files == []

    # 4. Mixed PR (`src/app.py` + `schema.sql`) still warns about untracked non-.py file
    (tmp_path / "src" / "app.py").write_text("def ok() -> int:\n    return 2\n", encoding="utf-8")
    (tmp_path / "tests" / "test_app.py").write_text(
        "from src.app import ok\n\ndef test_ok():\n    assert ok() == 2\n",
        encoding="utf-8",
    )
    mixed_verdict = await PipelineOrchestrator(
        config=DiffGuardConfig(sandbox_mode="local", src_dir="src")
    ).run(
        RunConfig(
            repo_path=tmp_path,
            base_ref="HEAD",
            working_tree=True,
            fast_static_only=True,
            no_ai=True,
        )
    )
    assert mixed_verdict.untracked_non_py_files == ["schema.sql"]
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
