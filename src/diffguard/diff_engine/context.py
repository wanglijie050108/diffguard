"""Unified DiffContext shared across CLI, orchestrator, and MCP tools."""

from pathlib import Path

from pydantic import BaseModel, Field

from diffguard.diff_engine.git_parser import (
    is_ignored_doc_path,
    parse_diff_text,
    run_git_diff,
)
from diffguard.diff_engine.symbol_locator import enrich_file_diffs
from diffguard.models.diff import ChangeType, FileDiff
from diffguard.utils import detect_repo_src_dir


class DiffContext(BaseModel):
    """Single source of truth for Git diff, rename detection (`-M`), and source layout."""

    repo_path: Path
    base_ref: str
    head_ref: str
    working_tree: bool
    staged: bool
    src_dir: str
    raw_diff: str
    file_diffs: list[FileDiff] = Field(default_factory=list)
    changed_source_files: list[str] = Field(default_factory=list)
    changed_test_files: list[str] = Field(default_factory=list)
    pure_deletion_files: list[FileDiff] = Field(default_factory=list)
    untracked_non_py_files: list[str] = Field(default_factory=list)

    @classmethod
    def build(
        cls,
        repo_path: Path,
        *,
        base_ref: str = "HEAD",
        head_ref: str = "HEAD",
        working_tree: bool = False,
        staged: bool = False,
        configured_src_dir: str = "src",
        critical_file_globs: list[str] | None = None,
    ) -> "DiffContext":
        """Build a normalized `DiffContext` once per CLI or MCP invocation."""
        resolved = repo_path.resolve()
        eff_working_tree = False if staged else working_tree
        if not eff_working_tree and not staged and base_ref == "HEAD" and head_ref == "HEAD":
            eff_base = "HEAD~1"
        elif (eff_working_tree or staged) and not base_ref:
            eff_base = "HEAD"
        else:
            eff_base = base_ref or "HEAD"
        eff_head = head_ref or "HEAD"
        eff_src_dir = detect_repo_src_dir(resolved, configured_src_dir)

        raw_diff = run_git_diff(
            resolved,
            base=eff_base,
            head=eff_head,
            working_tree=eff_working_tree,
            staged=staged,
        )
        file_diffs = enrich_file_diffs(
            resolved,
            parse_diff_text(raw_diff, critical_file_globs=critical_file_globs),
        )
        changed_source_files = [
            fd.file_path
            for fd in file_diffs
            if not fd.is_test_file and fd.change_type != ChangeType.DELETED
        ]
        changed_test_files = [
            fd.file_path
            for fd in file_diffs
            if fd.is_test_file and fd.change_type != ChangeType.DELETED
        ]
        pure_deletion_files = [
            fd
            for fd in file_diffs
            if not fd.is_test_file
            and fd.file_path.endswith(".py")
            and bool(fd.deleted_lines)
            and not fd.added_lines
        ]
        untracked_non_py_files = sorted(
            {
                fd.file_path
                for fd in file_diffs
                if not fd.file_path.endswith(".py")
                and not fd.is_critical_config
                and not is_ignored_doc_path(fd.file_path)
            }
        )

        return cls(
            repo_path=resolved,
            base_ref=eff_base,
            head_ref=eff_head,
            working_tree=eff_working_tree,
            staged=staged,
            src_dir=eff_src_dir,
            raw_diff=raw_diff,
            file_diffs=file_diffs,
            changed_source_files=changed_source_files,
            changed_test_files=changed_test_files,
            pure_deletion_files=pure_deletion_files,
            untracked_non_py_files=untracked_non_py_files,
        )
