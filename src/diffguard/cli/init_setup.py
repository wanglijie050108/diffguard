"""One-command setup for Claude Code, Cursor, Antigravity, and Git pre-push hooks."""

import json
import os
import shutil
import stat
import sys
from pathlib import Path
from typing import Any

_CURSOR_RULE_CONTENT = """\
---
description: Verify Python changes with DiffGuard RTS and Diff-level AST mutation
globs: "**/*.py"
alwaysApply: false
---

# DiffGuard Verification Workflow

When creating or modifying Python source files:
1. Call MCP tool `diffguard_mutation_hints` (or `diffguard_select_tests`) to inspect affected
   tests and boundary mutation points.
2. Add or update unit tests inside the repository's **existing** `tests/**/test_*.py` module
   rather than creating throwaway test files.
3. Call `diffguard_check_diff` (with `working_tree: true`) to verify:
   - All impacted regression tests pass;
   - Changed lines and branches are covered;
   - Surviving Diff-level AST mutants are killed using their `kill_hint` guidance.
4. **Test Oracle Rule**: If an assertion fails, inspect whether the source code has a bug
   before changing any expectation. Never weaken assertions just to force green.
"""

_ANTIGRAVITY_RULE_CONTENT = """\
# DiffGuard Self-Review Workflow

When creating or modifying Python source files in a Git repository with `pytest`:
1. Call MCP tool `diffguard_mutation_hints` (`working_tree: true`) to inspect affected
   tests and boundary mutation points.
2. Add or strengthen unit tests inside the repository's **existing** `tests/**/test_*.py`
   module rather than creating throwaway test files.
3. Call `diffguard_check_diff` (`working_tree: true`, `static_only: true`) to verify:
   - All impacted regression tests pass;
   - Changed lines and branches are covered;
   - Surviving Diff-level AST mutants are killed using their `kill_hint` guidance.
4. **Test Oracle Rule**: Inspect whether source code has a bug before changing any test
   expectation. Never weaken assertions just to force green.
"""

_PRE_PUSH_HOOK_MARKER = "# managed-by: diffguard-pre-push"


def _resolve_mcp_command_spec() -> tuple[str, list[str]]:
    """Return a reliable `(command, args)` pair that works in global installs and local venvs."""
    which_dg = shutil.which("diffguard")
    if which_dg:
        return "diffguard", ["mcp", "--repo", "."]
    return sys.executable, ["-m", "diffguard.cli.main", "mcp", "--repo", "."]


def _upsert_mcp_json(target_path: Path, command: str, args: list[str]) -> None:
    existing: dict[str, Any] = {}
    if target_path.is_file():
        try:
            loaded = json.loads(target_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, json.JSONDecodeError):
            existing = {}

    servers = existing.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
        existing["mcpServers"] = servers

    servers["diffguard"] = {
        "command": command,
        "args": args,
    }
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
    git_dir = repo_root / ".git"
    if not git_dir.is_dir():
        return None
    hooks_dir = git_dir / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_path = hooks_dir / "pre-push"

    if hook_path.is_file():
        existing = hook_path.read_text(encoding="utf-8", errors="replace")
        if _PRE_PUSH_HOOK_MARKER not in existing:
            # Never overwrite a user's custom pre-push hook without our marker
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
        f'"{py_exe}" -m diffguard.cli.main check --committed --base "$BASE_REF" --static-only\n'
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
        claude_mcp = resolved / ".mcp.json"
        _upsert_mcp_json(claude_mcp, cmd, args)
        configured.append(".mcp.json (Claude Code MCP)")

    if enable_cursor:
        cursor_mcp = resolved / ".cursor" / "mcp.json"
        _upsert_mcp_json(cursor_mcp, cmd, args)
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
