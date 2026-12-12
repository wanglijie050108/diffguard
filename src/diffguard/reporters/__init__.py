"""Output reporters: PR Markdown summary and git .patch exporter."""

from diffguard.reporters.markdown import render_markdown_report
from diffguard.reporters.patch_exporter import export_test_patch

__all__ = ["export_test_patch", "render_markdown_report"]
