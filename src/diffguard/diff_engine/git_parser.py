"""Git diff parsing via `unidiff` and line-number extraction."""

import subprocess
from pathlib import Path

from unidiff import PatchSet

from diffguard.models.diff import ChangeType, FileDiff
from diffguard.utils import is_test_file_path, normalize_repo_path

CRITICAL_CONFIG_FILENAMES = frozenset(
    {
        "conftest.py",
        "pyproject.toml",
        "setup.cfg",
        "setup.py",
        "settings.py",
        "pytest.ini",
        "tox.ini",
    }
)


def is_critical_config_path(file_path: str) -> bool:
    """Return True if the changed path affects global configuration or fixtures.

    Matches:
    - `conftest.py`, `pyproject.toml`, `setup.cfg`, `setup.py`, `settings.py`,
      `pytest.ini`, `tox.ini` anywhere in the repo.
    - Top-level package `__init__.py` (e.g. `__init__.py`, `pkg/__init__.py`,
      `src/pkg/__init__.py`).
    """
    posix = normalize_repo_path(file_path)
    parts = posix.split("/")
    filename = parts[-1]
    if filename in CRITICAL_CONFIG_FILENAMES:
        return True
    if filename == "__init__.py":
        # Top-level __init__.py or src/<pkg>/__init__.py or <pkg>/__init__.py
        if len(parts) <= 2 or (len(parts) == 3 and parts[0] == "src"):
            return True
    return False


def run_git_diff(repo_path: Path, base: str | None = "HEAD~1", head: str | None = "HEAD") -> str:
    """Execute `git diff --unified=0` on the target repository and return raw diff text."""
    cmd = ["git", "diff", "--unified=0", "--no-color"]
    if base and head:
        cmd.append(f"{base}..{head}")
    elif base:
        cmd.append(base)

    proc = subprocess.run(
        cmd,
        cwd=repo_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git diff failed (exit={proc.returncode}): {proc.stderr.strip()}")
    return proc.stdout


def parse_diff_text(diff_text: str) -> list[FileDiff]:
    """Parse Unified Diff text (`git diff --unified=0`) into `FileDiff` objects."""
    if not diff_text.strip():
        return []

    patch_set = PatchSet(diff_text)
    results: list[FileDiff] = []

    for patched_file in patch_set:
        raw_path = patched_file.path
        file_path = normalize_repo_path(raw_path)

        if patched_file.is_added_file:
            change_type = ChangeType.ADDED
        elif patched_file.is_removed_file:
            change_type = ChangeType.DELETED
        else:
            change_type = ChangeType.MODIFIED

        added_lines: list[int] = []
        deleted_lines: list[int] = []
        for hunk in patched_file:
            for line in hunk:
                if line.is_added and line.target_line_no is not None:
                    added_lines.append(line.target_line_no)
                elif line.is_removed and line.source_line_no is not None:
                    deleted_lines.append(line.source_line_no)

        results.append(
            FileDiff(
                file_path=file_path,
                change_type=change_type,
                added_lines=sorted(set(added_lines)),
                deleted_lines=sorted(set(deleted_lines)),
                is_test_file=is_test_file_path(file_path),
                is_critical_config=is_critical_config_path(file_path),
            )
        )

    return results


def parse_repo_diff(
    repo_path: Path,
    base: str | None = "HEAD~1",
    head: str | None = "HEAD",
) -> list[FileDiff]:
    """Run `git diff --unified=0` on `repo_path` and parse into `FileDiff` entries."""
    diff_text = run_git_diff(repo_path=repo_path, base=base, head=head)
    return parse_diff_text(diff_text)
