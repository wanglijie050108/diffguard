"""Token-budgeted AST context slicer (P0 target + P1 callee signatures + P2 style)."""

import ast
import copy
from pathlib import Path

from pydantic import BaseModel, Field

from diffguard.context.style_miner import RepositoryStyle, StyleMiner
from diffguard.impact.call_graph import CallGraphEngine
from diffguard.models.diff import FileDiff


class ContextBundle(BaseModel):
    """分层裁剪后的 LLM 上下文包（严格受 Token 预算控制）。"""

    file_path: str
    p0_diff_and_targets: str
    p1_callee_signatures: str
    p2_style_examples: str
    estimated_tokens: int = 0
    prompt_text: str
    style: RepositoryStyle = Field(default_factory=RepositoryStyle)


def estimate_tokens(text: str) -> int:
    """Fast heuristic token estimator (~4 chars per token)."""
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def _truncate_to_tokens(text: str, token_budget: int) -> str:
    if token_budget <= 0 or not text:
        return ""
    max_chars = token_budget * 4
    if len(text) <= max_chars:
        return text
    return text[: max(0, max_chars - 24)].rstrip() + "\n# ... [truncated]"


def strip_function_body_to_signature(source: str, symbol_name: str) -> str | None:
    """Keep decorators, signature, type annotations, and docstring; replace body with `...`."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None

    parts = symbol_name.split(".")
    target_name = parts[-1]
    class_scope = parts[:-1]

    def _find_node(
        body: list[ast.stmt],
        remaining_classes: list[str],
    ) -> ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | None:
        if remaining_classes:
            cls_name = remaining_classes[0]
            for stmt in body:
                if isinstance(stmt, ast.ClassDef) and stmt.name == cls_name:
                    return _find_node(stmt.body, remaining_classes[1:])
            return None
        for stmt in body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if stmt.name == target_name:
                    return stmt
        return None

    node = _find_node(tree.body, class_scope)
    if node is None:
        return None

    cloned = copy.deepcopy(node)
    if isinstance(cloned, (ast.FunctionDef, ast.AsyncFunctionDef)):
        new_body: list[ast.stmt] = []
        if (
            cloned.body
            and isinstance(cloned.body[0], ast.Expr)
            and isinstance(cloned.body[0].value, ast.Constant)
            and isinstance(cloned.body[0].value.value, str)
        ):
            new_body.append(cloned.body[0])
        new_body.append(ast.Expr(value=ast.Constant(value=...)))
        cloned.body = new_body
    elif isinstance(cloned, ast.ClassDef):
        new_cls_body: list[ast.stmt] = []
        if (
            cloned.body
            and isinstance(cloned.body[0], ast.Expr)
            and isinstance(cloned.body[0].value, ast.Constant)
            and isinstance(cloned.body[0].value.value, str)
        ):
            new_cls_body.append(cloned.body[0])
        new_cls_body.append(ast.Expr(value=ast.Constant(value=...)))
        cloned.body = new_cls_body

    ast.fix_missing_locations(cloned)
    rendered = ast.unparse(cloned)
    if class_scope:
        return f"# In class {'.'.join(class_scope)}\n{rendered}"
    return rendered


def _extract_custom_exceptions(source: str) -> list[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    exceptions: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            base_names = [ast.unparse(b) for b in node.bases]
            if any("Error" in b or "Exception" in b for b in base_names):
                exceptions.append(ast.unparse(node))
    return exceptions


class ASTContextSlicer:
    """按 40% P0 / 35% P1 / 25% P2 预算分层裁剪 AST 上下文，消除大模型幻觉。"""

    def __init__(
        self,
        call_graph: CallGraphEngine | None = None,
        style_miner: StyleMiner | None = None,
    ) -> None:
        self.call_graph = call_graph
        self.style_miner = style_miner or StyleMiner()

    def build_context(
        self,
        repo_path: Path,
        file_diff: FileDiff,
        diff_text: str = "",
        token_budget: int = 6000,
        uncovered_lines: list[int] | None = None,
    ) -> ContextBundle:
        resolved_root = repo_path.resolve()
        target_path = resolved_root / file_diff.file_path
        source = (
            target_path.read_text(encoding="utf-8", errors="replace")
            if target_path.is_file()
            else ""
        )
        source_lines = source.splitlines()

        p0_budget = int(token_budget * 0.40)
        p1_budget = int(token_budget * 0.35)
        p2_budget = max(100, token_budget - p0_budget - p1_budget)

        # --- P0: PR Diff + Full target changed functions + uncovered line hints ---
        p0_sections: list[str] = [f"### Target Module: `{file_diff.file_path}`"]
        if uncovered_lines:
            p0_sections.append(f"Uncovered changed lines: {uncovered_lines}")
        if diff_text.strip():
            p0_sections.append("#### Git Diff\n```diff\n" + diff_text.strip() + "\n```")

        if file_diff.changed_symbols and source_lines:
            for sym in file_diff.changed_symbols:
                snippet = "\n".join(source_lines[max(0, sym.start_line - 1) : sym.end_line])
                p0_sections.append(
                    f"#### Changed Symbol `{sym.symbol_name}` "
                    f"(lines {sym.start_line}-{sym.end_line})\n```python\n{snippet}\n```"
                )
        elif source:
            p0_sections.append(f"#### Module Source\n```python\n{source}\n```")

        p0_text = _truncate_to_tokens("\n\n".join(p0_sections), p0_budget)

        # --- P1: Downstream callee signatures + custom exceptions (implementation stripped) ---
        p1_sections: list[str] = []
        if self.call_graph is not None and file_diff.changed_symbols:
            seen_callees: set[str] = set()
            for sym in file_diff.changed_symbols:
                node_id = f"{file_diff.file_path}::{sym.symbol_name}"
                for callee in self.call_graph.get_callees(node_id):
                    if callee.node_id in seen_callees:
                        continue
                    seen_callees.add(callee.node_id)
                    callee_path = resolved_root / callee.file_path
                    if not callee_path.is_file():
                        continue
                    callee_src = callee_path.read_text(encoding="utf-8", errors="replace")
                    sig = strip_function_body_to_signature(callee_src, callee.qualified_name)
                    if sig:
                        p1_sections.append(f"# From {callee.file_path}\n{sig}")

        custom_exceptions = _extract_custom_exceptions(source)
        if custom_exceptions:
            p1_sections.append("# Custom Exceptions\n" + "\n\n".join(custom_exceptions))

        p1_raw = (
            "### Downstream Signatures & Exceptions\n```python\n"
            + "\n\n".join(p1_sections)
            + "\n```"
            if p1_sections
            else "### Downstream Signatures & Exceptions\n(None)"
        )
        p1_text = _truncate_to_tokens(p1_raw, p1_budget)

        # --- P2: Repository fixtures, mock conventions & few-shot examples ---
        style = self.style_miner.mine(resolved_root, file_diff.file_path)
        p2_sections: list[str] = [
            "### Repository Test Conventions",
            f"- Preferred Mock Style: `{style.mock_style}`",
            f"- Available Fixtures: {', '.join(style.fixtures) if style.fixtures else '(none)'}",
        ]
        if style.reference_test_files:
            p2_sections.append(f"- Reference Test Files: {', '.join(style.reference_test_files)}")
        if style.few_shot_examples:
            p2_sections.append("#### Few-Shot Existing Test Examples")
            for ex in style.few_shot_examples:
                p2_sections.append(f"```python\n{ex}\n```")

        p2_text = _truncate_to_tokens("\n\n".join(p2_sections), p2_budget)

        prompt_text = "\n\n".join([p0_text, p1_text, p2_text])
        return ContextBundle(
            file_path=file_diff.file_path,
            p0_diff_and_targets=p0_text,
            p1_callee_signatures=p1_text,
            p2_style_examples=p2_text,
            estimated_tokens=estimate_tokens(prompt_text),
            prompt_text=prompt_text,
            style=style,
        )
