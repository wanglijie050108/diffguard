"""In-process unit tests for `diffguard.cli.main`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from diffguard.cli import main as cli_main


def _run_app(argv: list[str]) -> int:
    with pytest.raises(SystemExit) as exc:
        cli_main.app(argv)
    return int(exc.value.code) if isinstance(exc.value.code, int) else 0


def test_version_and_no_args_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert _run_app(["--version"]) == 0
    assert "diffguard " in capsys.readouterr().out

    assert _run_app([]) == 0
    out = capsys.readouterr().out
    assert "verify" in out and "slice" in out and "mcp" in out


@pytest.mark.parametrize(
    ("verdict", "expected_rc"),
    [("PASS", 0), ("FAIL", 1), ("TIMEOUT", 1), ("WEAK_ORACLE", 2)],
)
def test_verify_exit_codes_and_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    verdict: str,
    expected_rc: int,
) -> None:
    seen: dict[str, Any] = {}

    class _FakePool:
        def __init__(self, py_exe: str, idle_timeout_sec: float | None = 600.0) -> None:
            seen["idle_timeout_sec"] = idle_timeout_sec

        def verify(self, analysis: Any, **kw: Any) -> dict[str, Any]:
            seen.update(kw)
            return {
                "verdict": verdict,
                "scope": "FAST_ADDED_NODEIDS(1)",
                "reason": "test",
                "elapsed_ms": 12.0,
            }

        def close(self) -> None:
            seen["closed"] = True

    monkeypatch.setattr(
        "diffguard.diff_ast.analyze_repo_diff",
        lambda repo, base_ref="HEAD", staged=False: (
            seen.update({"base_ref": base_ref, "staged": staged}) or object()
        ),
    )
    monkeypatch.setattr("diffguard.daemon_pool.DaemonPool", _FakePool)
    monkeypatch.setattr("diffguard.utils.resolve_target_python", lambda repo, ov: "python")

    rc = _run_app(
        [
            "verify",
            "--repo",
            str(tmp_path),
            "--base",
            "HEAD~1",
            "--staged",
            "--refactor",
            "--max-mutants",
            "5",
            "--json",
        ]
    )
    assert rc == expected_rc
    assert seen["idle_timeout_sec"] is None
    assert seen["base_ref"] == "HEAD~1"
    assert seen["staged"] is True
    assert seen["refactor"] is True
    assert seen["max_mutants"] == 5
    assert seen["closed"] is True
    assert json.loads(capsys.readouterr().out)["verdict"] == verdict


def test_slice_init_and_mcp_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class _FakeAnalysis:
        changed_src_files = ["pkg/a.py"]
        changed_test_files = ["tests/test_a.py"]

    monkeypatch.setattr(
        "diffguard.diff_ast.analyze_repo_diff", lambda repo, base_ref="HEAD": _FakeAnalysis()
    )
    monkeypatch.setattr("diffguard.utils.resolve_target_python", lambda repo, ov: "python")
    monkeypatch.setattr(
        "diffguard.slicer.build_micro_slice",
        lambda *a, **kw: {"text": "SLICE_OK"},
    )
    assert _run_app(["slice", "--repo", str(tmp_path)]) == 0
    assert "SLICE_OK" in capsys.readouterr().out

    assert _run_app(["slice", "--repo", str(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["text"] == "SLICE_OK"

    mcp_called: dict[str, Any] = {}
    monkeypatch.setattr(
        "diffguard.mcp.server.run_mcp_stdio_server",
        lambda **kw: mcp_called.update(kw),
    )
    assert _run_app(["mcp", "--repo", str(tmp_path), "--with-context"]) == 0
    assert mcp_called["with_context"] is True

    monkeypatch.setattr(
        "diffguard.cli.init_setup.initialize_repository",
        lambda repo, **kw: [".mcp.json (Claude Code MCP)"],
    )
    assert _run_app(["init", "--repo", str(tmp_path)]) == 0
    assert ".mcp.json" in capsys.readouterr().out


def test_verify_invalid_base_ref_prints_error_and_exits_1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _boom(repo: Path, base_ref: str = "HEAD", staged: bool = False) -> Any:
        raise ValueError(f"Invalid base_ref: {base_ref!r}")

    monkeypatch.setattr("diffguard.diff_ast.analyze_repo_diff", _boom)
    assert _run_app(["verify", "--repo", str(tmp_path), "--base", "bad-ref"]) == 1
    captured = capsys.readouterr()
    assert "Invalid base_ref: 'bad-ref'" in captured.err
