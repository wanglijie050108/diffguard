"""Zero-bloat MCP (Model Context Protocol) stdio server for Claude Code, Cursor & Antigravity.

Turns DiffGuard into a deterministic test-selection, incremental-coverage, and Diff-level
AST mutation verification engine that local Coding Agents can invoke before/after writing tests.
"""

import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any, BinaryIO

from diffguard.config import DiffGuardConfig
from diffguard.diff_engine.git_parser import parse_diff_text, run_git_diff
from diffguard.diff_engine.symbol_locator import enrich_file_diffs
from diffguard.impact.call_graph import CallGraphEngine
from diffguard.impact.coverage_map import CoverageMapIndex
from diffguard.impact.selector import ImpactSelector
from diffguard.models.diff import ChangeType
from diffguard.models.pipeline import RunConfig
from diffguard.mutation.generator import MutantGenerator, select_stratified_mutants
from diffguard.pipeline.orchestrator import PipelineOrchestrator
from diffguard.utils import detect_repo_src_dir, resolve_target_test_path

SUPPORTED_MCP_VERSIONS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18"})
DEFAULT_MCP_VERSION = "2024-11-05"


def _tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "diffguard_mutation_hints",
            "description": (
                "Fast (<200ms, no pytest execution) static AST inspection of current git changes. "
                "Returns changed symbols, target existing test files to edit, and Diff-level "
                "AST boundary mutation points with actionable `kill_hint` assertions to write."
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
                "using hunk-aligned base coverage + import-scoped call-graph reverse BFS."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo_path": {"type": "string"},
                    "base_ref": {"type": "string", "default": "HEAD"},
                    "head_ref": {"type": "string", "default": "HEAD"},
                    "working_tree": {"type": "boolean", "default": True},
                    "staged": {"type": "boolean", "default": False},
                    "fast": {
                        "type": "boolean",
                        "default": False,
                        "description": "Skip full-suite fallback when coverage cache is missing.",
                    },
                },
            },
        },
        {
            "name": "diffguard_check_diff",
            "description": (
                "Deterministic zero-LLM verification gate for local Coding Agents: runs impacted "
                "pytest subset, computes incremental line/branch coverage, and executes stratified "
                "Diff-level AST mutation testing. Returns uncovered lines and surviving mutants "
                "with `kill_hint` guidance so you can strengthen assertions in existing test files."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo_path": {"type": "string"},
                    "base_ref": {"type": "string", "default": "HEAD"},
                    "head_ref": {"type": "string", "default": "HEAD"},
                    "working_tree": {"type": "boolean", "default": True},
                    "staged": {"type": "boolean", "default": False},
                    "fast": {
                        "type": "boolean",
                        "default": False,
                        "description": "Skip full-suite fallback when coverage cache is missing.",
                    },
                    "max_mutants": {
                        "type": "integer",
                        "default": 12,
                        "description": "Max stratified mutants to evaluate (0 = unlimited).",
                    },
                    "skip_unsafe_local": {
                        "type": "boolean",
                        "default": True,
                        "description": (
                            "Skip mutating functions containing high-risk destructive calls "
                            "(`shutil.rmtree`, `os.system`, destructive SQL) in local mode."
                        ),
                    },
                },
            },
        },
        {
            "name": "diffguard_index_repo",
            "description": (
                "Build or refresh `.diffguard/cache/` (static call graph + per-test dynamic "
                "coverage map via `pytest --cov-context=test`) for fast, accurate test selection."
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


class DiffGuardMCPServer:
    """In-process & stdio JSON-RPC 2.0 MCP server wrapping deterministic DiffGuard engines."""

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

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        args = arguments or {}
        if name == "diffguard_mutation_hints":
            return self._tool_mutation_hints(args)
        if name == "diffguard_select_tests":
            return self._tool_select_tests(args)
        if name == "diffguard_check_diff":
            return self._tool_check_diff(args)
        if name == "diffguard_index_repo":
            return self._tool_index_repo(args)
        raise ValueError(f"Unknown MCP tool: {name}")

    def _tool_mutation_hints(self, args: dict[str, Any]) -> dict[str, Any]:
        repo = self._resolve_repo(args)
        working_tree = bool(args.get("working_tree", True))
        staged = bool(args.get("staged", False))
        base_ref = str(args.get("base_ref") or ("HEAD" if (working_tree or staged) else "HEAD~1"))
        head_ref = str(args.get("head_ref") or "HEAD")
        max_mutants = int(args.get("max_mutants", 25))

        raw_diff = run_git_diff(
            repo,
            base=base_ref,
            head=head_ref,
            working_tree=working_tree,
            staged=staged,
        )
        file_diffs = enrich_file_diffs(repo, parse_diff_text(raw_diff))
        source_diffs = [
            fd for fd in file_diffs if not fd.is_test_file and fd.change_type != ChangeType.DELETED
        ]

        gen = MutantGenerator(include_v15=self.config.mutation_include_v15)
        all_mutants, skipped_eq = gen.generate_for_diffs(repo, file_diffs)
        sampled = select_stratified_mutants(all_mutants, max_mutants)

        eff_src_dir = detect_repo_src_dir(repo, self.config.src_dir)
        target_test_files = {
            fd.file_path: resolve_target_test_path(repo, fd.file_path, eff_src_dir)
            for fd in source_diffs
            if fd.file_path.endswith(".py")
        }

        return {
            "repo_path": str(repo),
            "changed_source_files": [
                {
                    "file_path": fd.file_path,
                    "change_type": fd.change_type.value,
                    "added_lines": fd.added_lines,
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
            "mutation_checkpoints": [
                {
                    "mutant_id": gm.mutant.mutant_id,
                    "file_path": gm.mutant.file_path,
                    "line_no": gm.mutant.line_no,
                    "operator": gm.mutant.operator_name,
                    "original_code": gm.mutant.original_code,
                    "mutated_code": gm.mutant.mutated_code,
                    "kill_hint": gm.mutant.kill_hint,
                }
                for gm in sampled
            ],
        }

    def _tool_select_tests(self, args: dict[str, Any]) -> dict[str, Any]:
        repo = self._resolve_repo(args)
        working_tree = bool(args.get("working_tree", True))
        staged = bool(args.get("staged", False))
        base_ref = str(args.get("base_ref") or ("HEAD" if (working_tree or staged) else "HEAD~1"))
        head_ref = str(args.get("head_ref") or "HEAD")

        raw_diff = run_git_diff(
            repo,
            base=base_ref,
            head=head_ref,
            working_tree=working_tree,
            staged=staged,
        )
        file_diffs = enrich_file_diffs(repo, parse_diff_text(raw_diff))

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
            file_diffs,
            head_ref=head_ref,
            working_tree=working_tree,
            staged=staged,
            allow_static_cold_start=bool(args.get("fast", False)),
        )
        eff_src_dir = detect_repo_src_dir(repo, self.config.src_dir)
        recommended_files = {
            fd.file_path: resolve_target_test_path(
                repo,
                fd.file_path,
                eff_src_dir,
                selected_tests=impact.selected_tests,
            )
            for fd in file_diffs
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
            "recommended_test_files": recommended_files,
            "selection_reasons": [r.model_dump() for r in impact.selection_reasons[:50]],
        }

    def _tool_check_diff(self, args: dict[str, Any]) -> dict[str, Any]:
        repo = self._resolve_repo(args)
        working_tree = bool(args.get("working_tree", True))
        staged = bool(args.get("staged", False))
        base_ref = str(args.get("base_ref") or ("HEAD" if (working_tree or staged) else "HEAD~1"))
        head_ref = str(args.get("head_ref") or "HEAD")
        max_mutants = int(args.get("max_mutants", 12))

        eff_cfg = self.config.model_copy(
            update={
                "max_mutants_per_run": max(0, max_mutants),
                "skip_unsafe_local": bool(args.get("skip_unsafe_local", True)),
                "sandbox_mode": (
                    "local" if self.config.sandbox_mode == "auto" else self.config.sandbox_mode
                ),
            }
        )
        run_cfg = RunConfig(
            repo_path=repo,
            base_ref=base_ref,
            head_ref=head_ref,
            working_tree=working_tree,
            staged=staged,
            fast_static_only=bool(args.get("fast", False)),
            no_ai=True,
        )
        verdict = asyncio.run(PipelineOrchestrator(config=eff_cfg).run(run_cfg))

        raw_diff = run_git_diff(
            repo,
            base=base_ref,
            head=head_ref,
            working_tree=working_tree,
            staged=staged,
        )
        file_diffs = parse_diff_text(raw_diff)
        recommended_files = {
            fd.file_path: resolve_target_test_path(
                repo,
                fd.file_path,
                eff_cfg.src_dir,
                selected_tests=verdict.impact.selected_tests,
            )
            for fd in file_diffs
            if not fd.is_test_file
            and fd.change_type != ChangeType.DELETED
            and fd.file_path.endswith(".py")
        }

        ms = verdict.mutation_summary
        return {
            "gate_status": verdict.status.value,
            "summary_reasons": verdict.summary_reasons,
            "incremental_line_coverage": verdict.incremental_line_coverage,
            "incremental_branch_coverage": verdict.incremental_branch_coverage,
            "uncovered_lines_by_file": verdict.uncovered_lines_by_file,
            "untracked_non_py_files": verdict.untracked_non_py_files,
            "hook_fallback_count": verdict.hook_fallback_count,
            "recommended_test_files": recommended_files,
            "rts": {
                "selected_count": len(verdict.impact.selected_tests),
                "total_tests_in_repo": verdict.impact.total_tests_in_repo,
                "reduction_ratio": verdict.impact.reduction_ratio,
                "fallback_full_run": verdict.impact.fallback_full_run,
            },
            "mutation": (
                {
                    "mutation_score": ms.mutation_score,
                    "covered_mutation_score": ms.covered_mutation_score,
                    "evaluated": ms.total_generated,
                    "total_candidates": ms.total_candidates,
                    "sampled": ms.sampled,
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

    def handle_jsonrpc_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Process a single JSON-RPC 2.0 request or notification."""
        method = str(msg.get("method") or "")
        has_id = "id" in msg
        req_id = msg.get("id")
        params = msg.get("params") or {}

        if not has_id:
            # Notifications (e.g. `notifications/initialized`) require no response.
            return None

        if method == "initialize":
            client_ver = str(params.get("protocolVersion") or DEFAULT_MCP_VERSION)
            negotiated = client_ver if client_ver in SUPPORTED_MCP_VERSIONS else DEFAULT_MCP_VERSION
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": negotiated,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "diffguard", "version": "3.0.0"},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": _tool_definitions()},
            }

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments")
            if not isinstance(tool_args, dict):
                tool_args = {}
            try:
                payload = self.call_tool(tool_name, tool_args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(payload, indent=2, ensure_ascii=False),
                            }
                        ],
                        "structuredContent": payload,
                        "isError": False,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"DiffGuard tool error: {exc}"}],
                        "isError": True,
                    },
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def _read_mcp_frame(in_stream: BinaryIO) -> tuple[dict[str, Any] | None, bool]:
    """Read either a newline-delimited JSON-RPC frame or a Content-Length framed message.

    Returns `(parsed_json_or_None_on_eof, used_content_length_framing)`.
    """
    while True:
        first_line = in_stream.readline()
        if not first_line:
            return None, False
        stripped = first_line.strip()
        if not stripped:
            continue

        if stripped.lower().startswith(b"content-length:"):
            length_str = stripped.split(b":", 1)[1].strip().decode("ascii", errors="replace")
            content_length = int(length_str)
            # Consume remaining headers up to empty line
            while True:
                hdr = in_stream.readline()
                if not hdr or not hdr.strip():
                    break
            body = in_stream.read(content_length)
            if not body:
                return None, True
            return json.loads(body.decode("utf-8")), True

        return json.loads(stripped.decode("utf-8")), False


def _write_mcp_frame(
    out_stream: BinaryIO,
    response: dict[str, Any],
    use_content_length: bool,
) -> None:
    encoded = json.dumps(response, ensure_ascii=False).encode("utf-8")
    if use_content_length:
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        out_stream.write(header + encoded)
    else:
        out_stream.write(encoded + b"\n")
    out_stream.flush()


def run_mcp_stdio_server(
    repo_path: Path | None = None,
    config: DiffGuardConfig | None = None,
    in_stream: BinaryIO | None = None,
    out_stream: BinaryIO | None = None,
) -> None:
    """Run the blocking MCP JSON-RPC 2.0 loop over `stdin`/`stdout`."""
    # Ensure logging never pollutes stdout JSON-RPC channel.
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, force=True)

    server = DiffGuardMCPServer(default_repo_path=repo_path, config=config)
    reader = in_stream or sys.stdin.buffer
    writer = out_stream or sys.stdout.buffer

    while True:
        try:
            msg, framed = _read_mcp_frame(reader)
        except json.JSONDecodeError as exc:
            err_resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            _write_mcp_frame(writer, err_resp, use_content_length=False)
            continue

        if msg is None:
            break

        resp = server.handle_jsonrpc_message(msg)
        if resp is not None:
            _write_mcp_frame(writer, resp, use_content_length=framed)
