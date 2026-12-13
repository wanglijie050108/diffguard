"""Reproducible V1.2 validation: Task A, Improvement #6 (Async/I-O), and encode/httpx benchmark."""

import asyncio
import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import docker

from diffguard.agent.classifier import FailureClassifier
from diffguard.agent.llm_client import BaseLLMClient, LLMResponse, OpenAILLMClient
from diffguard.agent.router import ModelRouter
from diffguard.agent.state_machine import ControlledHealingAgent
from diffguard.config import DiffGuardConfig
from diffguard.context.slicer import ASTContextSlicer, ContextBundle, estimate_tokens
from diffguard.diff_engine.git_parser import parse_diff_text, run_git_diff
from diffguard.diff_engine.symbol_locator import enrich_file_diffs
from diffguard.impact import CallGraphEngine, CoverageMapIndex
from diffguard.models.execution import FailureCategory, FailureDiagnosis, SandboxResult
from diffguard.models.pipeline import GateVerdict, RunConfig
from diffguard.pipeline import PipelineOrchestrator
from diffguard.sandbox import DockerSandboxRunner, compute_dependency_fingerprint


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
    return proc.stdout.strip()


def _summarize_verdict(verdict: GateVerdict, duration_ms: int) -> dict[str, Any]:
    mut = verdict.mutation_summary
    return {
        "status": verdict.status.value,
        "duration_ms": duration_ms,
        "selected_tests": len(verdict.impact.selected_tests),
        "total_tests_in_repo": verdict.impact.total_tests_in_repo,
        "reduction_ratio": round(verdict.impact.reduction_ratio, 4),
        "fallback_full_run": verdict.impact.fallback_full_run,
        "fallback_reason": verdict.impact.fallback_reason,
        "summary_reasons": list(verdict.summary_reasons),
        "accepted_test_patches": [str(p) for p in verdict.accepted_test_patches],
        "incremental_line_coverage": round(verdict.incremental_line_coverage, 4),
        "incremental_branch_coverage": round(verdict.incremental_branch_coverage, 4),
        "mutation_total": mut.total_generated if mut else 0,
        "mutation_killed": mut.killed if mut else 0,
        "mutation_survived": mut.survived if mut else 0,
        "mutation_score": round(mut.mutation_score, 4) if mut else 0.0,
        "flaky_rejected_count": verdict.flaky_rejected_count,
        "suspected_bugs_count": len(verdict.suspected_bugs),
        "suspected_bugs": [
            {
                "category": b.category.value,
                "failed_test_name": b.failed_test_name,
                "differential_verified": b.differential_verified,
                "oracle_confidence": b.oracle_confidence,
                "error_summary": b.error_summary[:180],
            }
            for b in verdict.suspected_bugs
        ],
        "total_tokens": verdict.total_tokens,
        "total_cost_usd": round(verdict.total_cost_usd, 6),
        "trace_states": [t.state for t in verdict.traces],
        "traces": [
            {
                "step": t.step_index,
                "state": t.state,
                "model": t.model_used,
                "tokens": t.prompt_tokens + t.completion_tokens,
                "cost_usd": round(t.estimated_cost_usd, 6),
                "exit_code": t.sandbox_exit_code,
                "note": t.note[:180],
            }
            for t in verdict.traces
        ],
    }


def _build_base_coverage_index(
    repo: Path,
    base_ref: str,
    cfg: DiffGuardConfig,
) -> CoverageMapIndex:
    _git(repo, "checkout", "--force", base_ref)
    base_sha = _git(repo, "rev-parse", "HEAD")
    with DockerSandboxRunner(repo, cfg) as sb:
        cov_out = sb.run_pytest(
            tests=None,
            collect_coverage=True,
            cov_target=cfg.src_dir,
            extra_pytest_args=["--cov-context=test"],
            timeout_sec=240,
        )
        if cov_out.coverage_data_path is None:
            raise RuntimeError(f"Missing coverage file when indexing {repo}@{base_sha[:8]}")
        cov_idx = CoverageMapIndex.build_from_coverage_file(
            cov_file=cov_out.coverage_data_path,
            repo_root=repo,
            indexed_commit=base_sha,
        )
    cov_idx.save(CoverageMapIndex.default_cache_path(repo))
    return cov_idx


class _LegacyV11Classifier(FailureClassifier):
    """Simulates V1.1 classifier without async runner or offline network repair rules."""

    def classify(
        self,
        sandbox_result: SandboxResult,
        test_file_path: str,
        raw_failures: list[dict[str, str]],
    ) -> list[FailureDiagnosis]:
        if sandbox_result.timed_out:
            return super().classify(sandbox_result, test_file_path, raw_failures)
        diagnoses: list[FailureDiagnosis] = []
        for fail in raw_failures:
            combined = f"{fail.get('message', '')}\n{fail.get('traceback', '')}"
            if any(
                pat in combined
                for pat in (
                    "async def functions are not natively supported",
                    "was never awaited",
                    "ConnectError",
                    "Network is unreachable",
                    "Temporary failure in name resolution",
                )
            ):
                diagnoses.append(
                    FailureDiagnosis(
                        category=FailureCategory.RUNTIME_CRASH,
                        failed_test_name=fail.get("test_name", test_file_path),
                        error_summary=fail.get("message", "Runtime crash"),
                        traceback_tail="\n".join(combined.splitlines()[-20:]),
                        repairable=False,
                        suspected_source_bug=True,
                        reason="V1.1 legacy classifier treated async/network error as crash.",
                    )
                )
            else:
                diagnoses.extend(super().classify(sandbox_result, test_file_path, [fail]))
        return diagnoses


class _SeededDraftLLMClient(BaseLLMClient):
    """Injects a deterministic broken draft on call #1, then delegates repairs to real LLM."""

    def __init__(self, seeded_code: str, delegate: BaseLLMClient) -> None:
        self._seeded_code = seeded_code
        self._delegate = delegate
        self._used_seed = False

    async def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        model: str,
        temperature: float = 0.0,
    ) -> LLMResponse:
        if not self._used_seed:
            self._used_seed = True
            return LLMResponse(
                content=json.dumps(
                    {
                        "test_code": self._seeded_code,
                        "explanation": "Seeded broken draft for self-healing test.",
                    }
                ),
                model="seeded-draft",
                prompt_tokens=0,
                completion_tokens=0,
                estimated_cost_usd=0.0,
            )
        return await self._delegate.complete_json(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            model=model,
            temperature=temperature,
        )


async def run_exp_a_click_regen(click_repo: Path, base_cfg: DiffGuardConfig) -> dict[str, Any]:
    """Exp A: Live Task A (REGENERATE_AFTER_DISMISS) check on pallets/click@7e2545f4."""
    print("[EXP A] Running Task A check on pallets/click@7e2545f4...", flush=True)
    orig_head = _git(click_repo, "rev-parse", "HEAD")
    cfg = base_cfg.model_copy(
        update={
            "sandbox_mode": "docker",
            "src_dir": "src/click",
            "sandbox_timeout_sec": 90,
            "enable_prompt_cache": False,
            "max_mutation_rounds": 2,
            "flaky_rounds": 3,
            "max_regen_after_dismiss": 1,
        }
    )
    try:
        _build_base_coverage_index(click_repo, "7e2545f4~1", cfg)
        _git(click_repo, "checkout", "--force", "7e2545f4")
        with tempfile.TemporaryDirectory(prefix="dg_exp_a_cache_") as tmp_dir:
            llm_client = OpenAILLMClient(
                config=cfg,
                cache_path=Path(tmp_dir) / "llm_cache.json",
            )
            t0 = time.perf_counter()
            verdict = await PipelineOrchestrator(config=cfg, llm_client=llm_client).run(
                RunConfig(
                    repo_path=click_repo,
                    base_ref="7e2545f4~1",
                    head_ref="7e2545f4",
                    budget_usd=0.50,
                )
            )
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
        summary = _summarize_verdict(verdict, elapsed_ms)
        summary["commit"] = "7e2545f4"
        summary["dismiss_count"] = sum(1 for t in verdict.traces if t.state == "ORACLE_DISMISSED")
        summary["regen_count"] = sum(
            1 for t in verdict.traces if t.state == "REGENERATE_AFTER_DISMISS"
        )
        cov_pct = summary["incremental_line_coverage"]
        mut_pct = summary["mutation_score"]
        mut_k = summary["mutation_killed"]
        mut_t = summary["mutation_total"]
        print(
            f"   click@7e2545f4 -> status={summary['status']} cov={cov_pct:.1%} "
            f"mut={mut_pct:.1%} ({mut_k}/{mut_t}) "
            f"dismiss={summary['dismiss_count']} regen={summary['regen_count']} "
            f"cost=${summary['total_cost_usd']:.4f} time={elapsed_ms}ms",
            flush=True,
        )
        return summary
    finally:
        _git(click_repo, "checkout", "--force", orig_head)
        shutil.rmtree(click_repo / ".diffguard", ignore_errors=True)


async def run_exp_b_async_io_ab(base_cfg: DiffGuardConfig) -> dict[str, Any]:
    """Exp B: Offline Docker A/B + seeded self-healing for Improvement #6."""
    print("[EXP B] Running offline Docker Async & External I/O A/B check...", flush=True)
    client_docker = docker.from_env()
    created_img_tag: str | None = None

    with tempfile.TemporaryDirectory(prefix="dg_exp_b_async_") as tmp:
        repo = Path(tmp)
        _git(repo, "init")
        _git(repo, "config", "user.email", "verify@diffguard.dev")
        _git(repo, "config", "user.name", "DiffGuard Verify")

        (repo / "app").mkdir()
        (repo / "tests").mkdir()
        (repo / "pyproject.toml").write_text(
            '[project]\nname = "async-demo"\nversion = "0.1.0"\n'
            'dependencies = ["httpx>=0.27", "anyio>=4.0"]\n',
            encoding="utf-8",
        )
        (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
        (repo / "app" / "gateway.py").write_text(
            "import httpx\n\n"
            "async def ping_service(url: str) -> int:\n"
            "    async with httpx.AsyncClient() as client:\n"
            "        resp = await client.get(url)\n"
            "    return resp.status_code\n",
            encoding="utf-8",
        )
        (repo / "tests" / "test_gateway.py").write_text(
            "import httpx\n"
            "import pytest\n\n"
            "from app.gateway import ping_service\n\n"
            "@pytest.mark.anyio\n"
            "async def test_ping_service_ok():\n"
            "    transport = httpx.MockTransport(lambda req: httpx.Response(204))\n"
            "    async with httpx.AsyncClient(transport=transport) as client:\n"
            "        res = await client.get('https://service.local/ping')\n"
            "    assert res.status_code == 204\n",
            encoding="utf-8",
        )
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "base")

        (repo / "app" / "gateway.py").write_text(
            "import httpx\n\n"
            "async def ping_service(url: str) -> int:\n"
            "    async with httpx.AsyncClient() as client:\n"
            "        resp = await client.get(url)\n"
            "    return resp.status_code\n\n"
            "async def fetch_user_tier(\n"
            "    client: httpx.AsyncClient,\n"
            "    user_id: str,\n"
            ") -> str:\n"
            '    """Fetch user tier from remote profile API."""\n'
            "    if not user_id.strip():\n"
            "        raise ValueError('user_id must not be empty')\n"
            "    resp = await client.get(f'https://api.example.com/users/{user_id}')\n"
            "    if resp.status_code == 404:\n"
            "        return 'guest'\n"
            "    if resp.status_code >= 500:\n"
            "        raise RuntimeError('upstream unavailable')\n"
            "    data = resp.json()\n"
            "    return 'vip' if data.get('score', 0) >= 100 else 'standard'\n",
            encoding="utf-8",
        )
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "feat: add async fetch_user_tier")

        fp, _, _ = compute_dependency_fingerprint(repo)
        if fp:
            created_img_tag = f"diffguard-env:{fp[:12]}"

        raw_diff = run_git_diff(repo, base="HEAD~1", head="HEAD")
        fds = enrich_file_diffs(repo, parse_diff_text(raw_diff))
        target_fd = next(fd for fd in fds if fd.file_path == "app/gateway.py")

        cfg = base_cfg.model_copy(
            update={
                "sandbox_mode": "docker",
                "src_dir": "app",
                "sandbox_timeout_sec": 60,
                "enable_prompt_cache": False,
                "max_repair_rounds": 2,
                "max_oracle_reviews_per_pr": 1,
            }
        )

        try:
            with DockerSandboxRunner(repo, cfg) as sb:
                # 1. V1.1 Baseline simulation: no async/IO hints + legacy classifier
                src_text = (repo / "app" / "gateway.py").read_text(encoding="utf-8")
                bare_p0 = f"### Target Module: `app/gateway.py`\n```python\n{src_text}\n```"
                bare_ctx = ContextBundle(
                    file_path="app/gateway.py",
                    p0_diff_and_targets=bare_p0,
                    p1_callee_signatures="",
                    p2_style_examples="",
                    estimated_tokens=estimate_tokens(bare_p0),
                    prompt_text=bare_p0,
                )
                llm_v11 = OpenAILLMClient(config=cfg, cache_path=repo / "cache_v11.json")
                router_v11 = ModelRouter(llm_client=llm_v11, config=cfg)
                agent_v11 = ControlledHealingAgent(
                    router=router_v11,
                    config=cfg,
                    classifier=_LegacyV11Classifier(),
                )
                out_v11 = await agent_v11.generate_and_heal(
                    bare_ctx,
                    "tests/test_diffguard_v11_gateway.py",
                    sb,
                )

                # 2. V1.2 Full: AST async/IO detection + StyleMiner + offline constraints
                cg = CallGraphEngine()
                cg.build(repo)
                v12_ctx = ASTContextSlicer(call_graph=cg).build_context(
                    repo_path=repo,
                    file_diff=target_fd,
                    diff_text=raw_diff,
                    token_budget=6000,
                )
                llm_v12 = OpenAILLMClient(config=cfg, cache_path=repo / "cache_v12.json")
                router_v12 = ModelRouter(llm_client=llm_v12, config=cfg)
                agent_v12 = ControlledHealingAgent(router=router_v12, config=cfg)
                out_v12 = await agent_v12.generate_and_heal(
                    v12_ctx,
                    "tests/test_diffguard_v12_gateway.py",
                    sb,
                )

                # 3. Seeded self-healing checks inside offline Docker
                seeded_missing_marker = (
                    "import httpx\n"
                    "from app.gateway import fetch_user_tier\n\n"
                    "async def test_seeded_missing_marker():\n"
                    "    transport = httpx.MockTransport(\n"
                    "        lambda req: httpx.Response(200, json={'score': 150})\n"
                    "    )\n"
                    "    async with httpx.AsyncClient(transport=transport) as client:\n"
                    "        assert await fetch_user_tier(client, 'u1') == 'vip'\n"
                )
                seeded_live_network = (
                    "import httpx\n"
                    "import pytest\n"
                    "from app.gateway import fetch_user_tier\n\n"
                    "@pytest.mark.anyio\n"
                    "async def test_seeded_live_network():\n"
                    "    async with httpx.AsyncClient() as client:\n"
                    "        assert await fetch_user_tier(client, 'u1') == 'vip'\n"
                )

                llm_s1 = _SeededDraftLLMClient(
                    seeded_missing_marker,
                    OpenAILLMClient(config=cfg, cache_path=repo / "cache_s1.json"),
                )
                r_s1 = ModelRouter(llm_client=llm_s1, config=cfg)
                out_s1 = await ControlledHealingAgent(router=r_s1, config=cfg).generate_and_heal(
                    v12_ctx,
                    "tests/test_diffguard_seed_marker.py",
                    sb,
                )

                llm_s2 = _SeededDraftLLMClient(
                    seeded_live_network,
                    OpenAILLMClient(config=cfg, cache_path=repo / "cache_s2.json"),
                )
                r_s2 = ModelRouter(llm_client=llm_s2, config=cfg)
                out_s2 = await ControlledHealingAgent(router=r_s2, config=cfg).generate_and_heal(
                    v12_ctx,
                    "tests/test_diffguard_seed_net.py",
                    sb,
                )

            res = {
                "context_detection": {
                    "has_async_code": v12_ctx.has_async_code,
                    "external_io_libs": v12_ctx.external_io_libs,
                    "async_framework": v12_ctx.style.async_framework,
                    "async_marker": v12_ctx.style.async_marker,
                    "io_mock_idioms": v12_ctx.style.io_mock_idioms,
                },
                "v11_legacy": {
                    "accepted": out_v11.accepted,
                    "termination_reason": out_v11.termination_reason,
                    "trace_states": [t.state for t in out_v11.traces],
                    "tokens": router_v11.total_tokens,
                    "cost_usd": round(router_v11.total_cost_usd, 6),
                },
                "v12_async_aware": {
                    "accepted": out_v12.accepted,
                    "termination_reason": out_v12.termination_reason,
                    "trace_states": [t.state for t in out_v12.traces],
                    "tokens": router_v12.total_tokens,
                    "cost_usd": round(router_v12.total_cost_usd, 6),
                },
                "seeded_missing_async_marker_heal": {
                    "accepted": out_s1.accepted,
                    "trace_states": [t.state for t in out_s1.traces],
                    "repair_notes": [t.note for t in out_s1.traces if t.state == "REPAIR"],
                    "tokens": r_s1.total_tokens,
                },
                "seeded_offline_network_heal": {
                    "accepted": out_s2.accepted,
                    "trace_states": [t.state for t in out_s2.traces],
                    "repair_notes": [t.note for t in out_s2.traces if t.state == "REPAIR"],
                    "tokens": r_s2.total_tokens,
                },
            }
            print(
                f"   V1.1 accepted={out_v11.accepted} ({[t.state for t in out_v11.traces]}) | "
                f"V1.2 accepted={out_v12.accepted} ({[t.state for t in out_v12.traces]}) | "
                f"Seed1={out_s1.accepted} | Seed2={out_s2.accepted}",
                flush=True,
            )
            return res
        finally:
            if created_img_tag:
                try:
                    client_docker.images.remove(created_img_tag, force=True)
                except Exception:
                    pass


async def run_exp_c_httpx(httpx_repo: Path, base_cfg: DiffGuardConfig) -> list[dict[str, Any]]:
    """Exp C: Benchmark 5 historical commits on encode/httpx (G0 / G1 / G2)."""
    print("[EXP C] Running encode/httpx 5-commit G0/G1/G2 benchmark...", flush=True)
    orig_head = _git(httpx_repo, "rev-parse", "HEAD")
    commits = [
        {"sha": "6d852d3", "label": "AsyncClient/Client send timeout new Request (#3116)"},
        {"sha": "ca51b45", "label": "Keep Client & AsyncClient in sync (#3042)"},
        {"sha": "cabd1c0", "label": "Deprecate app= in favor of WSGI/ASGI transport"},
        {"sha": "12be5c4", "label": "Add socks5h proxy support (#3178)"},
        {"sha": "ce7e14d", "label": "Error on verify as str (#3418)"},
    ]

    cfg_base = base_cfg.model_copy(
        update={
            "sandbox_mode": "docker",
            "src_dir": "httpx",
            "sandbox_timeout_sec": 120,
            "sandbox_pytest_args": ["-m", "not network"],
            "enable_prompt_cache": False,
            "flaky_rounds": 3,
        }
    )

    results: list[dict[str, Any]] = []
    try:
        for item in commits:
            sha = item["sha"]
            print(f"   --- Benchmarking httpx@{sha}: {item['label']} ---", flush=True)
            _build_base_coverage_index(httpx_repo, f"{sha}~1", cfg_base)
            _git(httpx_repo, "checkout", "--force", sha)

            raw_diff = run_git_diff(httpx_repo, base=f"{sha}~1", head=sha)
            fds = enrich_file_diffs(httpx_repo, parse_diff_text(raw_diff))
            src_fds = [fd for fd in fds if not fd.is_test_file and fd.file_path.endswith(".py")]
            cg = CallGraphEngine()
            cg.build(httpx_repo)
            slicer = ASTContextSlicer(call_graph=cg)
            bundles = [slicer.build_context(httpx_repo, fd, raw_diff) for fd in src_fds]

            commit_meta = {
                "sha": sha,
                "label": item["label"],
                "changed_source_files": [fd.file_path for fd in src_fds],
                "has_async_code": any(b.has_async_code for b in bundles),
                "external_io_libs": sorted({lib for b in bundles for lib in b.external_io_libs}),
                "async_marker": next(
                    (b.style.async_marker for b in bundles if b.style.async_marker),
                    "",
                ),
                "io_mock_idioms": sorted(
                    {idiom for b in bundles for idiom in b.style.io_mock_idioms}
                ),
            }

            group_runs: dict[str, Any] = {}
            for group_name, no_ai, max_mut in (
                ("G0", True, 2),
                ("G1", False, 0),
                ("G2", False, 2),
            ):
                g_cfg = cfg_base.model_copy(update={"max_mutation_rounds": max_mut})
                with tempfile.TemporaryDirectory(prefix=f"dg_httpx_{sha}_{group_name}_") as cdir:
                    client = (
                        None
                        if no_ai
                        else OpenAILLMClient(
                            config=g_cfg,
                            cache_path=Path(cdir) / "llm_cache.json",
                        )
                    )
                    t0 = time.perf_counter()
                    verdict = await PipelineOrchestrator(config=g_cfg, llm_client=client).run(
                        RunConfig(
                            repo_path=httpx_repo,
                            base_ref=f"{sha}~1",
                            head_ref=sha,
                            no_ai=no_ai,
                            budget_usd=0.50,
                        )
                    )
                    elapsed_ms = int((time.perf_counter() - t0) * 1000)
                g_summary = _summarize_verdict(verdict, elapsed_ms)
                group_runs[group_name] = g_summary
                print(
                    f"      [{group_name}] status={g_summary['status']} "
                    f"RTS={g_summary['selected_tests']}/{g_summary['total_tests_in_repo']} "
                    f"cov={g_summary['incremental_line_coverage']:.1%} "
                    f"mut={g_summary['mutation_score']:.1%} "
                    f"({g_summary['mutation_killed']}/{g_summary['mutation_total']}) "
                    f"tok={g_summary['total_tokens']} cost=${g_summary['total_cost_usd']:.4f} "
                    f"time={elapsed_ms}ms",
                    flush=True,
                )

            results.append({**commit_meta, "groups": group_runs})
    finally:
        _git(httpx_repo, "checkout", "--force", orig_head)
        shutil.rmtree(httpx_repo / ".diffguard", ignore_errors=True)

    return results


async def main() -> None:
    cfg = DiffGuardConfig()
    if not cfg.llm_api_key:
        raise SystemExit("DIFFGUARD_LLM_API_KEY is not configured in .env")

    click_repo = Path("benchmarks/repos/click").resolve()
    httpx_repo = Path("benchmarks/repos/httpx").resolve()

    exp_a = await run_exp_a_click_regen(click_repo, cfg)
    exp_b = await run_exp_b_async_io_ab(cfg)
    exp_c = await run_exp_c_httpx(httpx_repo, cfg)

    report = {
        "models": {"tier1": cfg.tier1_model, "tier2": cfg.tier2_model},
        "exp_a_click_7e2545f4_task_a": exp_a,
        "exp_b_offline_async_io_ab": exp_b,
        "exp_c_httpx_5_commits": exp_c,
    }
    out_path = Path("benchmarks/results/v12_async_httpx_report.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"Saved V1.2 verification report to {out_path}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
