"""Unit tests for `diffguard.cli.init_setup`."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from diffguard.cli.init_setup import _PRE_PUSH_HOOK_MARKER, initialize_repository


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _init_git(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "t@dg.local")
    _git(path, "config", "user.name", "DG")
    (path / "README.md").write_text("hi\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-q", "-m", "init")
    return path


def test_fresh_setup_idempotency_and_gitignore_dedup(tmp_path: Path) -> None:
    repo = _init_git(tmp_path / "repo")
    first = initialize_repository(repo, enable_pre_push=True)
    assert any(".mcp.json" in item for item in first)
    assert any(".gitignore" in item for item in first)
    assert any("pre-push" in item for item in first)

    gi_once = (repo / ".gitignore").read_text(encoding="utf-8")
    assert gi_once.count(".diffguard/") == 1

    # Second run is idempotent: .gitignore not duplicated, pre-push overwritten cleanly
    second = initialize_repository(repo, enable_pre_push=True)
    assert not any(".gitignore" in item for item in second)
    assert (repo / ".gitignore").read_text(encoding="utf-8") == gi_once
    hook_text = (repo / ".git" / "hooks" / "pre-push").read_text(encoding="utf-8")
    assert _PRE_PUSH_HOOK_MARKER in hook_text


def test_mcp_json_merge_and_malformed_json_refusal(tmp_path: Path) -> None:
    repo = _init_git(tmp_path / "repo")
    mcp_path = repo / ".mcp.json"
    mcp_path.write_text(
        json.dumps({"mcpServers": {"other": {"command": "echo", "args": ["ok"]}}}),
        encoding="utf-8",
    )
    initialize_repository(repo, enable_cursor=False, enable_antigravity=False)
    merged = json.loads(mcp_path.read_text(encoding="utf-8"))
    assert "other" in merged["mcpServers"]
    assert "diffguard" in merged["mcpServers"]

    # Malformed JSON must raise ValueError and leave file untouched
    bad_raw = "{not valid json"
    mcp_path.write_text(bad_raw, encoding="utf-8")
    with pytest.raises(ValueError, match="malformed JSON"):
        initialize_repository(repo, enable_cursor=False, enable_antigravity=False)
    assert mcp_path.read_text(encoding="utf-8") == bad_raw


def test_user_owned_hook_preserved_and_worktree_git_file(tmp_path: Path) -> None:
    repo = _init_git(tmp_path / "main")
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    hook = hooks / "pre-push"
    custom = "#!/usr/bin/env sh\necho custom\n"
    hook.write_text(custom, encoding="utf-8")

    items = initialize_repository(
        repo,
        enable_claude_mcp=False,
        enable_cursor=False,
        enable_antigravity=False,
        enable_pre_push=True,
    )
    assert not any("pre-push" in i for i in items)
    assert hook.read_text(encoding="utf-8") == custom

    # Worktree where .git is a file still installs hook cleanly via `git rev-parse --git-path hooks`
    hook.unlink()
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-d", str(wt), "HEAD")
    try:
        assert (wt / ".git").is_file()
        wt_items = initialize_repository(
            wt,
            enable_claude_mcp=False,
            enable_cursor=False,
            enable_antigravity=False,
            enable_pre_push=True,
        )
        assert any("pre-push" in i for i in wt_items)
        assert hook.is_file()
        assert _PRE_PUSH_HOOK_MARKER in hook.read_text(encoding="utf-8")
    finally:
        _git(repo, "worktree", "remove", "--force", str(wt))


def test_non_git_dir_skips_hook(tmp_path: Path) -> None:
    plain = tmp_path / "not_git"
    plain.mkdir()
    items = initialize_repository(plain, enable_pre_push=True)
    assert not any("pre-push" in i for i in items)


def test_nested_subdir_and_child_repo_hook_isolation(tmp_path: Path) -> None:
    parent = _init_git(tmp_path / "parent")
    parent_hook = parent / ".git" / "hooks" / "pre-push"
    assert not parent_hook.exists()

    # Non-git subdir inside a parent git repo must NOT install hook into parent .git/hooks
    nested_plain = parent / "subdir_not_git"
    nested_plain.mkdir()
    items_plain = initialize_repository(
        nested_plain,
        enable_claude_mcp=False,
        enable_cursor=False,
        enable_antigravity=False,
        enable_pre_push=True,
    )
    assert not any("pre-push" in i for i in items_plain)
    assert not parent_hook.exists()

    # Independent child git repo installs hook ONLY in child .git/hooks
    child_repo = _init_git(parent / "child_repo")
    child_hook = child_repo / ".git" / "hooks" / "pre-push"
    items_child = initialize_repository(
        child_repo,
        enable_claude_mcp=False,
        enable_cursor=False,
        enable_antigravity=False,
        enable_pre_push=True,
    )
    assert any("pre-push" in i for i in items_child)
    assert child_hook.is_file()
    assert _PRE_PUSH_HOOK_MARKER in child_hook.read_text(encoding="utf-8")
    assert not parent_hook.exists()
