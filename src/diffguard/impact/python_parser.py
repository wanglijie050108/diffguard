"""Tree-sitter based Python static symbol, import, and call-edge extractor."""

import ast

import tree_sitter_python
from tree_sitter import Language, Node, Parser

from diffguard.impact.parser_base import AbstractCodeParser
from diffguard.models.graph import CallEdge, SymbolDef
from diffguard.utils import is_test_file_path, normalize_repo_path

_PY_LANGUAGE = Language(tree_sitter_python.language())


def _node_text(node: Node, source_bytes: bytes) -> str:
    return source_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _make_node_id(file_path: str, qualified_name: str, is_test: bool) -> str:
    if is_test and "." in qualified_name:
        return f"{file_path}::{qualified_name.replace('.', '::')}"
    return f"{file_path}::{qualified_name}"


class PythonTreeSitterParser(AbstractCodeParser):
    """基于 `tree-sitter-python` 的容错 Python 符号、导入表与调用边提取器。"""

    language_name = "python"

    def __init__(self) -> None:
        self._parser = Parser(_PY_LANGUAGE)

    def extract_imports(self, source: str, file_path: str) -> dict[str, str]:
        """Extract `{local_alias: dotted_target}` bindings, resolving relative imports."""
        norm_path = normalize_repo_path(file_path)
        pkg_parts = norm_path.split("/")[:-1]
        bindings: dict[str, str] = {}

        try:
            tree = ast.parse(source)
        except SyntaxError:
            return bindings

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        bindings[alias.asname] = alias.name
                    else:
                        top = alias.name.split(".", 1)[0]
                        bindings[top] = top
                        bindings[alias.name] = alias.name
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    trim = node.level - 1
                    base = pkg_parts[: len(pkg_parts) - trim] if trim <= len(pkg_parts) else []
                    module_name = ".".join([*base, node.module] if node.module else base)
                else:
                    module_name = node.module or ""

                for alias in node.names:
                    if alias.name == "*":
                        if module_name:
                            bindings[f"*:{module_name}"] = f"{module_name}.*"
                        continue
                    local_name = alias.asname or alias.name
                    target = f"{module_name}.{alias.name}" if module_name else alias.name
                    bindings[local_name] = target

        return bindings

    def extract_symbols(self, source: str, file_path: str) -> list[SymbolDef]:
        norm_path = normalize_repo_path(file_path)
        source_bytes = source.encode("utf-8", errors="replace")
        tree = self._parser.parse(source_bytes)
        is_test_file = is_test_file_path(norm_path)
        symbols: list[SymbolDef] = []

        def walk(node: Node, scope: list[str], decorator_start: int | None = None) -> None:
            if node.type == "decorated_definition":
                dec_start = node.start_point.row + 1
                for child in node.children:
                    if child.type in ("function_definition", "class_definition"):
                        walk(child, scope, decorator_start=dec_start)
                return

            if node.type == "class_definition":
                name_node = node.child_by_field_name("name")
                if name_node is None:
                    return
                name = _node_text(name_node, source_bytes)
                qual = ".".join([*scope, name])
                start_line = decorator_start or (node.start_point.row + 1)
                end_line = node.end_point.row + 1
                symbols.append(
                    SymbolDef(
                        node_id=f"{norm_path}::{qual}",
                        file_path=norm_path,
                        symbol_name=name,
                        qualified_name=qual,
                        symbol_type="class",
                        start_line=start_line,
                        end_line=end_line,
                        is_test=False,
                    )
                )
                body = node.child_by_field_name("body")
                if body is not None:
                    for child in body.children:
                        walk(child, [*scope, name])
                return

            if node.type == "function_definition":
                name_node = node.child_by_field_name("name")
                if name_node is None:
                    return
                name = _node_text(name_node, source_bytes)
                qual = ".".join([*scope, name])
                sym_type = "method" if scope else "function"
                is_test = is_test_file and name.startswith("test_")
                start_line = decorator_start or (node.start_point.row + 1)
                end_line = node.end_point.row + 1
                symbols.append(
                    SymbolDef(
                        node_id=_make_node_id(norm_path, qual, is_test),
                        file_path=norm_path,
                        symbol_name=name,
                        qualified_name=qual,
                        symbol_type=sym_type,
                        start_line=start_line,
                        end_line=end_line,
                        is_test=is_test,
                    )
                )
                body = node.child_by_field_name("body")
                if body is not None:
                    for child in body.children:
                        walk(child, [*scope, name])
                return

            for child in node.children:
                walk(child, scope)

        walk(tree.root_node, [])
        return symbols

    def extract_calls(self, source: str, file_path: str) -> list[CallEdge]:
        norm_path = normalize_repo_path(file_path)
        source_bytes = source.encode("utf-8", errors="replace")
        tree = self._parser.parse(source_bytes)
        is_test_file = is_test_file_path(norm_path)
        edges: list[CallEdge] = []

        def collect_calls_in_node(node: Node, caller_id: str, class_scope: list[str]) -> None:
            if node.type in ("function_definition", "class_definition"):
                # Nested definitions track their own caller scope
                return

            if node.type == "call":
                func_node = node.child_by_field_name("function")
                if func_node is not None:
                    callee_name = _extract_callee_name(func_node, source_bytes, class_scope)
                    if callee_name:
                        edges.append(
                            CallEdge(
                                caller_id=caller_id,
                                callee_name=callee_name,
                                file_path=norm_path,
                                line_no=node.start_point.row + 1,
                            )
                        )

            for child in node.children:
                collect_calls_in_node(child, caller_id, class_scope)

        def walk(node: Node, scope: list[str], class_scope: list[str]) -> None:
            if node.type == "decorated_definition":
                for child in node.children:
                    if child.type in ("function_definition", "class_definition"):
                        walk(child, scope, class_scope)
                return

            if node.type == "class_definition":
                name_node = node.child_by_field_name("name")
                if name_node is None:
                    return
                name = _node_text(name_node, source_bytes)
                body = node.child_by_field_name("body")
                if body is not None:
                    new_class_scope = [*class_scope, name]
                    for child in body.children:
                        walk(child, [*scope, name], new_class_scope)
                return

            if node.type == "function_definition":
                name_node = node.child_by_field_name("name")
                if name_node is None:
                    return
                name = _node_text(name_node, source_bytes)
                qual = ".".join([*scope, name])
                is_test = is_test_file and name.startswith("test_")
                caller_id = _make_node_id(norm_path, qual, is_test)
                body = node.child_by_field_name("body")
                if body is not None:
                    for child in body.children:
                        collect_calls_in_node(child, caller_id, class_scope)
                    for child in body.children:
                        walk(child, [*scope, name], class_scope)
                return

            for child in node.children:
                walk(child, scope, class_scope)

        walk(tree.root_node, [], [])
        return edges


def _extract_callee_name(
    func_node: Node,
    source_bytes: bytes,
    class_scope: list[str] | None = None,
) -> str:
    """Extract normalized callee name from `identifier` or `attribute` call targets."""
    if func_node.type == "identifier":
        return _node_text(func_node, source_bytes)
    if func_node.type == "attribute":
        raw = _node_text(func_node, source_bytes)
        if raw.startswith("self.") or raw.startswith("cls."):
            method_part = raw.split(".", 1)[1]
            if class_scope:
                return f"{'.'.join(class_scope)}.{method_part}"
            return method_part
        return raw
    return ""
