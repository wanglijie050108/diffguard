"""Reproducible before-vs-after (V1.0 vs V1.1) validation suite on real Docker, click, and LLM."""

import asyncio
import json
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import docker
import networkx as nx

import diffguard.sandbox.runner as runner_mod
from diffguard.agent.llm_client import OpenAILLMClient
from diffguard.agent.router import ModelRouter
from diffguard.agent.state_machine import ControlledHealingAgent
from diffguard.config import DiffGuardConfig
from diffguard.context.slicer import ContextBundle, estimate_tokens
from diffguard.diff_engine.git_parser import parse_diff_text, run_git_diff
from diffguard.diff_engine.symbol_locator import enrich_file_diffs
from diffguard.impact.call_graph import CallGraphEngine
from diffguard.models.pipeline import RunConfig
from diffguard.pipeline.orchestrator import PipelineOrchestrator
from diffguard.sandbox import compute_dependency_fingerprint, compute_incremental_coverage
from diffguard.sandbox.runner import _SKIP_COPY_DIRS, DockerSandboxRunner, LocalSandboxRunner


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def _count_copyable_files(repo_path: Path) -> int:
    total = 0
    for item in repo_path.rglob("*"):
        if not item.is_file():
            continue
        rel_parts = item.relative_to(repo_path).parts
        if any(part in _SKIP_COPY_DIRS for part in rel_parts):
            continue
        total += 1
    return total


def run_experiment_1_docker_deps(click_repo: Path) -> dict[str, Any]:
    """Compare bare Docker image (V1.0) vs auto dependency/metadata layered image (V1.1)."""
    print("[EXP 1] Running Docker dependency & metadata layering comparison...", flush=True)
    client = docker.from_env()
    created_tags: list[str] = []

    def _run_docker_pair(
        repo: Path,
        src_dir: str,
        tests: list[str],
    ) -> dict[str, Any]:
        fp, specs, meta = compute_dependency_fingerprint(repo)
        tag = f"diffguard-env:{fp[:12]}" if fp else "diffguard-sandbox:latest"
        if tag.startswith("diffguard-env:"):
            try:
                client.images.remove(tag, force=True)
            except Exception:
                pass
            created_tags.append(tag)

        # V1.0: bare image (sandbox_auto_build_deps=False)
        cfg_v10 = DiffGuardConfig(
            sandbox_mode="docker",
            sandbox_auto_build_deps=False,
            src_dir=src_dir,
            sandbox_timeout_sec=60,
        )
        t0 = time.perf_counter()
        with DockerSandboxRunner(repo, cfg_v10) as sb10:
            out10 = sb10.run_pytest(tests=tests)
        v10_ms = int((time.perf_counter() - t0) * 1000)

        # V1.1 Cold build
        cfg_v11 = DiffGuardConfig(
            sandbox_mode="docker",
            sandbox_auto_build_deps=True,
            src_dir=src_dir,
            sandbox_timeout_sec=60,
        )
        sb11_cold = DockerSandboxRunner(repo, cfg_v11)
        t_start_cold = time.perf_counter()
        sb11_cold.start()
        cold_start_ms = int((time.perf_counter() - t_start_cold) * 1000)
        try:
            out11_cold = sb11_cold.run_pytest(tests=tests)
            cold_img = sb11_cold._resolved_image
        finally:
            sb11_cold.stop()

        # V1.1 Warm cache reuse
        sb11_warm = DockerSandboxRunner(repo, cfg_v11)
        t_start_warm = time.perf_counter()
        sb11_warm.start()
        warm_start_ms = int((time.perf_counter() - t_start_warm) * 1000)
        try:
            out11_warm = sb11_warm.run_pytest(tests=tests)
        finally:
            sb11_warm.stop()

        v10_fail_msg = (
            out10.raw_failures[0].get("message", "")
            if out10.raw_failures
            else out10.result.stderr_tail[-180:]
        )
        return {
            "image_tag": cold_img,
            "detected_specs": specs,
            "detected_pkg": meta,
            "v10_bare": {
                "exit_code": out10.result.exit_code,
                "passed": out10.result.passed_count,
                "failed": out10.result.failed_count,
                "duration_ms": v10_ms,
                "failure_sample": v10_fail_msg[:180],
            },
            "v11_cold": {
                "exit_code": out11_cold.result.exit_code,
                "passed": out11_cold.result.passed_count,
                "failed": out11_cold.result.failed_count,
                "start_and_build_ms": cold_start_ms,
                "exec_ms": out11_cold.result.duration_ms,
            },
            "v11_warm": {
                "exit_code": out11_warm.result.exit_code,
                "passed": out11_warm.result.passed_count,
                "failed": out11_warm.result.failed_count,
                "start_ms": warm_start_ms,
                "exec_ms": out11_warm.result.duration_ms,
            },
        }

    try:
        click_res = _run_docker_pair(
            repo=click_repo,
            src_dir="src/click",
            tests=["tests/test_basic.py"],
        )

        with tempfile.TemporaryDirectory(prefix="dg_exp1_six_") as tmp:
            tmp_repo = Path(tmp)
            (tmp_repo / "src").mkdir()
            (tmp_repo / "tests").mkdir()
            (tmp_repo / "pyproject.toml").write_text(
                '[project]\nname = "dg-sample"\nversion = "0.2.0"\ndependencies = ["six>=1.16"]\n',
                encoding="utf-8",
            )
            (tmp_repo / "src" / "compat.py").write_text(
                "import six\n\n"
                "def is_text(v: object) -> bool:\n"
                "    return isinstance(v, six.string_types)\n",
                encoding="utf-8",
            )
            (tmp_repo / "tests" / "test_compat.py").write_text(
                "import importlib.metadata\n"
                "from src.compat import is_text\n\n"
                "def test_compat_and_version():\n"
                '    assert importlib.metadata.version("dg-sample") == "0.2.0"\n'
                '    assert is_text("hello") is True\n',
                encoding="utf-8",
            )
            pypi_res = _run_docker_pair(
                repo=tmp_repo,
                src_dir="src",
                tests=["tests/test_compat.py"],
            )

        res = {"click_test_basic": click_res, "pypi_six_project": pypi_res}
        print(
            f"   click V1.0 exit={click_res['v10_bare']['exit_code']} "
            f"(fail={click_res['v10_bare']['failed']}) -> "
            f"V1.1 exit={click_res['v11_cold']['exit_code']} "
            f"(cold={click_res['v11_cold']['start_and_build_ms']}ms, "
            f"warm={click_res['v11_warm']['start_ms']}ms)",
            flush=True,
        )
        print(
            f"   PyPI six V1.0 exit={pypi_res['v10_bare']['exit_code']} -> "
            f"V1.1 exit={pypi_res['v11_cold']['exit_code']} "
            f"(cold={pypi_res['v11_cold']['start_and_build_ms']}ms, "
            f"warm={pypi_res['v11_warm']['start_ms']}ms)",
            flush=True,
        )
        return res
    finally:
        for tag in created_tags:
            try:
                client.images.remove(tag, force=True)
            except Exception:
                pass


def run_experiment_2_workspace_pool(click_repo: Path) -> dict[str, Any]:
    """Compare V1.0 per-run full copy vs V1.1 _WorkspacePool across 16 concurrent runs on click."""
    print(
        "[EXP 2] Running workspace reuse pool benchmark (16 runs on pallets/click)...", flush=True
    )
    repo_files = _count_copyable_files(click_repo)
    target_test = ["tests/test_basic.py::test_basic_functionality"]
    orig_core = (click_repo / "src" / "click" / "core.py").read_text(encoding="utf-8")
    override_payload = {"src/click/core.py": orig_core + "\n# mutant simulation\n"}
    runs_count = 16
    workers = 4

    copy_calls = 0
    copy_elapsed_ms = 0.0
    orig_copy = runner_mod._copy_repo_tree

    def _instrumented_copy(src_root: Path, dst_root: Path) -> None:
        nonlocal copy_calls, copy_elapsed_ms
        t_c = time.perf_counter()
        orig_copy(src_root, dst_root)
        copy_elapsed_ms += (time.perf_counter() - t_c) * 1000.0
        copy_calls += 1

    runner_mod._copy_repo_tree = _instrumented_copy
    try:
        # V1.0 simulation: dedicated runner (fresh full-repo copy + teardown) per run
        cfg_single = DiffGuardConfig(sandbox_mode="local", src_dir="src/click", mutation_workers=1)

        def _v10_single_run(_idx: int) -> int:
            with LocalSandboxRunner(click_repo, cfg_single) as sb:
                out = sb.run_pytest(
                    tests=target_test,
                    file_overrides=override_payload,
                    collect_coverage=False,
                    fail_fast=True,
                )
                return out.result.exit_code

        copy_calls = 0
        copy_elapsed_ms = 0.0
        t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            v10_codes = list(pool.map(_v10_single_run, range(runs_count)))
        v10_wall_ms = int((time.perf_counter() - t0) * 1000)
        v10_copies = copy_calls
        v10_copy_io_ms = int(copy_elapsed_ms)

        # V1.1: shared LocalSandboxRunner with 4-slot _WorkspacePool
        cfg_pool = DiffGuardConfig(
            sandbox_mode="local", src_dir="src/click", mutation_workers=workers
        )
        copy_calls = 0
        copy_elapsed_ms = 0.0
        t1 = time.perf_counter()
        with LocalSandboxRunner(click_repo, cfg_pool) as shared_sb:

            def _v11_pooled_run(_idx: int) -> int:
                out = shared_sb.run_pytest(
                    tests=target_test,
                    file_overrides=override_payload,
                    collect_coverage=False,
                    fail_fast=True,
                )
                return out.result.exit_code

            with ThreadPoolExecutor(max_workers=workers) as pool:
                v11_codes = list(pool.map(_v11_pooled_run, range(runs_count)))
        v11_wall_ms = int((time.perf_counter() - t1) * 1000)
        v11_copies = copy_calls
        v11_copy_io_ms = int(copy_elapsed_ms)
    finally:
        runner_mod._copy_repo_tree = orig_copy

    speedup = round(v10_wall_ms / v11_wall_ms, 2) if v11_wall_ms > 0 else 0.0
    io_reduction = round(1.0 - (v11_copies / v10_copies), 4) if v10_copies > 0 else 0.0
    result = {
        "repo_copyable_files": repo_files,
        "runs_count": runs_count,
        "workers": workers,
        "v10_per_run_copy": {
            "copy_calls": v10_copies,
            "total_files_copied": v10_copies * repo_files,
            "cumulative_copy_io_ms": v10_copy_io_ms,
            "wall_clock_ms": v10_wall_ms,
            "all_passed": all(c == 0 for c in v10_codes),
        },
        "v11_workspace_pool": {
            "copy_calls": v11_copies,
            "total_files_copied": v11_copies * repo_files,
            "cumulative_copy_io_ms": v11_copy_io_ms,
            "wall_clock_ms": v11_wall_ms,
            "all_passed": all(c == 0 for c in v11_codes),
        },
        "copy_reduction_ratio": io_reduction,
        "wall_clock_speedup": speedup,
    }
    print(
        f"   V1.0 copies={v10_copies} ({v10_copies * repo_files} files, wall={v10_wall_ms}ms) vs "
        f"V1.1 copies={v11_copies} ({v11_copies * repo_files} files, "
        f"wall={v11_wall_ms}ms, speedup={speedup}x)",
        flush=True,
    )
    return result


def run_experiment_3_call_graph(click_repo: Path) -> dict[str, Any]:
    """Compare V1.0 unscoped static CallGraph vs V1.1 import-scoped CallGraph on pallets/click."""
    print(
        "[EXP 3] Running static CallGraph precision & noise pruning on pallets/click...", flush=True
    )
    with tempfile.TemporaryDirectory(prefix="dg_exp3_cg_") as tmp:
        cache_file = Path(tmp) / "graph.json"
        cg_v11 = CallGraphEngine()
        cg_v11.build(click_repo, cache_path=cache_file)

    # Build V1.0 unscoped graph from the exact same extracted symbols and calls
    v10_graph = nx.DiGraph()
    by_simple: dict[str, list[str]] = {}
    by_qual: dict[str, list[str]] = {}
    for sym in cg_v11.symbols.values():
        v10_graph.add_node(sym.node_id, is_test=sym.is_test)
        by_simple.setdefault(sym.symbol_name, []).append(sym.node_id)
        by_qual.setdefault(sym.qualified_name, []).append(sym.node_id)

    for edge_list in cg_v11._file_calls.values():
        for edge in edge_list:
            if edge.caller_id not in v10_graph:
                continue
            callee = edge.callee_name
            if callee in by_qual:
                targets = by_qual[callee]
            else:
                short_name = callee.rsplit(".", 1)[-1]
                targets = by_simple.get(callee) or by_simple.get(short_name, [])
            for tid in targets:
                if tid != edge.caller_id:
                    v10_graph.add_edge(edge.caller_id, tid)

    def _v10_reverse_bfs(seed: str, max_depth: int = 4) -> set[str]:
        if seed not in v10_graph:
            return set()
        visited = {seed}
        queue = [(seed, 0)]
        hits: set[str] = set()
        while queue:
            cur, depth = queue.pop(0)
            sym = cg_v11.symbols.get(cur)
            if sym and sym.is_test:
                hits.add(cur)
            if depth >= max_depth:
                continue
            for pred in v10_graph.predecessors(cur):
                if pred not in visited:
                    visited.add(pred)
                    queue.append((pred, depth + 1))
        return hits

    v10_edges = v10_graph.number_of_edges()
    v11_edges = cg_v11.graph.number_of_edges()
    pruned_ratio = round(1.0 - (v11_edges / v10_edges), 4) if v10_edges else 0.0

    # Measure static fan-out across all src/click/ functions/methods
    symbol_comparisons: list[dict[str, Any]] = []
    for sym in cg_v11.symbols.values():
        if not sym.file_path.startswith("src/click/") or sym.symbol_type not in (
            "function",
            "method",
        ):
            continue
        h10 = len(_v10_reverse_bfs(sym.node_id))
        h11 = len(cg_v11.reverse_bfs([sym.node_id]))
        if h10 > 0:
            symbol_comparisons.append(
                {
                    "node_id": sym.node_id,
                    "v10_static_tests": h10,
                    "v11_static_tests": h11,
                    "pruned": h10 - h11,
                }
            )

    symbol_comparisons.sort(key=lambda x: x["pruned"], reverse=True)
    mean_v10 = (
        round(sum(x["v10_static_tests"] for x in symbol_comparisons) / len(symbol_comparisons), 1)
        if symbol_comparisons
        else 0.0
    )
    mean_v11 = (
        round(sum(x["v11_static_tests"] for x in symbol_comparisons) / len(symbol_comparisons), 1)
        if symbol_comparisons
        else 0.0
    )

    res = {
        "total_nodes": cg_v11.graph.number_of_nodes(),
        "v10_edges": v10_edges,
        "v11_edges": v11_edges,
        "edge_pruned_ratio": pruned_ratio,
        "src_symbols_with_hits": len(symbol_comparisons),
        "mean_static_tests_per_symbol_v10": mean_v10,
        "mean_static_tests_per_symbol_v11": mean_v11,
        "top_noise_pruned_symbols": symbol_comparisons[:6],
    }
    print(
        f"   Nodes={res['total_nodes']}, Edges V1.0={v10_edges} -> V1.1={v11_edges} "
        f"(pruned {pruned_ratio:.1%}); Mean static hits/symbol: {mean_v10} -> {mean_v11}",
        flush=True,
    )
    return res


async def run_experiment_4_slicer_and_naming() -> dict[str, Any]:
    """Compare V1.0 bare method snippet + colliding stem naming vs V1.1 rich slicer + safe paths."""
    print(
        "[EXP 4] Running live LLM test on multi-package + class/DTO/fixture project...", flush=True
    )
    with tempfile.TemporaryDirectory(prefix="dg_exp4_llm_") as tmp:
        repo = Path(tmp)
        _git(repo, "init")
        _git(repo, "config", "user.email", "verify@diffguard.dev")
        _git(repo, "config", "user.name", "DiffGuard Verify")

        (repo / "src" / "auth").mkdir(parents=True)
        (repo / "src" / "pay").mkdir(parents=True)
        (repo / "src" / "orders").mkdir(parents=True)
        (repo / "tests").mkdir()
        (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
        (repo / "src" / "auth" / "__init__.py").write_text("", encoding="utf-8")
        (repo / "src" / "pay" / "__init__.py").write_text("", encoding="utf-8")
        (repo / "src" / "orders" / "__init__.py").write_text("", encoding="utf-8")

        (repo / "src" / "orders" / "schemas.py").write_text(
            "from dataclasses import dataclass\n\n"
            "@dataclass(frozen=True)\n"
            "class CheckoutRequest:\n"
            "    unit_price_cents: int\n"
            "    quantity: int\n"
            "    is_vip_member: bool\n",
            encoding="utf-8",
        )
        (repo / "src" / "orders" / "service.py").write_text(
            "from src.orders.schemas import CheckoutRequest\n\n"
            "class OrderService:\n"
            "    def __init__(self, merchant_code: str, surcharge_cents: int) -> None:\n"
            "        self.merchant_code = merchant_code\n"
            "        self.surcharge_cents = surcharge_cents\n\n"
            "    def ping(self) -> str:\n"
            "        return self.merchant_code\n",
            encoding="utf-8",
        )
        (repo / "src" / "auth" / "utils.py").write_text(
            "def ping() -> str:\n    return 'auth'\n",
            encoding="utf-8",
        )
        (repo / "src" / "pay" / "utils.py").write_text(
            "def ping() -> str:\n    return 'pay'\n",
            encoding="utf-8",
        )
        (repo / "tests" / "conftest.py").write_text(
            "import pytest\n"
            "from src.orders.schemas import CheckoutRequest\n\n"
            "@pytest.fixture\n"
            "def sample_checkout_req() -> CheckoutRequest:\n"
            "    return CheckoutRequest(unit_price_cents=1000, quantity=2, is_vip_member=True)\n",
            encoding="utf-8",
        )
        (repo / "tests" / "test_baseline.py").write_text(
            "from src.orders.service import OrderService\n"
            "def test_ping():\n"
            "    assert OrderService('M01', 50).ping() == 'M01'\n",
            encoding="utf-8",
        )
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "base")

        # PR commit touches 3 modules including 2 colliding `utils.py` and `OrderService.checkout`
        (repo / "src" / "auth" / "utils.py").write_text(
            "def ping() -> str:\n    return 'auth'\n\n"
            "def normalize_token(raw: str) -> str:\n"
            "    cleaned = raw.strip().lower()\n"
            "    if not cleaned:\n"
            "        raise ValueError('empty token')\n"
            "    return cleaned\n",
            encoding="utf-8",
        )
        (repo / "src" / "pay" / "utils.py").write_text(
            "def ping() -> str:\n    return 'pay'\n\n"
            "def cents_to_yuan(cents: int) -> float:\n"
            "    if cents < 0:\n"
            "        raise ValueError('negative cents')\n"
            "    return round(cents / 100.0, 2)\n",
            encoding="utf-8",
        )
        (repo / "src" / "orders" / "service.py").write_text(
            "from src.orders.schemas import CheckoutRequest\n\n"
            "class OrderService:\n"
            "    def __init__(self, merchant_code: str, surcharge_cents: int) -> None:\n"
            "        self.merchant_code = merchant_code\n"
            "        self.surcharge_cents = surcharge_cents\n\n"
            "    def ping(self) -> str:\n"
            "        return self.merchant_code\n\n"
            "    def checkout(self, req: CheckoutRequest) -> int:\n"
            "        if req.quantity <= 0 or req.unit_price_cents < 0:\n"
            "            raise ValueError('invalid order')\n"
            "        subtotal = req.unit_price_cents * req.quantity\n"
            "        if req.is_vip_member:\n"
            "            subtotal = int(subtotal * 0.8)\n"
            "        return subtotal + self.surcharge_cents\n",
            encoding="utf-8",
        )
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "feat: add utils and checkout")

        raw_diff = run_git_diff(repo, base="HEAD~1", head="HEAD")
        file_diffs = enrich_file_diffs(repo, parse_diff_text(raw_diff))
        src_diffs = [
            fd for fd in file_diffs if not fd.is_test_file and fd.file_path.endswith(".py")
        ]

        cfg = DiffGuardConfig(
            sandbox_mode="local",
            enable_prompt_cache=False,
            max_repair_rounds=2,
            max_mutation_rounds=0,
            flaky_rounds=1,
        )

        # --- V1.0 Simulation: minimal method-only slice & colliding stem filename ---
        client_v10 = OpenAILLMClient(config=cfg)
        router_v10 = ModelRouter(llm_client=client_v10, config=cfg)
        agent_v10 = ControlledHealingAgent(router=router_v10, config=cfg)
        v10_files: dict[str, str] = {}
        v10_repairs = 0
        v10_first_draft_pass = 0
        with LocalSandboxRunner(repo, cfg) as sb10:
            for fd in src_diffs:
                lines = (repo / fd.file_path).read_text(encoding="utf-8").splitlines()
                snippets = [
                    "\n".join(lines[max(0, s.start_line - 1) : s.end_line])
                    for s in fd.changed_symbols
                ]
                p0_v10 = (
                    f"### Target Module: `{fd.file_path}`\n```python\n"
                    + "\n\n".join(snippets)
                    + "\n```"
                )
                ctx10 = ContextBundle(
                    file_path=fd.file_path,
                    p0_diff_and_targets=p0_v10,
                    p1_callee_signatures="",
                    p2_style_examples="",
                    estimated_tokens=estimate_tokens(p0_v10),
                    prompt_text=p0_v10,
                )
                # V1.0 collision bug: stem-only name causes auth/utils & pay/utils collision!
                v10_path = f"tests/test_diffguard_{Path(fd.file_path).stem}.py"
                out10 = await agent_v10.generate_and_heal(ctx10, v10_path, sb10)
                v10_repairs += sum(1 for t in out10.traces if t.state == "REPAIR")
                if out10.accepted and not any(t.state == "REPAIR" for t in out10.traces):
                    v10_first_draft_pass += 1
                if out10.accepted and out10.test_code:
                    v10_files[v10_path] = out10.test_code

            cov_out10 = sb10.run_pytest(
                tests=["tests/test_baseline.py", *v10_files.keys()],
                extra_files=v10_files,
                collect_coverage=True,
                cov_target="src",
            )
            inc10 = (
                compute_incremental_coverage(cov_out10.coverage_data_path, repo, file_diffs)
                if cov_out10.coverage_data_path
                else None
            )

        # --- V1.1 Full PipelineOrchestrator ---
        verdict11 = await PipelineOrchestrator(config=cfg).run(
            RunConfig(
                repo_path=repo,
                base_ref="HEAD~1",
                head_ref="HEAD",
                export_patch_path=repo / "v11.patch",
            )
        )
        v11_repairs = sum(1 for t in verdict11.traces if t.state == "REPAIR")
        v11_accepted_traces = sum(1 for t in verdict11.traces if t.state == "ACCEPTED")

        # Count surviving test files for V1.1 from traces/patch
        patch_text = (
            (repo / "v11.patch").read_text(encoding="utf-8")
            if (repo / "v11.patch").is_file()
            else ""
        )
        v11_generated_paths = [
            line[6:] for line in patch_text.splitlines() if line.startswith("+++ b/")
        ]

        res = {
            "target_changed_src_files": len(src_diffs),
            "v10_bare_context_and_stem_naming": {
                "surviving_test_files": len(v10_files),
                "surviving_paths": sorted(v10_files.keys()),
                "collision_overwrites": len(src_diffs) - len(v10_files),
                "first_draft_passes": v10_first_draft_pass,
                "repair_rounds_needed": v10_repairs,
                "total_tokens": router_v10.total_tokens,
                "total_cost_usd": round(router_v10.total_cost_usd, 6),
                "incremental_line_coverage": inc10.line_coverage if inc10 else 0.0,
            },
            "v11_enriched_slicer_and_safe_naming": {
                "surviving_test_files": len(v11_generated_paths),
                "surviving_paths": sorted(v11_generated_paths),
                "collision_overwrites": 0,
                "accepted_modules": v11_accepted_traces,
                "repair_rounds_needed": v11_repairs,
                "total_tokens": verdict11.total_tokens,
                "total_cost_usd": round(verdict11.total_cost_usd, 6),
                "incremental_line_coverage": verdict11.incremental_line_coverage,
                "gate_status": verdict11.status.value,
            },
        }
        v10_cov = res["v10_bare_context_and_stem_naming"]["incremental_line_coverage"]
        print(
            f"   V1.0: files={len(v10_files)}/{len(src_diffs)} (cov={v10_cov:.1%}, "
            f"repairs={v10_repairs}, tok={router_v10.total_tokens}) | "
            f"V1.1: files={len(v11_generated_paths)}/{len(src_diffs)} "
            f"(cov={verdict11.incremental_line_coverage:.1%}, "
            f"repairs={v11_repairs}, tok={verdict11.total_tokens})",
            flush=True,
        )
        return res


async def main() -> None:
    click_repo = Path("benchmarks/repos/click").resolve()
    exp1 = run_experiment_1_docker_deps(click_repo)
    exp2 = run_experiment_2_workspace_pool(click_repo)
    exp3 = run_experiment_3_call_graph(click_repo)
    exp4 = await run_experiment_4_slicer_and_naming()

    out_path = Path("benchmarks/results/v11_experiments.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(
            {
                "experiment_1_docker_deps": exp1,
                "experiment_2_workspace_pool": exp2,
                "experiment_3_call_graph": exp3,
                "experiment_4_slicer_and_naming": exp4,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"Saved V1.0 vs V1.1 experiments 1-4 to {out_path}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
