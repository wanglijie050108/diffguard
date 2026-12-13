"""Unified git patch exporter for accepted AI-generated test files."""

from pathlib import Path

from diffguard.utils import normalize_repo_path


def render_test_patch(accepted_files: dict[str, str]) -> str:
    """Render accepted new test files into a `git apply`-compatible unified diff string."""
    if not accepted_files:
        return ""

    patch_chunks: list[str] = []

    for raw_path, content in sorted(accepted_files.items()):
        rel_path = normalize_repo_path(raw_path)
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

    return "\n".join(patch_chunks) + "\n"


def export_test_patch(accepted_files: dict[str, str], output_path: Path) -> Path:
    """Serialize accepted new test files as a `git apply`-compatible unified diff patch."""
    patch_text = render_test_patch(accepted_files)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(patch_text, encoding="utf-8")
    return output_path
