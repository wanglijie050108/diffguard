"""Unified git patch exporter supporting both new and modified existing test files."""

import difflib
from pathlib import Path

from diffguard.utils import normalize_repo_path


def render_test_patch(
    accepted_files: dict[str, str],
    repo_root: Path | None = None,
) -> str:
    """Render accepted test files into a `git apply`-compatible unified diff string.

    When `repo_root` is supplied and a target test file already exists on disk, emits a
    standard modification unified diff (`--- a/...` / `+++ b/...`) instead of `new file mode`
    so iterative PRs and existing test suites apply cleanly without file-exists conflicts.
    """
    if not accepted_files:
        return ""

    resolved_root = repo_root.resolve() if repo_root is not None else None
    patch_chunks: list[str] = []

    for raw_path, content in sorted(accepted_files.items()):
        rel_path = normalize_repo_path(raw_path)
        existing_file = (resolved_root / rel_path) if resolved_root is not None else None

        if existing_file is not None and existing_file.is_file():
            old_text = existing_file.read_text(encoding="utf-8", errors="replace")
            old_lines = old_text.splitlines()
            new_lines = content.splitlines()
            if old_lines == new_lines:
                continue

            diff_lines = list(
                difflib.unified_diff(
                    old_lines,
                    new_lines,
                    fromfile=f"a/{rel_path}",
                    tofile=f"b/{rel_path}",
                    n=3,
                    lineterm="",
                )
            )
            if not diff_lines:
                continue
            patch_chunks.append(f"diff --git a/{rel_path} b/{rel_path}")
            patch_chunks.extend(diff_lines)
            continue

        lines = content.splitlines()
        line_count = len(lines)
        patch_chunks.append(f"diff --git a/{rel_path} b/{rel_path}")
        patch_chunks.append("new file mode 100644")
        patch_chunks.append("--- /dev/null")
        patch_chunks.append(f"+++ b/{rel_path}")
        if line_count > 0:
            patch_chunks.append(f"@@ -0,0 +1,{line_count} @@")
            for ln in lines:
                patch_chunks.append(f"+{ln}")
        else:
            patch_chunks.append("@@ -0,0 +0,0 @@")

    if not patch_chunks:
        return ""
    return "\n".join(patch_chunks) + "\n"


def export_test_patch(
    accepted_files: dict[str, str],
    output_path: Path,
    repo_root: Path | None = None,
) -> Path:
    """Serialize accepted new/modified test files as a `git apply`-compatible unified diff patch."""
    patch_text = render_test_patch(accepted_files, repo_root=repo_root)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(patch_text, encoding="utf-8")
    return output_path
