"""Module 2: AST context slicing and repository test style alignment."""

from diffguard.context.slicer import (
    ASTContextSlicer,
    ContextBundle,
    estimate_tokens,
    extract_enclosing_class_skeleton,
    extract_file_diff_section,
    strip_function_body_to_signature,
)
from diffguard.context.style_miner import RepositoryStyle, StyleMiner

__all__ = [
    "ASTContextSlicer",
    "ContextBundle",
    "RepositoryStyle",
    "StyleMiner",
    "estimate_tokens",
    "extract_enclosing_class_skeleton",
    "extract_file_diff_section",
    "strip_function_body_to_signature",
]
