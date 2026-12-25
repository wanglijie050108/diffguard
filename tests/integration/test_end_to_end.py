"""End-to-end integration tests for DiffGuard v3.0 MCP tool surface & CLI cold start."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from diffguard.mcp.server import DiffGuardMCPServer, build_official_mcp_server
from diffguard.verify_dsl import V3_VERIFY_TOOL, compact_schema_json


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _create_sample_repo(tmp_path: Path) -> Path:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pkg" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_calc.py").write_text(
        "from pkg.calc import add\n\ndef test_base() -> None:\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@dg.local")
    _git(tmp_path, "config", "user.name", "DG")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "base")

    (tmp_path / "pkg" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b + 1\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_calc.py").write_text(
        "from pkg.calc import add\n\n"
        "def test_base() -> None:\n    assert add(1, 2) == 4\n\n"
        "def test_added() -> None:\n    assert add(5, 5) == 11\n",
        encoding="utf-8",
    )
    return tmp_path


def test_mcp_default_1_tool_vs_with_context_2_tools(tmp_path: Path) -> None:
    schema_raw = compact_schema_json(V3_VERIFY_TOOL)
    assert len(schema_raw) < 300
    assert "diffguard_verify" in schema_raw

    repo = _create_sample_repo(tmp_path)

    # Default MCP server exposes ONLY 1 tool: diffguard_verify
    default_srv = DiffGuardMCPServer(repo, with_context=False, target_python=sys.executable)
    try:
        names = [t["name"] for t in default_srv.list_tool_definitions()]
        assert names == ["diffguard_verify"]
        out = default_srv.call_tool_text("diffguard_verify", {"repo_path": str(repo)})
        assert "\n" not in out
        assert out.startswith("PASS | scope=FAST_ADDED_NODEIDS(2) |")
        with pytest.raises(ValueError, match="Unknown tool: diffguard_context"):
            default_srv.call_tool_text("diffguard_context", {"repo_path": str(repo)})
    finally:
        default_srv.close()

    # Opt-in --with-context exposes 2 tools: diffguard_verify + diffguard_context
    ctx_srv = DiffGuardMCPServer(repo, with_context=True, target_python=sys.executable)
    try:
        names = [t["name"] for t in ctx_srv.list_tool_definitions()]
        assert names == ["diffguard_verify", "diffguard_context"]
        slice_out = ctx_srv.call_tool_text("diffguard_context", {"repo_path": str(repo)})
        assert "pkg/calc.py::add" in slice_out
    finally:
        ctx_srv.close()

    # Official MCP SDK server builder registers exact tool counts
    async def _check_sdk() -> None:
        s1, d1 = build_official_mcp_server(repo, with_context=False, target_python=sys.executable)
        try:
            res1 = await s1._request_handlers["tools/list"].handler(None, None)
            assert [t.name for t in res1.tools] == ["diffguard_verify"]
        finally:
            d1.close()

        s2, d2 = build_official_mcp_server(repo, with_context=True, target_python=sys.executable)
        try:
            res2 = await s2._request_handlers["tools/list"].handler(None, None)
            assert [t.name for t in res2.tools] == ["diffguard_verify", "diffguard_context"]
        finally:
            d2.close()

    asyncio.run(_check_sdk())


def test_cli_help_cold_start_under_250ms_and_subcommands(tmp_path: Path) -> None:
    exe = Path(sys.executable).with_name(
        "diffguard.exe" if sys.platform == "win32" else "diffguard"
    )
    cmd = (
        [str(exe), "--help"]
        if exe.is_file()
        else [sys.executable, "-m", "diffguard.cli.main", "--help"]
    )
    # Warm OS filesystem cache once, then measure median of 5 cold-process invocations
    subprocess.run(cmd, check=True, capture_output=True)
    times_ms: list[float] = []
    for _ in range(5):
        t0 = time.perf_counter()
        proc = subprocess.run(cmd, check=True, capture_output=True, text=True, encoding="utf-8")
        times_ms.append((time.perf_counter() - t0) * 1000.0)
        assert "verify" in proc.stdout
        assert "slice" in proc.stdout
        assert "mcp" in proc.stdout
    median_ms = sorted(times_ms)[len(times_ms) // 2]
    assert median_ms < 250.0, f"diffguard --help median {median_ms:.1f}ms >= 250ms ({times_ms})"

    repo = _create_sample_repo(tmp_path)
    base_cmd = [str(exe)] if exe.is_file() else [sys.executable, "-m", "diffguard.cli.main"]

    v_proc = subprocess.run(
        [*base_cmd, "verify", "--repo", str(repo), "--target-python", sys.executable],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert v_proc.returncode == 0, v_proc.stderr
    assert v_proc.stdout.strip().startswith("PASS | scope=FAST_ADDED_NODEIDS(2) |")

    s_proc = subprocess.run(
        [*base_cmd, "slice", "--repo", str(repo), "--target-python", sys.executable, "--json"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert s_proc.returncode == 0, s_proc.stderr
    payload = json.loads(s_proc.stdout)
    assert "pkg/calc.py::add" in payload["text"]

    i_proc = subprocess.run(
        [*base_cmd, "init", "--repo", str(repo)],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert i_proc.returncode == 0, i_proc.stderr
    assert "diffguard_verify" in (repo / ".agents" / "rules" / "diffguard.md").read_text(
        encoding="utf-8"
    )
