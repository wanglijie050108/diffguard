"""Ultra-fast stdlib argparse CLI for DiffGuard (verify, slice, mcp, init)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="diffguard",
        description="DiffGuard: Ultra-fast deterministic diff-verification kernel (CLI + MCP)",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="store_true",
        help="Show DiffGuard version and exit.",
    )
    sub = parser.add_subparsers(dest="command")

    p_verify = sub.add_parser("verify", help="Verify diff tests against HEAD counterfactual.")
    p_verify.add_argument("--repo", default=".", help="Path to target Git repository.")
    p_verify.add_argument("--base", default="HEAD", help="Base git ref (default: HEAD).")
    p_verify.add_argument("--staged", action="store_true", help="Verify staged index changes.")
    p_verify.add_argument(
        "--refactor",
        action="store_true",
        help="Behavior-preserving refactor mode (expects NEW=PASS & OLD=PASS).",
    )
    p_verify.add_argument(
        "--max-mutants",
        type=int,
        default=3,
        help="Maximum Tier-1 boundary mutants (default: 3).",
    )
    p_verify.add_argument(
        "--timeout",
        type=float,
        default=15.0,
        help="Per-run watchdog timeout in seconds (default: 15.0).",
    )
    p_verify.add_argument(
        "--target-python",
        default="",
        help="Override target Python interpreter path.",
    )
    p_verify.add_argument("--json", action="store_true", help="Emit raw JSON result.")

    p_slice = sub.add_parser("slice", help="Extract compact static AST micro-slice for diff.")
    p_slice.add_argument("--repo", default=".", help="Path to target Git repository.")
    p_slice.add_argument("--base", default="HEAD", help="Base git ref (default: HEAD).")
    p_slice.add_argument("--target-ref", default=None, help="Optional target git ref.")
    p_slice.add_argument("--test-file", default="", help="Target test file path.")
    p_slice.add_argument(
        "--src-file",
        action="append",
        default=[],
        help="Explicit source file path (repeatable).",
    )
    p_slice.add_argument(
        "--target-python",
        default="",
        help="Override target Python interpreter for static site-packages lookup.",
    )
    p_slice.add_argument("--json", action="store_true", help="Emit JSON payload.")

    p_mcp = sub.add_parser("mcp", help="Run stdio MCP server (single tool by default).")
    p_mcp.add_argument("--repo", default=".", help="Default target Git repository.")
    p_mcp.add_argument(
        "--with-context",
        action="store_true",
        help="Mount opt-in `diffguard_context` AST micro-slicer tool.",
    )
    p_mcp.add_argument(
        "--target-python",
        default="",
        help="Override target Python interpreter path.",
    )

    p_init = sub.add_parser("init", help="Configure MCP & agent rules for a Git repository.")
    p_init.add_argument("--repo", default=".", help="Path to target Git repository.")
    p_init.add_argument("--no-claude", action="store_true", help="Skip `.mcp.json`.")
    p_init.add_argument("--no-cursor", action="store_true", help="Skip Cursor config/rules.")
    p_init.add_argument("--no-antigravity", action="store_true", help="Skip Antigravity rules.")
    p_init.add_argument("--pre-push", action="store_true", help="Install `.git/hooks/pre-push`.")
    return parser


def _cmd_verify(args: argparse.Namespace) -> int:
    from diffguard.daemon_pool import DaemonPool
    from diffguard.diff_ast import analyze_repo_diff
    from diffguard.utils import resolve_target_python
    from diffguard.verify_dsl import format_delta_dsl

    repo = Path(args.repo).resolve()
    try:
        analysis = analyze_repo_diff(repo, base_ref=str(args.base), staged=bool(args.staged))
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    py_exe = resolve_target_python(repo, str(args.target_python))
    pool = DaemonPool(py_exe, idle_timeout_sec=None)
    try:
        res = pool.verify(
            analysis,
            max_mutants=int(args.max_mutants),
            timeout_sec=float(args.timeout),
            refactor=bool(args.refactor),
        )
    finally:
        pool.close()

    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        print(format_delta_dsl(res))

    verdict = str(res.get("verdict") or "")
    if verdict in ("FAIL", "TIMEOUT"):
        return 1
    if verdict == "WEAK_ORACLE":
        return 2
    return 0


def _cmd_slice(args: argparse.Namespace) -> int:
    from diffguard.diff_ast import analyze_repo_diff
    from diffguard.slicer import build_micro_slice
    from diffguard.utils import (
        detect_repo_src_dir,
        resolve_target_python,
        resolve_target_test_path,
    )

    repo = Path(args.repo).resolve()
    src_files = list(args.src_file or [])
    target_tf = str(args.test_file or "")
    if not src_files or not target_tf:
        analysis = analyze_repo_diff(repo, base_ref=str(args.base))
        if not src_files:
            src_files = analysis.changed_src_files
        if not target_tf and analysis.changed_test_files:
            target_tf = analysis.changed_test_files[0]
        elif not target_tf and src_files:
            target_tf = resolve_target_test_path(
                repo, src_files[0], src_dir=detect_repo_src_dir(repo)
            )

    py_exe = resolve_target_python(repo, str(args.target_python))
    res = build_micro_slice(
        repo,
        src_files,
        target_tf,
        base_ref=str(args.base),
        target_ref=args.target_ref,
        target_python=py_exe,
    )
    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        print(str(res["text"]))
    return 0


def _cmd_mcp(args: argparse.Namespace) -> int:
    from diffguard.mcp.server import run_mcp_stdio_server

    run_mcp_stdio_server(
        repo_path=Path(args.repo).resolve(),
        with_context=bool(args.with_context),
        target_python=str(args.target_python),
    )
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    from diffguard.cli.init_setup import initialize_repository

    resolved = Path(args.repo).resolve()
    items = initialize_repository(
        resolved,
        enable_claude_mcp=not bool(args.no_claude),
        enable_cursor=not bool(args.no_cursor),
        enable_antigravity=not bool(args.no_antigravity),
        enable_pre_push=bool(args.pre_push),
    )
    from diffguard import get_diffguard_version

    print(f"DiffGuard v{get_diffguard_version()} initialized in: {resolved}")
    for item in items:
        print(f"  - {item}")
    return 0


def app(argv: list[str] | None = None) -> None:
    """Console-script entrypoint (`diffguard`)."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.version:
        from diffguard import get_diffguard_version

        print(f"diffguard {get_diffguard_version()}")
        raise SystemExit(0)
    if args.command is None:
        parser.print_help()
        raise SystemExit(0)

    if args.command == "verify":
        code = _cmd_verify(args)
    elif args.command == "slice":
        code = _cmd_slice(args)
    elif args.command == "mcp":
        code = _cmd_mcp(args)
    elif args.command == "init":
        code = _cmd_init(args)
    else:
        parser.print_help(sys.stderr)
        code = 2
    raise SystemExit(code)


main = app
