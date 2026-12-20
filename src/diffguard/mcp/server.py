"""Async lazy-loaded MCP server built on the official `mcp` Python SDK.

CRITICAL: Do NOT import `mcp` or `starlette` at module top level so CLI cold start stays fast.
The SDK is imported exclusively inside `build_official_mcp_server()` and `run_mcp_stdio_server()`.
"""

import ast
import asyncio
import json
import logging
import sys
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from typing import Any

import diffguard
from diffguard import get_diffguard_version
from diffguard.config import DiffGuardConfig
from diffguard.diff_engine.context import DiffContext
from diffguard.impact.call_graph import CallGraphEngine
from diffguard.impact.coverage_map import CoverageMapIndex
from diffguard.impact.selector import ImpactSelector
from diffguard.models.diff import ChangeType
from diffguard.models.pipeline import RunConfig
from diffguard.mutation.generator import MutantGenerator, select_stratified_mutants
from diffguard.pipeline.gate import NO_APPLICABLE_MUTANTS_HINT
from diffguard.pipeline.orchestrator import PipelineOrchestrator
from diffguard.utils import (
    clean_coverage_context_test_id,
    detect_repo_src_dir,
    normalize_repo_path,
    resolve_target_test_path,
)

ProgressCallback = Callable[[int, int, str], Awaitable[None]]


def _get_package_path() -> str:
    return str(Path(diffguard.__file__).resolve()) if diffguard.__file__ else ""


def _tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "diffguard_mutation_hints",
            "description": (
                "Fast (<150ms, no pytest execution) static tree-sitter inspection of git changes. "
                "Returns changed symbols, target existing test files to edit, and Diff-level "
                "AST boundary mutation points with actionable `kill_hint` assertions."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo_path": {
                        "type": "string",
                        "description": "Path to target Git repository (defaults to server repo).",
                    },
                    "base_ref": {
                        "type": "string",
                        "default": "HEAD",
                        "description": "Base git ref to diff against (e.g. 'HEAD' or 'main').",
                    },
                    "head_ref": {
                        "type": "string",
                        "default": "HEAD",
                        "description": "Head git ref when working_tree and staged are false.",
                    },
                    "working_tree": {
                        "type": "boolean",
                        "default": True,
                        "description": "Inspect live uncommitted working tree + untracked files.",
                    },
                    "staged": {
                        "type": "boolean",
                        "default": False,
                        "description": "Inspect staged index (`git diff --cached`).",
                    },
                    "max_mutants": {
                        "type": "integer",
                        "default": 25,
                        "description": "Max stratified mutation hints to return (0 = all).",
                    },
                },
            },
        },
        {
            "name": "diffguard_select_tests",
            "description": (
                "Run Hybrid Dynamic + Static Regression Test Selection (RTS) on git changes "
                "using content-addressed coverage + SQLite call-graph reverse BFS."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo_path": {"type": "string"},
                    "base_ref": {"type": "string", "default": "HEAD"},
                    "head_ref": {"type": "string", "default": "HEAD"},
                    "working_tree": {"type": "boolean", "default": True},
                    "staged": {"type": "boolean", "default": False},
                    "static_only": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Skip full-suite fallback when coverage cache is missing "
                            "(returns recall_confidence='LOW_STATIC_ONLY')."
                        ),
                    },
                    "fast": {
                        "type": "boolean",
                        "default": False,
                        "description": "Deprecated alias for `static_only`.",
                    },
                },
            },
        },
        {
            "name": "diffguard_check_diff",
            "description": (
                "Deterministic zero-LLM verification gate for local Coding Agents: runs impacted "
                "pytest subset, computes incremental line/branch coverage, and executes stratified "
                "Diff-level AST mutation testing with `audit-ro` isolation and progress events."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo_path": {"type": "string"},
                    "base_ref": {"type": "string", "default": "HEAD"},
                    "head_ref": {"type": "string", "default": "HEAD"},
                    "working_tree": {"type": "boolean", "default": True},
                    "staged": {"type": "boolean", "default": False},
                    "static_only": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Skip full-suite fallback when coverage cache is missing "
                            "(returns verdict PARTIAL and recall_confidence='LOW_STATIC_ONLY')."
                        ),
                    },
                    "fast": {
                        "type": "boolean",
                        "default": False,
                        "description": "Deprecated alias for `static_only`.",
                    },
                    "max_mutants": {
                        "type": "integer",
                        "default": 12,
                        "description": "Max stratified mutants to evaluate (0 = unlimited).",
                    },
                    "time_budget_sec": {
                        "type": "number",
                        "default": 20,
                        "description": "Wall-clock budget in seconds before graceful truncation.",
                    },
                    "skip_unsafe_local": {
                        "type": "boolean",
                        "default": True,
                        "description": (
                            "Skip mutating functions containing high-risk destructive calls "
                            "in local sandbox mode."
                        ),
                    },
                    "allow_full_fallback": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Allow full-repo pytest --cov fallback when coverage cache is missing "
                            "(default false uses on-demand local coverage)."
                        ),
                    },
                    "mutation_workers": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 4,
                        "description": "Controlled parallel workers for mutant execution (1-4).",
                    },
                },
            },
        },
        {
            "name": "diffguard_index_repo",
            "description": (
                "Build or refresh `.diffguard/index.db` (SQLite call graph) and per-test "
                "dynamic coverage map via `pytest --cov-context=test`."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo_path": {"type": "string"},
                    "src_dir": {"type": "string", "default": "src"},
                    "test_cmd": {"type": "string", "default": "pytest"},
                },
            },
        },
    ]


def _extract_parametrize_names(decorators: list[ast.expr]) -> set[str]:
    names: set[str] = set()
    for dec in decorators:
        if not isinstance(dec, ast.Call):
            continue
        func_name = ""
        if isinstance(dec.func, ast.Attribute):
            func_name = dec.func.attr
        elif isinstance(dec.func, ast.Name):
            func_name = dec.func.id
        if func_name != "parametrize" or not dec.args:
            continue
        arg0 = dec.args[0]
        if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
            for part in arg0.value.split(","):
                clean = part.strip()
                if clean:
                    names.add(clean)
        elif isinstance(arg0, (ast.List, ast.Tuple)):
            for elt in arg0.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    names.add(elt.value.strip())
    return names


def _find_test_node_meta(
    tree: ast.Module,
    class_name: str | None,
    func_name: str,
) -> dict[str, Any] | None:
    nodes: list[ast.stmt] = tree.body
    if class_name is not None:
        target_cls: ast.ClassDef | None = None
        for stmt in tree.body:
            if isinstance(stmt, ast.ClassDef) and stmt.name == class_name:
                target_cls = stmt
                break
        if target_cls is None:
            return None
        nodes = target_cls.body

    for stmt in nodes:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name == func_name:
            param_names = _extract_parametrize_names(stmt.decorator_list)
            raw_args = [
                a.arg
                for a in (*stmt.args.posonlyargs, *stmt.args.args, *stmt.args.kwonlyargs)
                if a.arg not in ("self", "cls")
            ]
            fixtures = [a for a in raw_args if a not in param_names]
            return {
                "start_line": int(stmt.lineno),
                "end_line": int(stmt.end_lineno or stmt.lineno),
                "fixtures": fixtures,
                "is_async": isinstance(stmt, ast.AsyncFunctionDef),
            }
    return None


def extract_test_exemplars(
    repo_path: Path,
    raw_test_ids: Iterable[str],
    max_exemplars: int = 5,
) -> list[dict[str, Any]]:
    """Return normalized test exemplars (stripping `|run`/`|setup`/`|teardown` suffixes)."""
    resolved = repo_path.resolve()
    ast_cache: dict[str, ast.Module | None] = {}
    seen_ids: set[str] = set()
    exemplars: list[dict[str, Any]] = []

    for raw_id in raw_test_ids:
        if len(exemplars) >= max_exemplars:
            break
        cleaned = clean_coverage_context_test_id(raw_id)
        if cleaned is None:
            raw_strip = str(raw_id).strip()
            if "::" in raw_strip:
                cleaned = raw_strip
            else:
                continue
        if cleaned in seen_ids:
            continue
        seen_ids.add(cleaned)

        parts = cleaned.split("::")
        rel_file = normalize_repo_path(parts[0])
        qual_parts = [p.split("[", 1)[0] for p in parts[1:] if p]
        if not qual_parts:
            continue
        class_name = qual_parts[-2] if len(qual_parts) >= 2 else None
        func_name = qual_parts[-1]

        if rel_file not in ast_cache:
            abs_file = resolved / rel_file
            if abs_file.is_file():
                try:
                    ast_cache[rel_file] = ast.parse(
                        abs_file.read_text(encoding="utf-8", errors="replace"),
                        filename=rel_file,
                    )
                except (OSError, SyntaxError):
                    ast_cache[rel_file] = None
            else:
                ast_cache[rel_file] = None

        tree = ast_cache[rel_file]
        meta = _find_test_node_meta(tree, class_name, func_name) if tree is not None else None
        exemplars.append(
            {
                "test_node_id": cleaned,
                "file_path": rel_file,
                "start_line": meta["start_line"] if meta else None,
                "end_line": meta["end_line"] if meta else None,
                "fixtures": meta["fixtures"] if meta else [],
                "is_async": meta["is_async"] if meta else False,
            }
        )
    return exemplars


class DiffGuardMCPServer:
    """Async deterministic DiffGuard tool dispatcher shared by CLI & official MCP Server."""

    def __init__(
        self,
        default_repo_path: Path | None = None,
        config: DiffGuardConfig | None = None,
    ) -> None:
        self.default_repo_path = (default_repo_path or Path.cwd()).resolve()
        self.config = config or DiffGuardConfig()

    def _resolve_repo(self, args: dict[str, Any]) -> Path:
        raw = str(args.get("repo_path") or "").strip()
        return Path(raw).resolve() if raw else self.default_repo_path

    def _build_diff_context(self, args: dict[str, Any]) -> DiffContext:
        repo = self._resolve_repo(args)
        working_tree = bool(args.get("working_tree", True))
        staged = bool(args.get("staged", False))
        base_ref = str(args.get("base_ref") or ("HEAD" if (working_tree or staged) else "HEAD~1"))
        head_ref = str(args.get("head_ref") or "HEAD")
        return DiffContext.build(
            repo,
            base_ref=base_ref,
            head_ref=head_ref,
            working_tree=working_tree,
            staged=staged,
            configured_src_dir=self.config.src_dir,
            critical_file_globs=self.config.critical_file_globs,
        )

    async def call_tool_async(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        progress_callback: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        args = arguments or {}
        if name == "diffguard_mutation_hints":
            return await asyncio.to_thread(self._tool_mutation_hints, args)
        if name == "diffguard_select_tests":
            return await asyncio.to_thread(self._tool_select_tests, args)
        if name == "diffguard_check_diff":
            return await self._tool_check_diff_async(args, progress_callback=progress_callback)
        if name == "diffguard_index_repo":
            return await asyncio.to_thread(self._tool_index_repo, args)
        raise ValueError(f"Unknown MCP tool: {name}")

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Synchronous convenience wrapper for non-async tests/callers."""
        return asyncio.run(self.call_tool_async(name, arguments))

    def _tool_mutation_hints(self, args: dict[str, Any]) -> dict[str, Any]:
        ctx = self._build_diff_context(args)
        repo = ctx.repo_path
        max_mutants = int(args.get("max_mutants", 25))
        source_diffs = [
            fd
            for fd in ctx.file_diffs
            if not fd.is_test_file and fd.change_type != ChangeType.DELETED
        ]

        gen = MutantGenerator(include_v15=self.config.mutation_include_v15)
        all_mutants, skipped_eq = gen.generate_for_diffs(repo, ctx.file_diffs)
        sampled = select_stratified_mutants(all_mutants, max_mutants)

        target_test_files = {
            fd.file_path: resolve_target_test_path(repo, fd.file_path, ctx.src_dir)
            for fd in source_diffs
            if fd.file_path.endswith(".py")
        }

        has_py_source = any(fd.file_path.endswith(".py") for fd in source_diffs)
        if all_mutants:
            mutation_status = "HAS_MUTANTS"
            semantic_blind_spot_hint: str | None = None
        elif has_py_source:
            mutation_status = "NO_APPLICABLE_MUTANTS"
            semantic_blind_spot_hint = NO_APPLICABLE_MUTANTS_HINT
        else:
            mutation_status = "NO_SOURCE_DIFF"
            semantic_blind_spot_hint = None

        return {
            "diffguard_version": get_diffguard_version(),
            "package_path": _get_package_path(),
            "repo_path": str(repo),
            "changed_source_files": [
                {
                    "file_path": fd.file_path,
                    "change_type": fd.change_type.value,
                    "added_lines": fd.added_lines,
                    "deleted_lines": fd.deleted_lines,
                    "changed_symbols": [s.symbol_name for s in fd.changed_symbols],
                    "recommended_test_file": target_test_files.get(fd.file_path),
                    "test_file_exists": (
                        (repo / target_test_files[fd.file_path]).is_file()
                        if fd.file_path in target_test_files
                        else False
                    ),
                }
                for fd in source_diffs
            ],
            "total_candidate_mutants": len(all_mutants),
            "skipped_equivalent_nodes": skipped_eq,
            "mutation_status": mutation_status,
            "semantic_blind_spot_hint": semantic_blind_spot_hint,
            "mutation_checkpoints": [
                {
                    "mutant_id": gm.mutant.mutant_id,
                    "file_path": gm.mutant.file_path,
                    "line_no": gm.mutant.line_no,
                    "end_line": gm.mutant.end_line,
                    "operator": gm.mutant.operator_name,
                    "original_code": gm.mutant.original_code,
                    "mutated_code": gm.mutant.mutated_code,
                    "kill_hint": gm.mutant.kill_hint,
                }
                for gm in sampled
            ],
        }

    def _tool_select_tests(self, args: dict[str, Any]) -> dict[str, Any]:
        ctx = self._build_diff_context(args)
        repo = ctx.repo_path
        static_only = bool(args.get("static_only", False) or args.get("fast", False))

        cg = CallGraphEngine()
        cg.build(repo)
        cov_cache = CoverageMapIndex.default_cache_path(repo)
        cov_idx = CoverageMapIndex.load(cov_cache) if cov_cache.is_file() else None

        selector = ImpactSelector(
            call_graph=cg,
            coverage_index=cov_idx,
            max_bfs_depth=self.config.max_bfs_depth,
            max_index_commit_lag=self.config.max_index_commit_lag,
        )
        impact = selector.select(
            repo,
            ctx.file_diffs,
            head_ref=ctx.head_ref,
            working_tree=ctx.working_tree,
            staged=ctx.staged,
            allow_static_cold_start=static_only,
        )
        recommended_files = {
            fd.file_path: resolve_target_test_path(
                repo,
                fd.file_path,
                ctx.src_dir,
                selected_tests=impact.selected_tests,
            )
            for fd in ctx.file_diffs
            if not fd.is_test_file
            and fd.change_type != ChangeType.DELETED
            and fd.file_path.endswith(".py")
        }
        return {
            "selected_tests": impact.selected_tests,
            "total_tests_in_repo": impact.total_tests_in_repo,
            "reduction_ratio": impact.reduction_ratio,
            "fallback_full_run": impact.fallback_full_run,
            "fallback_reason": impact.fallback_reason,
            "recall_confidence": impact.recall_confidence,
            "recommended_test_files": recommended_files,
            "exemplars": extract_test_exemplars(repo, impact.selected_tests),
            "selection_reasons": [r.model_dump() for r in impact.selection_reasons[:50]],
        }

    async def _tool_check_diff_async(
        self,
        args: dict[str, Any],
        *,
        progress_callback: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        ctx = await asyncio.to_thread(self._build_diff_context, args)
        repo = ctx.repo_path
        static_only = bool(args.get("static_only", False) or args.get("fast", False))
        allow_full_fallback = bool(args.get("allow_full_fallback", False))
        on_demand_coverage = (not static_only) and (not allow_full_fallback)
        max_mutants = int(args.get("max_mutants", 12))
        raw_budget = args.get("time_budget_sec", self.config.mcp_time_budget_sec)
        time_budget_sec = float(raw_budget) if raw_budget is not None else None

        updates: dict[str, Any] = {
            "src_dir": ctx.src_dir,
            "max_mutants_per_run": max(0, max_mutants),
            "skip_unsafe_local": bool(args.get("skip_unsafe_local", True)),
        }
        if "mutation_workers" in args and args["mutation_workers"] is not None:
            updates["mutation_workers"] = max(1, min(4, int(args["mutation_workers"])))

        eff_cfg = self.config.model_copy(update=updates)
        run_cfg = RunConfig(
            repo_path=repo,
            base_ref=ctx.base_ref,
            head_ref=ctx.head_ref,
            working_tree=ctx.working_tree,
            staged=ctx.staged,
            static_only=static_only,
            on_demand_coverage=on_demand_coverage,
            time_budget_sec=time_budget_sec,
        )
        verdict = await PipelineOrchestrator(config=eff_cfg).run(
            run_cfg,
            diff_context=ctx,
            progress_callback=progress_callback,
        )

        recommended_files = {
            fd.file_path: resolve_target_test_path(
                repo,
                fd.file_path,
                ctx.src_dir,
                selected_tests=verdict.impact.selected_tests,
            )
            for fd in ctx.file_diffs
            if not fd.is_test_file
            and fd.change_type != ChangeType.DELETED
            and fd.file_path.endswith(".py")
        }

        ms = verdict.mutation_summary
        has_py_source = any(
            not fd.is_test_file
            and fd.change_type != ChangeType.DELETED
            and fd.file_path.endswith(".py")
            for fd in ctx.file_diffs
        )
        if ms is not None:
            mutation_status = "EVALUATED"
            semantic_blind_spot_hint: str | None = None
        elif verdict.truncated:
            mutation_status = "TRUNCATED"
            semantic_blind_spot_hint = None
        elif has_py_source:
            mutation_status = "NO_APPLICABLE_MUTANTS"
            semantic_blind_spot_hint = NO_APPLICABLE_MUTANTS_HINT
        else:
            mutation_status = "NO_SOURCE_DIFF"
            semantic_blind_spot_hint = None
        return {
            "diffguard_version": get_diffguard_version(),
            "package_path": _get_package_path(),
            "gate_status": verdict.status.value,
            "verdict": verdict.status.value,
            "recall_confidence": verdict.recall_confidence,
            "truncated": verdict.truncated,
            "mutation_status": mutation_status,
            "semantic_blind_spot_hint": semantic_blind_spot_hint,
            "summary_reasons": verdict.summary_reasons,
            "incremental_line_coverage": verdict.incremental_line_coverage,
            "incremental_branch_coverage": verdict.incremental_branch_coverage,
            "uncovered_lines_by_file": verdict.uncovered_lines_by_file,
            "untracked_non_py_files": verdict.untracked_non_py_files,
            "deletion_audit_warnings": verdict.deletion_audit_warnings,
            "hook_fallback_count": verdict.hook_fallback_count,
            "recommended_test_files": recommended_files,
            "exemplars": await asyncio.to_thread(
                extract_test_exemplars, repo, verdict.impact.selected_tests
            ),
            "rts": {
                "selected_count": len(verdict.impact.selected_tests),
                "total_tests_in_repo": verdict.impact.total_tests_in_repo,
                "reduction_ratio": verdict.impact.reduction_ratio,
                "fallback_full_run": verdict.impact.fallback_full_run,
                "recall_confidence": verdict.impact.recall_confidence,
            },
            "mutation": (
                {
                    "mutation_score": ms.mutation_score,
                    "covered_mutation_score": ms.covered_mutation_score,
                    "evaluated": ms.total_generated,
                    "total_candidates": ms.total_candidates,
                    "sampled": ms.sampled,
                    "truncated": ms.truncated,
                    "killed": ms.killed,
                    "timeout_killed": ms.timeout_killed,
                    "timeout_count": ms.timeout_count,
                    "survived": ms.survived,
                    "no_coverage": ms.no_coverage,
                    "no_tests": ms.no_tests,
                    "invalid": ms.invalid,
                    "unsafe_local": ms.unsafe_local,
                    "hook_missed": ms.hook_missed,
                    "unsafe_skipped": ms.unsafe_skipped,
                    "hook_fallback_count": ms.hook_fallback_count,
                    "unsafe_warnings": ms.unsafe_warnings,
                    "no_coverage_mutants": [
                        {
                            "mutant_id": m.mutant_id,
                            "file_path": m.file_path,
                            "line_no": m.line_no,
                            "end_line": m.end_line,
                            "operator": m.operator_name,
                            "original_code": m.original_code,
                            "mutated_code": m.mutated_code,
                            "kill_hint": m.kill_hint,
                        }
                        for m in ms.no_coverage_mutants
                    ],
                    "survived_mutants": [
                        {
                            "mutant_id": m.mutant_id,
                            "file_path": m.file_path,
                            "line_no": m.line_no,
                            "end_line": m.end_line,
                            "operator": m.operator_name,
                            "original_code": m.original_code,
                            "mutated_code": m.mutated_code,
                            "kill_hint": m.kill_hint,
                        }
                        for m in ms.survived_mutants
                    ],
                }
                if ms is not None
                else None
            ),
            "baseline_failures": [
                {
                    "test_name": b.failed_test_name,
                    "category": b.category.value,
                    "error_summary": b.error_summary,
                    "traceback_tail": b.traceback_tail,
                }
                for b in verdict.suspected_bugs
            ],
        }

    def _tool_index_repo(self, args: dict[str, Any]) -> dict[str, Any]:
        repo = self._resolve_repo(args)
        src_dir = str(args.get("src_dir") or detect_repo_src_dir(repo, self.config.src_dir))
        test_cmd = str(args.get("test_cmd") or "pytest")

        cg = CallGraphEngine()
        cg.build(repo)
        cov_idx = CoverageMapIndex.run_and_build(
            repo_root=repo,
            src_dir=src_dir,
            test_cmd=test_cmd,
            python_exe=self.config.target_python,
        )
        return {
            "repo_path": str(repo),
            "indexed_commit": cov_idx.indexed_commit,
            "call_graph_nodes": cg.graph.number_of_nodes(),
            "call_graph_edges": cg.graph.number_of_edges(),
            "indexed_tests": len(cov_idx.all_tests),
            "measured_files": len(cov_idx.line_to_tests),
        }


def build_official_mcp_server(
    repo_path: Path | None = None,
    config: DiffGuardConfig | None = None,
) -> Any:
    """Create the official `mcp.server.lowlevel.Server` (lazy-imports `mcp` SDK)."""
    import mcp.types as types
    from mcp.server.lowlevel import Server

    dispatcher = DiffGuardMCPServer(default_repo_path=repo_path, config=config)

    async def _on_list_tools(
        ctx: Any,
        params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        tools = [
            types.Tool(
                name=defn["name"],
                description=defn["description"],
                input_schema=defn["inputSchema"],
            )
            for defn in _tool_definitions()
        ]
        return types.ListToolsResult(tools=tools)

    async def _on_call_tool(
        ctx: Any,
        params: types.CallToolRequestParams,
    ) -> types.CallToolResult:
        async def _send_progress(done: int, total: int, message: str) -> None:
            await ctx.session.report_progress(
                progress=float(done),
                total=float(total),
                message=message,
            )

        try:
            payload = await dispatcher.call_tool_async(
                params.name,
                params.arguments or {},
                progress_callback=_send_progress,
            )
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text=json.dumps(payload, indent=2, ensure_ascii=False),
                    )
                ],
                structured_content=payload,
                is_error=False,
            )
        except Exception as exc:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"DiffGuard tool error: {exc}")],
                is_error=True,
            )

    return Server(
        name="diffguard",
        version=get_diffguard_version(),
        on_list_tools=_on_list_tools,
        on_call_tool=_on_call_tool,
    )


async def _serve_stdio_async(
    repo_path: Path | None = None,
    config: DiffGuardConfig | None = None,
) -> None:
    from mcp.server.stdio import stdio_server

    server = build_official_mcp_server(repo_path=repo_path, config=config)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )


def run_mcp_stdio_server(
    repo_path: Path | None = None,
    config: DiffGuardConfig | None = None,
) -> None:
    """Run the official async MCP server over `stdin`/`stdout`."""
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, force=True)
    asyncio.run(_serve_stdio_async(repo_path=repo_path, config=config))
