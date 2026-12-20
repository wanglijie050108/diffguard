"""Git diff parsing via `unidiff` and line-number extraction."""

import fnmatch
import subprocess
from pathlib import Path, PurePosixPath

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


_IGNORED_DOC_FILENAMES = frozenset(
    {
        "license",
        "license.md",
        "license.txt",
        "copying",
        ".gitignore",
        ".gitattributes",
        ".editorconfig",
        ".mcp.json",
        "changelog",
        "changelog.md",
    }
)

_IGNORED_DOC_EXTENSIONS = frozenset(
    {".md", ".rst", ".txt", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico"}
)

_IGNORED_DOC_DIRS = frozenset({"docs", ".agents", ".cursor", ".vscode", ".diffguard"})


def is_ignored_doc_path(file_path: str) -> bool:
    """Return True for pure documentation, image, or editor/agent metadata paths."""
    posix = normalize_repo_path(file_path)
    parts = posix.split("/")
    filename = parts[-1].lower()
    if filename in _IGNORED_DOC_FILENAMES:
        return True
    if any(part.lower() in _IGNORED_DOC_DIRS for part in parts[:-1]):
        return True
    suffix = Path(filename).suffix.lower()
    return suffix in _IGNORED_DOC_EXTENSIONS


def is_critical_config_path(
    file_path: str,
    extra_globs: list[str] | None = None,
) -> bool:
    """Return True if the changed path affects global configuration, fixtures, or critical globs.

    Matches:
    - `conftest.py`, `pyproject.toml`, `setup.cfg`, `setup.py`, `settings.py`,
      `pytest.ini`, `tox.ini` anywhere in the repo.
    - Top-level package `__init__.py` (e.g. `__init__.py`, `pkg/__init__.py`,
      `src/pkg/__init__.py`).
    - Any user-configured glob in `extra_globs`.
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
    if extra_globs:
        pure = PurePosixPath(posix)
        for raw_pat in extra_globs:
            pat = raw_pat.replace("\\", "/").lstrip("./")
            if not pat:
                continue
            candidates = [pat]
            if pat.startswith("**/") and len(pat) > 3:
                candidates.append(pat[3:])
            if any(fnmatch.fnmatch(posix, c) or pure.match(c) for c in candidates):
                return True
    return False


def _render_untracked_file_diff(repo_path: Path, rel_posix: str) -> str:
    """Synthesize a unified diff block for an untracked working-tree file."""
    abs_path = repo_path / rel_posix
    if not abs_path.is_file():
        return ""
    content = abs_path.read_text(encoding="utf-8", errors="replace")
    lines = content.splitlines()
    chunks = [
        f"diff --git a/{rel_posix} b/{rel_posix}",
        "new file mode 100644",
        "--- /dev/null",
        f"+++ b/{rel_posix}",
    ]
    if lines:
        chunks.append(f"@@ -0,0 +1,{len(lines)} @@")
        chunks.extend(f"+{ln}" for ln in lines)
    else:
        chunks.append("@@ -0,0 +0,0 @@")
    return "\n".join(chunks) + "\n"


def _render_untracked_non_py_header_diff(rel_posix: str) -> str:
    """Synthesize a minimal header-only diff entry for untracked non-Python files."""
    return (
        f"diff --git a/{rel_posix} b/{rel_posix}\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        f"+++ b/{rel_posix}\n"
    )


def _list_untracked_relevant_files(repo_path: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "ls-files", "-z", "--others", "--exclude-standard"],
        cwd=repo_path,
        capture_output=True,
    )
    if proc.returncode != 0 or not proc.stdout:
        return []
    raw_entries = proc.stdout.decode("utf-8", errors="replace").split("\x00")
    out: list[str] = []
    for entry in raw_entries:
        norm = normalize_repo_path(entry)
        if not norm:
            continue
        parts = norm.split("/")
        if any(p in {".diffguard", ".venv", "venv", "__pycache__"} for p in parts):
            continue
        if norm.endswith(".py") or not is_ignored_doc_path(norm):
            out.append(norm)
    return sorted(set(out))


def _ref_exists(repo_path: Path, ref: str) -> bool:
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        cwd=repo_path,
        capture_output=True,
    )
    return proc.returncode == 0


def run_git_diff(
    repo_path: Path,
    base: str | None = "HEAD~1",
    head: str | None = "HEAD",
    *,
    working_tree: bool = False,
    staged: bool = False,
) -> str:
    """Execute `git diff --unified=0` on the target repository and return raw diff text.

    Supports three modes:
    - Commit range (`working_tree=False, staged=False`): `git diff <base>..<head>`
    - Staged index (`staged=True`): `git diff --cached <base>`
    - Live working tree (`working_tree=True`): `git diff <base>` + untracked `.py` files
    """
    cmd = ["git", "diff", "-M", "--unified=0", "--no-color"]
    if working_tree or staged:
        eff_base = base or "HEAD"
        if (
            eff_base == "HEAD~1"
            and not _ref_exists(repo_path, "HEAD~1")
            and _ref_exists(repo_path, "HEAD")
        ):
            eff_base = "HEAD"
        if staged and not working_tree:
            cmd.append("--cached")
        if _ref_exists(repo_path, eff_base):
            cmd.append(eff_base)
    else:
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

    diff_out = proc.stdout
    if working_tree:
        extra_blocks = [
            (
                _render_untracked_file_diff(repo_path, rel)
                if rel.endswith(".py")
                else _render_untracked_non_py_header_diff(rel)
            )
            for rel in _list_untracked_relevant_files(repo_path)
        ]
        extra_text = "".join(b for b in extra_blocks if b)
        if extra_text:
            if diff_out and not diff_out.endswith("\n"):
                diff_out += "\n"
            diff_out += extra_text
    return diff_out


def parse_diff_text(
    diff_text: str,
    critical_file_globs: list[str] | None = None,
) -> list[FileDiff]:
    """Parse Unified Diff text (`git diff --unified=0`) into `FileDiff` objects.

    Computes `base_lookup_lines` from unified diff hunks so that line shifts caused by
    insertions/deletions earlier in a file never misalign pre-change (`base`) dynamic
    coverage lookups.
    """
    if not diff_text.strip():
        return []

    patch_set = PatchSet(diff_text)
    results: list[FileDiff] = []

    for patched_file in patch_set:
        raw_path = patched_file.path
        file_path = normalize_repo_path(raw_path)
        old_path: str | None = None

        if patched_file.is_added_file:
            change_type = ChangeType.ADDED
        elif patched_file.is_removed_file:
            change_type = ChangeType.DELETED
        else:
            change_type = ChangeType.MODIFIED
            src_raw = (patched_file.source_file or "").strip()
            tgt_raw = (patched_file.target_file or "").strip()
            if src_raw and tgt_raw and src_raw != "/dev/null" and tgt_raw != "/dev/null":
                norm_src = normalize_repo_path(src_raw)
                norm_tgt = normalize_repo_path(tgt_raw)
                if norm_src != norm_tgt:
                    old_path = norm_src

        added_lines: list[int] = []
        deleted_lines: list[int] = []
        base_lookup_lines: list[int] = []

        for hunk in patched_file:
            hunk_removed: list[int] = []
            for line in hunk:
                if line.is_added and line.target_line_no is not None:
                    added_lines.append(line.target_line_no)
                elif line.is_removed and line.source_line_no is not None:
                    deleted_lines.append(line.source_line_no)
                    hunk_removed.append(line.source_line_no)

            if change_type == ChangeType.MODIFIED:
                if hunk_removed:
                    base_lookup_lines.extend(hunk_removed)
                else:
                    # Pure insertion hunk (`@@ -src_start,0 +tgt_start,k @@`):
                    # map back to surrounding base anchor lines so pre-change coverage hits
                    # the enclosing function/block even when earlier lines shifted line numbers.
                    anchor = int(hunk.source_start or 0)
                    if anchor >= 1:
                        base_lookup_lines.append(anchor)
                    base_lookup_lines.append(max(1, anchor + 1))

        if change_type == ChangeType.DELETED:
            base_lookup_lines = list(deleted_lines)

        results.append(
            FileDiff(
                file_path=file_path,
                old_path=old_path,
                change_type=change_type,
                added_lines=sorted(set(added_lines)),
                deleted_lines=sorted(set(deleted_lines)),
                base_lookup_lines=sorted(set(base_lookup_lines)),
                is_test_file=is_test_file_path(file_path),
                is_critical_config=is_critical_config_path(
                    file_path, extra_globs=critical_file_globs
                ),
            )
        )

    return results


def parse_repo_diff(
    repo_path: Path,
    base: str | None = "HEAD~1",
    head: str | None = "HEAD",
    *,
    working_tree: bool = False,
    staged: bool = False,
    critical_file_globs: list[str] | None = None,
) -> list[FileDiff]:
    """Run `git diff --unified=0` on `repo_path` and parse into `FileDiff` entries."""
    diff_text = run_git_diff(
        repo_path=repo_path,
        base=base,
        head=head,
        working_tree=working_tree,
        staged=staged,
    )
    return parse_diff_text(diff_text, critical_file_globs=critical_file_globs)
