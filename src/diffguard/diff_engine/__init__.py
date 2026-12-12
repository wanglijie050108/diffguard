"""Diff engine package: Git diff parsing and AST symbol mapping."""

from diffguard.diff_engine.git_parser import (
    is_critical_config_path,
    parse_diff_text,
    parse_repo_diff,
    run_git_diff,
)
from diffguard.diff_engine.symbol_locator import enrich_file_diffs, locate_symbols_in_source

__all__ = [
    "enrich_file_diffs",
    "is_critical_config_path",
    "locate_symbols_in_source",
    "parse_diff_text",
    "parse_repo_diff",
    "run_git_diff",
]
