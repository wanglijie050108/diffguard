"""Shared path normalization and repository utilities."""

import os
from pathlib import Path


def normalize_repo_path(path: str | Path, repo_root: Path | None = None) -> str:
    """Normalize a file path to a POSIX-style repository-relative path.

    Handles Windows backslashes and case-insensitive drive letters cleanly so that
    paths from `git diff`, `tree-sitter`, and `coverage.py` match reliably.
    """
    raw = str(path).strip()
    if raw.startswith("a/") or raw.startswith("b/"):
        # Handle unidiff prefixes if accidentally passed directly
        if len(raw) > 2 and raw[1] == "/":
            raw = raw[2:]

    if repo_root is not None:
        resolved_root = repo_root.resolve()
        candidate = Path(raw)
        if candidate.is_absolute():
            resolved_cand = candidate.resolve()
            root_norm = os.path.normcase(str(resolved_root))
            cand_norm = os.path.normcase(str(resolved_cand))
            if cand_norm.startswith(root_norm + os.sep) or cand_norm == root_norm:
                rel = os.path.relpath(str(resolved_cand), str(resolved_root))
                return Path(rel).as_posix()
        else:
            # Relative path: normalize dots and separators
            return Path(raw).as_posix().lstrip("./")

    return raw.replace("\\", "/").lstrip("./")


def is_test_file_path(file_path: str) -> bool:
    """Return True if the normalized path looks like a pytest test file."""
    posix = normalize_repo_path(file_path)
    parts = posix.split("/")
    filename = parts[-1]
    if not filename.endswith(".py"):
        return False
    return (
        filename.startswith("test_")
        or filename.endswith("_test.py")
        or filename == "conftest.py"
        or "tests" in parts[:-1]
    )
