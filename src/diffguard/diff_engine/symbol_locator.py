"""AST-based mapping from changed line numbers to functions, methods, and classes."""

import ast
from pathlib import Path

from diffguard.models.diff import ChangedSymbol, ChangeType, FileDiff


class _SymbolIntervalCollector(ast.NodeVisitor):
    """Collect [start_line, end_line] intervals for functions, async functions, and classes."""

    def __init__(self) -> None:
        self.symbols: list[tuple[str, str, int, int]] = []
        self._scope_stack: list[str] = []

    @staticmethod
    def _effective_start_line(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> int:
        if node.decorator_list:
            return min(d.lineno for d in node.decorator_list)
        return node.lineno

    def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        qual_name = ".".join([*self._scope_stack, node.name])
        symbol_type = "method" if self._scope_stack else "function"
        start = self._effective_start_line(node)
        end = node.end_lineno or node.lineno
        self.symbols.append((qual_name, symbol_type, start, end))

        self._scope_stack.append(node.name)
        for child in node.body:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self.visit(child)
        self._scope_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_func(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        qual_name = ".".join([*self._scope_stack, node.name])
        start = self._effective_start_line(node)
        end = node.end_lineno or node.lineno
        self.symbols.append((qual_name, "class", start, end))

        self._scope_stack.append(node.name)
        for child in node.body:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self.visit(child)
        self._scope_stack.pop()


def locate_symbols_in_source(
    source: str,
    file_path: str,
    changed_lines: list[int],
    file_change_type: ChangeType = ChangeType.MODIFIED,
) -> tuple[list[ChangedSymbol], bool]:
    """Map changed line numbers in Python source to `ChangedSymbol` objects.

    Returns `(changed_symbols, has_module_level_changes)`.
    If a changed line falls outside all functions/methods/classes and is a non-empty,
    non-comment line, `has_module_level_changes` is marked True so RTS can conservatively
    fall back to a full run if needed.
    """
    if not changed_lines:
        return [], False

    try:
        tree = ast.parse(source)
    except SyntaxError:
        return [], True

    collector = _SymbolIntervalCollector()
    collector.visit(tree)

    line_set = set(changed_lines)
    lines_text = source.splitlines()

    matched_symbols: list[ChangedSymbol] = []
    covered_by_symbol: set[int] = set()

    # Check functions/methods first, then classes if header/body outside methods changed
    non_class_symbols = [s for s in collector.symbols if s[1] != "class"]
    class_symbols = [s for s in collector.symbols if s[1] == "class"]

    for qual_name, symbol_type, start, end in non_class_symbols:
        hits = sorted(ln for ln in line_set if start <= ln <= end)
        if hits:
            covered_by_symbol.update(hits)
            sym_change_type = (
                ChangeType.ADDED if file_change_type == ChangeType.ADDED else ChangeType.MODIFIED
            )
            matched_symbols.append(
                ChangedSymbol(
                    file_path=file_path,
                    symbol_name=qual_name,
                    symbol_type=symbol_type,
                    start_line=start,
                    end_line=end,
                    changed_lines=hits,
                    change_type=sym_change_type,
                )
            )

    for qual_name, symbol_type, start, end in class_symbols:
        # Include class if it has changes not already attributed solely to child methods
        # or if it's an empty/attribute-only class
        hits = sorted(ln for ln in line_set if start <= ln <= end)
        uncovered_in_class = [ln for ln in hits if ln not in covered_by_symbol]
        if uncovered_in_class:
            covered_by_symbol.update(uncovered_in_class)
            sym_change_type = (
                ChangeType.ADDED if file_change_type == ChangeType.ADDED else ChangeType.MODIFIED
            )
            matched_symbols.append(
                ChangedSymbol(
                    file_path=file_path,
                    symbol_name=qual_name,
                    symbol_type=symbol_type,
                    start_line=start,
                    end_line=end,
                    changed_lines=uncovered_in_class,
                    change_type=sym_change_type,
                )
            )

    # Check if any changed line is outside all functions/classes (module-level globals/statements)
    outside_lines = sorted(line_set - covered_by_symbol)
    has_module_level_changes = False
    for ln in outside_lines:
        if 1 <= ln <= len(lines_text):
            stripped = lines_text[ln - 1].strip()
            if stripped and not stripped.startswith("#"):
                # Pure imports are common when adding helper imports; only flag non-import top-level
                # statements/constants as module-level changes if they aren't simple import lines.
                if not (stripped.startswith("import ") or stripped.startswith("from ")):
                    has_module_level_changes = True
                    break

    return matched_symbols, has_module_level_changes


def enrich_file_diffs(repo_path: Path, file_diffs: list[FileDiff]) -> list[FileDiff]:
    """Populate `changed_symbols` and `has_module_level_changes` for Python FileDiffs."""
    enriched: list[FileDiff] = []
    for fd in file_diffs:
        if fd.change_type == ChangeType.DELETED or not fd.file_path.endswith(".py"):
            enriched.append(fd)
            continue

        abs_path = repo_path / fd.file_path
        if not abs_path.is_file():
            enriched.append(fd)
            continue

        source = abs_path.read_text(encoding="utf-8", errors="replace")
        symbols, has_mod_changes = locate_symbols_in_source(
            source=source,
            file_path=fd.file_path,
            changed_lines=fd.added_lines,
            file_change_type=fd.change_type,
        )
        enriched.append(
            fd.model_copy(
                update={
                    "changed_symbols": symbols,
                    "has_module_level_changes": has_mod_changes,
                }
            )
        )
    return enriched
