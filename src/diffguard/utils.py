"""Shared path normalization and repository utilities."""

import os
import re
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


def build_generated_test_path(file_path: str, src_dir: str = "src") -> str:
    """Build a collision-free generated pytest module path from a source file path.

    Examples:
    - `src/pricing.py` -> `tests/test_diffguard_pricing.py`
    - `src/auth/utils.py` -> `tests/test_diffguard_auth_utils.py`
    - `src/pay/utils.py` -> `tests/test_diffguard_pay_utils.py`
    """
    norm = normalize_repo_path(file_path)
    stem_path = norm[:-3] if norm.endswith(".py") else norm
    norm_src = normalize_repo_path(src_dir).strip("/")

    rel = stem_path
    if norm_src and norm_src != "." and stem_path.startswith(f"{norm_src}/"):
        rel = stem_path[len(norm_src) + 1 :]
    elif norm_src != "src" and stem_path.startswith("src/"):
        rel = stem_path[4:]

    slug = re.sub(r"[^0-9a-zA-Z_]+", "_", rel).strip("_") or "module"
    return f"tests/test_diffguard_{slug}.py"


def format_duration_ms(duration_ms: int) -> str:
    """Format a millisecond duration into a compact human-readable label."""
    if duration_ms < 0:
        raise ValueError("duration_ms must be non-negative")
    if duration_ms < 1000:
        return f"{duration_ms}ms"
    seconds = duration_ms / 1000.0
    if seconds < 60.0:
        return f"{seconds:.2f}s"
    minutes = int(seconds // 60)
    rem_seconds = seconds - minutes * 60
    return f"{minutes}m {rem_seconds:.1f}s"
