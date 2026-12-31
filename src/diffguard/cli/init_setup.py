"""One-command setup for Claude Code, Cursor, Antigravity, and Git pre-push hooks."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

_CURSOR_RULE_CONTENT = """\
---
description: Verify Python changes with DiffGuard
globs: "**/*.py"
alwaysApply: false
---

# DiffGuard Verification Workflow

After modifying Python source and test files:
1. Call MCP tool `diffguard_verify` (returns a single-line Delta DSL verdict vs `HEAD`).
2. On `FAIL`, inspect the returned file/line, assertion summary, and `repair=` context.
3. On `WEAK_ORACLE`, strengthen behavioral assertions against the diff (never weaken assertions).
"""

_ANTIGRAVITY_RULE_CONTENT = """\
# DiffGuard Self-Review Workflow

After modifying Python source and test files in a Git repository with `pytest`:
1. Call MCP tool `diffguard_verify` to run the JiTTest `HEAD` counterfactual diff & boundary check.
2. On `FAIL`, fix the root cause using the reported file/line, exception, and `repair=` hint.
3. On `WEAK_ORACLE`, strengthen behavioral assertions inside the existing `tests/**/test_*.py` file.
"""

_PRE_PUSH_HOOK_MARKER = "# managed-by: diffguard-pre-push"


def _resolve_mcp_command_spec() -> tuple[str, list[str]]:
    if shutil.which("diffguard"):
        return "diffguard", ["mcp", "--repo", "."]
    return sys.executable, ["-m", "diffguard.cli.main", "mcp", "--repo", "."]


def _upsert_mcp_json(target_path: Path, command: str, args: list[str]) -> None:
    existing: dict[str, Any] = {}
    if target_path.is_file():
        try:
            loaded = json.loads(target_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"Refusing to overwrite malformed JSON in {target_path}: {exc}"
            ) from exc
        if not isinstance(loaded, dict):
            raise ValueError(f"Refusing to overwrite non-object JSON in {target_path}")
        existing = loaded

    servers = existing.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
        existing["mcpServers"] = servers

    servers["diffguard"] = {"command": command, "args": args}
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(
        json.dumps(existing, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _ensure_gitignore_entry(repo_root: Path) -> bool:
    gitignore = repo_root / ".gitignore"
    if gitignore.is_file():
        content = gitignore.read_text(encoding="utf-8", errors="replace")
        lines = {ln.strip().rstrip("/") for ln in content.splitlines()}
        if ".diffguard" in lines:
            return False
        sep = "" if (not content or content.endswith("\n")) else "\n"
        gitignore.write_text(
            f"{content}{sep}\n# DiffGuard local cache\n.diffguard/\n",
            encoding="utf-8",
        )
        return True
    gitignore.write_text("# DiffGuard local cache\n.diffguard/\n", encoding="utf-8")
    return True


def _install_pre_push_hook(repo_root: Path) -> Path | None:
    top_proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    if (
        top_proc.returncode != 0
        or not top_proc.stdout.strip()
        or Path(top_proc.stdout.strip()).resolve() != repo_root.resolve()
    ):
        return None
    proc = subprocess.run(
        ["git", "rev-parse", "--git-path", "hooks"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    raw_hooks = Path(proc.stdout.strip())
    hooks_dir = raw_hooks if raw_hooks.is_absolute() else (repo_root / raw_hooks)
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_path = hooks_dir / "pre-push"

    if hook_path.is_file():
        existing = hook_path.read_text(encoding="utf-8", errors="replace")
        if _PRE_PUSH_HOOK_MARKER not in existing:
            return None

    py_exe = Path(sys.executable).as_posix()
    script = (
        "#!/usr/bin/env sh\n"
        f"{_PRE_PUSH_HOOK_MARKER}\n"
        'if [ "${DIFFGUARD_SKIP:-0}" = "1" ]; then\n'
        "  exit 0\n"
        "fi\n"
        "BASE_REF=$(git rev-parse --abbrev-ref --symbolic-full-name @{u} 2>/dev/null "
        '|| echo "HEAD~1")\n'
        f'"{py_exe}" -m diffguard.cli.main verify --repo . --base "$BASE_REF"\n'
    )
    hook_path.write_text(script, encoding="utf-8", newline="\n")
    try:
        current_mode = os.stat(hook_path).st_mode
        os.chmod(hook_path, current_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass
    return hook_path


def initialize_repository(
    repo_root: Path,
    *,
    enable_claude_mcp: bool = True,
    enable_cursor: bool = True,
    enable_antigravity: bool = True,
    enable_pre_push: bool = False,
) -> list[str]:
    """Idempotently configure Coding-Agent MCP/rules, `.gitignore`, and optional hook."""
    resolved = repo_root.resolve()
    cmd, args = _resolve_mcp_command_spec()
    configured: list[str] = []

    if enable_claude_mcp:
        _upsert_mcp_json(resolved / ".mcp.json", cmd, args)
        configured.append(".mcp.json (Claude Code MCP)")

    if enable_cursor:
        _upsert_mcp_json(resolved / ".cursor" / "mcp.json", cmd, args)
        configured.append(".cursor/mcp.json (Cursor MCP)")

        cursor_rule = resolved / ".cursor" / "rules" / "diffguard.mdc"
        cursor_rule.parent.mkdir(parents=True, exist_ok=True)
        cursor_rule.write_text(_CURSOR_RULE_CONTENT, encoding="utf-8")
        configured.append(".cursor/rules/diffguard.mdc (Cursor Agent Rule)")

    if enable_antigravity:
        agy_rule = resolved / ".agents" / "rules" / "diffguard.md"
        agy_rule.parent.mkdir(parents=True, exist_ok=True)
        agy_rule.write_text(_ANTIGRAVITY_RULE_CONTENT, encoding="utf-8")
        configured.append(".agents/rules/diffguard.md (Antigravity Self-Review Rule)")

    if _ensure_gitignore_entry(resolved):
        configured.append(".gitignore (+ .diffguard/)")

    if enable_pre_push:
        hook = _install_pre_push_hook(resolved)
        if hook is not None:
            configured.append(".git/hooks/pre-push (skippable via DIFFGUARD_SKIP=1)")

    return configured
