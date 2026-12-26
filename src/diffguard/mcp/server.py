"""Async lazy-loaded MCP server exposing `diffguard_verify` (+ opt-in `diffguard_context`).

CRITICAL: Do NOT import `mcp` at module top level so CLI cold start stays fast.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
from pathlib import Path
from typing import Any

from diffguard import get_diffguard_version
from diffguard.daemon_pool import DaemonPool
from diffguard.diff_ast import analyze_repo_diff
from diffguard.slicer import build_micro_slice
from diffguard.utils import (
    detect_repo_src_dir,
    resolve_target_python,
    resolve_target_test_path,
)
from diffguard.verify_dsl import V3_CONTEXT_TOOL, V3_VERIFY_TOOL, format_delta_dsl


class DiffGuardMCPServer:
    """Thin v3.0 MCP dispatcher: 1 tool by default, 2 with `with_context=True`."""

    def __init__(
        self,
        default_repo_path: Path | None = None,
        *,
        with_context: bool = False,
        target_python: str = "",
        max_mutants: int = 3,
        timeout_sec: float = 15.0,
        idle_timeout_sec: float | None = 600.0,
    ) -> None:
        self.default_repo_path = (default_repo_path or Path.cwd()).resolve()
        self.with_context = with_context
        self.target_python = target_python
        self.max_mutants = max_mutants
        self.timeout_sec = timeout_sec
        self.idle_timeout_sec = idle_timeout_sec
        self._lock = threading.Lock()
        self._pools: dict[str, DaemonPool] = {}

    def list_tool_definitions(self) -> list[dict[str, Any]]:
        tools = [V3_VERIFY_TOOL]
        if self.with_context:
            tools.append(V3_CONTEXT_TOOL)
        return tools

    def _resolve_repo(self, args: dict[str, Any]) -> Path:
        raw = str(args.get("repo_path") or "").strip()
        return Path(raw).resolve() if raw else self.default_repo_path

    def _get_pool(self, repo: Path) -> DaemonPool:
        py_exe = resolve_target_python(repo, self.target_python)
        with self._lock:
            pool = self._pools.get(py_exe)
            if pool is None:
                pool = DaemonPool(py_exe, idle_timeout_sec=self.idle_timeout_sec)
                self._pools[py_exe] = pool
            return pool

    def call_tool_text(self, name: str, arguments: dict[str, Any] | None = None) -> str:
        args = arguments or {}
        if name == "diffguard_verify":
            repo = self._resolve_repo(args)
            base_ref = str(args.get("base_ref") or "HEAD")
            staged = bool(args.get("staged", False))
            refactor = bool(args.get("refactor", False))
            analysis = analyze_repo_diff(repo, base_ref=base_ref, staged=staged)
            res = self._get_pool(repo).verify(
                analysis,
                max_mutants=self.max_mutants,
                timeout_sec=self.timeout_sec,
                refactor=refactor,
            )
            return format_delta_dsl(res)

        if name == "diffguard_context" and self.with_context:
            repo = self._resolve_repo(args)
            base_ref = str(args.get("base_ref") or "HEAD")
            analysis = analyze_repo_diff(repo, base_ref=base_ref)
            raw_src = args.get("src_files")
            src_files = (
                [str(s) for s in raw_src]
                if isinstance(raw_src, list)
                else analysis.changed_src_files
            )
            target_tf = str(
                args.get("target_test_file")
                or (analysis.changed_test_files[0] if analysis.changed_test_files else "")
                or (
                    resolve_target_test_path(repo, src_files[0], src_dir=detect_repo_src_dir(repo))
                    if src_files
                    else ""
                )
            )
            py_exe = resolve_target_python(repo, self.target_python)
            sliced = build_micro_slice(
                repo,
                src_files,
                target_tf,
                base_ref=base_ref,
                target_python=py_exe,
            )
            return str(sliced["text"])

        raise ValueError(f"Unknown tool: {name}")

    async def call_tool_async(self, name: str, arguments: dict[str, Any] | None = None) -> str:
        return await asyncio.to_thread(self.call_tool_text, name, arguments)

    def close(self) -> None:
        with self._lock:
            pools = list(self._pools.values())
            self._pools.clear()
        for pool in pools:
            pool.close()


def build_official_mcp_server(
    repo_path: Path | None = None,
    *,
    with_context: bool = False,
    target_python: str = "",
) -> tuple[Any, DiffGuardMCPServer]:
    """Create the official `mcp.server.lowlevel.Server` (lazy-imports `mcp` SDK)."""
    import mcp.types as types
    from mcp.server.lowlevel import Server

    dispatcher = DiffGuardMCPServer(
        default_repo_path=repo_path,
        with_context=with_context,
        target_python=target_python,
    )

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
            for defn in dispatcher.list_tool_definitions()
        ]
        return types.ListToolsResult(tools=tools)

    async def _on_call_tool(
        ctx: Any,
        params: types.CallToolRequestParams,
    ) -> types.CallToolResult:
        try:
            text = await dispatcher.call_tool_async(params.name, params.arguments or {})
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=text)],
                is_error=False,
            )
        except Exception as exc:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"DiffGuard tool error: {exc}")],
                is_error=True,
            )

    server = Server(
        name="diffguard",
        version=get_diffguard_version(),
        on_list_tools=_on_list_tools,
        on_call_tool=_on_call_tool,
    )
    return server, dispatcher


async def _serve_stdio_async(
    repo_path: Path | None = None,
    *,
    with_context: bool = False,
    target_python: str = "",
) -> None:
    from mcp.server.stdio import stdio_server

    server, dispatcher = build_official_mcp_server(
        repo_path=repo_path,
        with_context=with_context,
        target_python=target_python,
    )
    try:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(
                read_stream,
                write_stream,
                server.create_initialization_options(),
            )
    finally:
        dispatcher.close()


def run_mcp_stdio_server(
    repo_path: Path | None = None,
    *,
    with_context: bool = False,
    target_python: str = "",
) -> None:
    """Run the official async MCP server over `stdin`/`stdout`."""
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, force=True)
    asyncio.run(
        _serve_stdio_async(
            repo_path=repo_path,
            with_context=with_context,
            target_python=target_python,
        )
    )
