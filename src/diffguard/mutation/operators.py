"""Diff-level Python mutation operators using `tree-sitter` byte-offset patching.

Guarantees two strict invariants for every emitted mutant:
1. Zero line-number drift: `mutated_bytes.count(b"\\n") == source_bytes.count(b"\\n")`.
2. Syntax preflight: `compile(mutated_bytes, filename, "exec")` succeeds (else skipped).
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass

import tree_sitter
import tree_sitter_python

_PY_LANGUAGE = tree_sitter.Language(tree_sitter_python.language())
_PY_PARSER = tree_sitter.Parser(_PY_LANGUAGE)

_TUNING_NAME_TOKENS: tuple[str, ...] = (
    "TIMEOUT",
    "RETRY",
    "RETRIES",
    "BUFFER",
    "CHUNK",
    "WORKERS",
    "SLEEP",
    "DELAY",
    "POLL",
    "BATCH",
    "CACHE",
    "TTL",
    "PORT",
    "INDENT",
    "LOG_LEVEL",
)

_UNREACHABLE_RAISE_NAMES = frozenset({"AssertionError", "NotImplementedError"})
_BOUNDARY_OP_BYTES: dict[bytes, tuple[bytes, str]] = {
    b">": (b">=", "GtToGtE"),
    b">=": (b">", "GtEToGt"),
    b"<": (b"<=", "LtToLtE"),
    b"<=": (b"<", "LtEToLt"),
}
_BOUNDARY_OPS = frozenset(_BOUNDARY_OP_BYTES.keys())
_EQUALITY_OP_BYTES: dict[bytes, tuple[bytes, str]] = {
    b"==": (b"!=", "EqToNotEq"),
    b"!=": (b"==", "NotEqToEq"),
}
_ARITH_OP_BYTES: dict[bytes, tuple[bytes, str]] = {
    b"+": (b"-", "AddToSub"),
    b"-": (b"+", "SubToAdd"),
    b"*": (b"/", "MultToDiv"),
    b"/": (b"*", "DivToMult"),
}
_NON_NUMERIC_MUL_TYPES = frozenset({"string", "concatenated_string", "list", "tuple"})


@dataclass(frozen=True)
class ASTMutationResult:
    """Single-point byte-offset mutation output (zero line-number drift)."""

    line_no: int
    operator_name: str
    original_code: str
    mutated_code: str
    mutated_source: str
    end_line: int = 0


def parse_python_cst(source_bytes: bytes) -> tree_sitter.Tree:
    """Parse UTF-8 Python source bytes into a `tree-sitter` CST."""
    return _PY_PARSER.parse(source_bytes)


def apply_byte_patch(
    source_bytes: bytes,
    start_byte: int,
    end_byte: int,
    replacement: bytes,
) -> bytes:
    """Splice `replacement` into `source_bytes` at exact byte offsets."""
    return source_bytes[:start_byte] + replacement + source_bytes[end_byte:]


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _node_line_range(node: tree_sitter.Node) -> tuple[int, int]:
    """Return 1-based inclusive `(start_line, end_line)` for a CST node."""
    start_line = node.start_point.row + 1
    end_line = node.end_point.row + 1
    if node.end_point.column == 0 and end_line > start_line:
        end_line -= 1
    return start_line, end_line


def _matches_target_lines(node: tree_sitter.Node, target_lines: set[int]) -> bool:
    start_line, end_line = _node_line_range(node)
    return any(ln in target_lines for ln in range(start_line, end_line + 1))


def _walk_cst(root: tree_sitter.Node) -> list[tree_sitter.Node]:
    """Iterative pre-order walk of a `tree-sitter` CST."""
    out: list[tree_sitter.Node] = []
    stack: list[tree_sitter.Node] = [root]
    while stack:
        node = stack.pop()
        out.append(node)
        children = node.children
        if children:
            stack.extend(reversed(children))
    return out


def _is_in_ignored_range(
    node: tree_sitter.Node,
    ignored_ranges: list[tuple[int, int]],
) -> bool:
    sb = node.start_byte
    eb = node.end_byte
    for ir_start, ir_end in ignored_ranges:
        if ir_start <= sb and eb <= ir_end:
            return True
    return False


def _format_expr_replacement(orig_slice: bytes, expr_bytes: bytes) -> bytes:
    """Replace an expression while keeping exact newline count via parenthesized padding."""
    orig_nl = orig_slice.count(b"\n")
    if orig_nl == 0:
        return expr_bytes
    pad_nl = max(0, orig_nl - expr_bytes.count(b"\n"))
    return b"(" + expr_bytes + (b"\n" * pad_nl) + b")"


def _build_validated_patch(
    source_bytes: bytes,
    start_byte: int,
    end_byte: int,
    replacement: bytes,
    filename: str = "<mutant>",
) -> tuple[bytes | None, bool]:
    """Apply byte patch and enforce zero line drift + `compile()` syntax preflight.

    Returns `(mutated_bytes, skipped_syntax)`.
    """
    mutated = apply_byte_patch(source_bytes, start_byte, end_byte, replacement)
    if mutated.count(b"\n") != source_bytes.count(b"\n"):
        return None, True
    try:
        compile(mutated, filename, "exec")
    except SyntaxError:
        return None, True
    return mutated, False


def _unwrap_parens(node: tree_sitter.Node | None) -> tree_sitter.Node | None:
    cur = node
    while cur is not None and cur.type == "parenthesized_expression":
        named = cur.named_children
        if len(named) == 1:
            cur = named[0]
        else:
            break
    return cur


def _is_numeric_node(node: tree_sitter.Node | None) -> bool:
    cur = _unwrap_parens(node)
    if cur is None:
        return False
    if cur.type in ("integer", "float"):
        return True
    if cur.type == "unary_operator":
        op = cur.child_by_field_name("operator")
        arg = cur.child_by_field_name("argument")
        if op is not None and op.type in ("+", "-") and _is_numeric_node(arg):
            return True
        return False
    if cur.type == "binary_operator":
        left = cur.child_by_field_name("left")
        right = cur.child_by_field_name("right")
        op = cur.child_by_field_name("operator")
        if op is not None and op.type in ("+", "-", "*", "/", "//", "%", "**"):
            return _is_numeric_node(left) or _is_numeric_node(right)
    return False


def _is_tuning_name(name: str) -> bool:
    upper = name.upper()
    return any(tok in upper for tok in _TUNING_NAME_TOKENS)


def _is_main_guard_node(node: tree_sitter.Node, source_bytes: bytes) -> bool:
    cond = _unwrap_parens(node.child_by_field_name("condition"))
    if cond is None or cond.type != "comparison_operator":
        return False
    non_comment = [c for c in cond.children if c.type != "comment"]
    if len(non_comment) != 3:
        return False
    left_txt = source_bytes[non_comment[0].start_byte : non_comment[0].end_byte].strip()
    right_txt = source_bytes[non_comment[2].start_byte : non_comment[2].end_byte].strip()
    return left_txt == b"__name__" and right_txt in (b'"__main__"', b"'__main__'")


def _is_type_checking_guard_node(node: tree_sitter.Node, source_bytes: bytes) -> bool:
    cond = _unwrap_parens(node.child_by_field_name("condition"))
    if cond is None:
        return False
    if cond.type == "identifier":
        return source_bytes[cond.start_byte : cond.end_byte] == b"TYPE_CHECKING"
    if cond.type == "attribute":
        attr = cond.child_by_field_name("attribute")
        return (
            attr is not None
            and source_bytes[attr.start_byte : attr.end_byte] == b"TYPE_CHECKING"
        )
    return False


def _is_unreachable_else_clause(else_node: tree_sitter.Node, source_bytes: bytes) -> bool:
    body = else_node.child_by_field_name("body")
    if body is None:
        return False
    stmts = [c for c in body.named_children if c.type != "comment"]
    if len(stmts) != 1:
        return False
    stmt = stmts[0]
    if stmt.type == "assert_statement":
        named = [c for c in stmt.named_children if c.type != "comment"]
        return len(named) >= 1 and named[0].type == "false"
    if stmt.type == "expression_statement" and stmt.named_children:
        expr = stmt.named_children[0]
        if expr.type == "call":
            fn = expr.child_by_field_name("function")
            if fn is not None:
                if fn.type == "identifier" and (
                    source_bytes[fn.start_byte : fn.end_byte] == b"assert_never"
                ):
                    return True
                if fn.type == "attribute":
                    attr = fn.child_by_field_name("attribute")
                    if attr is not None and (
                        source_bytes[attr.start_byte : attr.end_byte] == b"assert_never"
                    ):
                        return True
    if stmt.type == "raise_statement":
        named = [c for c in stmt.named_children if c.type != "comment"]
        if not named:
            return False
        exc = named[0]
        exc_name = ""
        if exc.type == "identifier":
            exc_name = _decode(source_bytes[exc.start_byte : exc.end_byte])
        elif exc.type == "call":
            fn = exc.child_by_field_name("function")
            if fn is not None:
                if fn.type == "identifier":
                    exc_name = _decode(source_bytes[fn.start_byte : fn.end_byte])
                elif fn.type == "attribute":
                    attr = fn.child_by_field_name("attribute")
                    if attr is not None:
                        exc_name = _decode(source_bytes[attr.start_byte : attr.end_byte])
        return exc_name in _UNREACHABLE_RAISE_NAMES
    return False


def _has_unreachable_else(if_stmt: tree_sitter.Node, source_bytes: bytes) -> bool:
    for child in if_stmt.children:
        if child.type == "else_clause" and _is_unreachable_else_clause(child, source_bytes):
            return True
    return False


def _comparison_operator_nodes(comp: tree_sitter.Node) -> list[tree_sitter.Node]:
    ops: list[tree_sitter.Node] = []
    for i in range(comp.child_count):
        if comp.field_name_for_child(i) == "operators":
            ops.append(comp.child(i))  # type: ignore[arg-type]
    return ops


class BaseMutationOperator(ABC):
    """增量 `tree-sitter` 字节偏移变异算子基类。"""

    name: str
    is_v1_core: bool = True

    def __init__(self) -> None:
        self.last_skipped_syntax: int = 0

    @abstractmethod
    def generate(
        self,
        source_bytes: bytes,
        tree: tree_sitter.Tree,
        target_lines: set[int],
        ignored_ranges: list[tuple[int, int]],
        filename: str = "<mutant>",
    ) -> list[ASTMutationResult]:
        """Return validated single-point byte-offset mutants intersecting `target_lines`."""


class BoundaryCompareSwap(BaseMutationOperator):
    """算子 1 (V1 核心): 边界比较翻转 (> <-> >=, < <-> <=)，专抓 Off-by-One 缺陷。"""

    name = "BoundaryCompareSwap"
    is_v1_core = True

    def generate(
        self,
        source_bytes: bytes,
        tree: tree_sitter.Tree,
        target_lines: set[int],
        ignored_ranges: list[tuple[int, int]],
        filename: str = "<mutant>",
    ) -> list[ASTMutationResult]:
        results: list[ASTMutationResult] = []
        self.last_skipped_syntax = 0
        for node in _walk_cst(tree.root_node):
            if node.type != "comparison_operator":
                continue
            if _is_in_ignored_range(node, ignored_ranges):
                continue
            if not _matches_target_lines(node, target_lines):
                continue
            start_ln, end_ln = _node_line_range(node)
            orig_bytes = source_bytes[node.start_byte : node.end_byte]
            for op_node in _comparison_operator_nodes(node):
                op_bytes = source_bytes[op_node.start_byte : op_node.end_byte]
                swap = _BOUNDARY_OP_BYTES.get(op_bytes)
                if swap is None:
                    continue
                new_op, suffix = swap
                mutated, skipped = _build_validated_patch(
                    source_bytes, op_node.start_byte, op_node.end_byte, new_op, filename
                )
                if skipped or mutated is None:
                    self.last_skipped_syntax += 1
                    continue
                rel_s = op_node.start_byte - node.start_byte
                rel_e = op_node.end_byte - node.start_byte
                mut_code = _decode(orig_bytes[:rel_s] + new_op + orig_bytes[rel_e:])
                results.append(
                    ASTMutationResult(
                        line_no=start_ln,
                        end_line=end_ln,
                        operator_name=f"{self.name}_{suffix}",
                        original_code=_decode(orig_bytes),
                        mutated_code=mut_code,
                        mutated_source=_decode(mutated),
                    )
                )
        return results


class EqualitySwap(BaseMutationOperator):
    """算子 2 (V1 核心): 等值判定反向 (== <-> !=)。"""

    name = "EqualitySwap"
    is_v1_core = True

    def generate(
        self,
        source_bytes: bytes,
        tree: tree_sitter.Tree,
        target_lines: set[int],
        ignored_ranges: list[tuple[int, int]],
        filename: str = "<mutant>",
    ) -> list[ASTMutationResult]:
        results: list[ASTMutationResult] = []
        self.last_skipped_syntax = 0
        for node in _walk_cst(tree.root_node):
            if node.type != "comparison_operator":
                continue
            if _is_in_ignored_range(node, ignored_ranges):
                continue
            if not _matches_target_lines(node, target_lines):
                continue
            start_ln, end_ln = _node_line_range(node)
            orig_bytes = source_bytes[node.start_byte : node.end_byte]
            for op_node in _comparison_operator_nodes(node):
                op_bytes = source_bytes[op_node.start_byte : op_node.end_byte]
                swap = _EQUALITY_OP_BYTES.get(op_bytes)
                if swap is None:
                    continue
                new_op, suffix = swap
                mutated, skipped = _build_validated_patch(
                    source_bytes, op_node.start_byte, op_node.end_byte, new_op, filename
                )
                if skipped or mutated is None:
                    self.last_skipped_syntax += 1
                    continue
                rel_s = op_node.start_byte - node.start_byte
                rel_e = op_node.end_byte - node.start_byte
                mut_code = _decode(orig_bytes[:rel_s] + new_op + orig_bytes[rel_e:])
                results.append(
                    ASTMutationResult(
                        line_no=start_ln,
                        end_line=end_ln,
                        operator_name=f"{self.name}_{suffix}",
                        original_code=_decode(orig_bytes),
                        mutated_code=mut_code,
                        mutated_source=_decode(mutated),
                    )
                )
        return results


class BoolOpInvert(BaseMutationOperator):
    """算子 3 (V1 核心): 布尔逻辑反转 (and <-> or)。"""

    name = "BoolOpInvert"
    is_v1_core = True

    def generate(
        self,
        source_bytes: bytes,
        tree: tree_sitter.Tree,
        target_lines: set[int],
        ignored_ranges: list[tuple[int, int]],
        filename: str = "<mutant>",
    ) -> list[ASTMutationResult]:
        results: list[ASTMutationResult] = []
        self.last_skipped_syntax = 0
        for node in _walk_cst(tree.root_node):
            if node.type != "boolean_operator":
                continue
            if _is_in_ignored_range(node, ignored_ranges):
                continue
            if not _matches_target_lines(node, target_lines):
                continue
            op_node = node.child_by_field_name("operator")
            if op_node is None:
                continue
            op_bytes = source_bytes[op_node.start_byte : op_node.end_byte]
            if op_bytes == b"and":
                new_op, suffix = b"or", "AndToOr"
            elif op_bytes == b"or":
                new_op, suffix = b"and", "OrToAnd"
            else:
                continue
            mutated, skipped = _build_validated_patch(
                source_bytes, op_node.start_byte, op_node.end_byte, new_op, filename
            )
            if skipped or mutated is None:
                self.last_skipped_syntax += 1
                continue
            start_ln, end_ln = _node_line_range(node)
            orig_bytes = source_bytes[node.start_byte : node.end_byte]
            rel_s = op_node.start_byte - node.start_byte
            rel_e = op_node.end_byte - node.start_byte
            mut_code = _decode(orig_bytes[:rel_s] + new_op + orig_bytes[rel_e:])
            results.append(
                ASTMutationResult(
                    line_no=start_ln,
                    end_line=end_ln,
                    operator_name=f"{self.name}_{suffix}",
                    original_code=_decode(orig_bytes),
                    mutated_code=mut_code,
                    mutated_source=_decode(mutated),
                )
            )
        return results


class UnaryNotDrop(BaseMutationOperator):
    """算子 4 (V1 核心): 去掉 `not` 一元取反 (not x -> x)。"""

    name = "UnaryNotDrop"
    is_v1_core = True

    def generate(
        self,
        source_bytes: bytes,
        tree: tree_sitter.Tree,
        target_lines: set[int],
        ignored_ranges: list[tuple[int, int]],
        filename: str = "<mutant>",
    ) -> list[ASTMutationResult]:
        results: list[ASTMutationResult] = []
        self.last_skipped_syntax = 0
        for node in _walk_cst(tree.root_node):
            if node.type != "not_operator":
                continue
            if _is_in_ignored_range(node, ignored_ranges):
                continue
            if not _matches_target_lines(node, target_lines):
                continue
            arg = node.child_by_field_name("argument")
            if arg is None:
                continue
            orig_bytes = source_bytes[node.start_byte : node.end_byte]
            arg_bytes = source_bytes[arg.start_byte : arg.end_byte]
            repl = _format_expr_replacement(orig_bytes, arg_bytes)
            mutated, skipped = _build_validated_patch(
                source_bytes, node.start_byte, node.end_byte, repl, filename
            )
            if skipped or mutated is None:
                self.last_skipped_syntax += 1
                continue
            start_ln, end_ln = _node_line_range(node)
            results.append(
                ASTMutationResult(
                    line_no=start_ln,
                    end_line=end_ln,
                    operator_name=self.name,
                    original_code=_decode(orig_bytes),
                    mutated_code=_decode(arg_bytes),
                    mutated_source=_decode(mutated),
                )
            )
        return results


class ArithmeticSwap(BaseMutationOperator):
    """算子 5 (V1 核心): 算术运算符替换 (+ <-> -, * <-> /)，严格数值上下文守卫。"""

    name = "ArithmeticSwap"
    is_v1_core = True

    def generate(
        self,
        source_bytes: bytes,
        tree: tree_sitter.Tree,
        target_lines: set[int],
        ignored_ranges: list[tuple[int, int]],
        filename: str = "<mutant>",
    ) -> list[ASTMutationResult]:
        results: list[ASTMutationResult] = []
        self.last_skipped_syntax = 0
        for node in _walk_cst(tree.root_node):
            if node.type != "binary_operator":
                continue
            if _is_in_ignored_range(node, ignored_ranges):
                continue
            if not _matches_target_lines(node, target_lines):
                continue
            op_node = node.child_by_field_name("operator")
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            if op_node is None or left is None or right is None:
                continue
            op_bytes = source_bytes[op_node.start_byte : op_node.end_byte]
            swap = _ARITH_OP_BYTES.get(op_bytes)
            if swap is None:
                continue
            # RFC P0-1: Only mutate `+` -> `-` when at least one operand is numeric
            # to avoid false TypeError kills on `str + str` / `list + list` / dynamic vars.
            if op_bytes == b"+" and not (_is_numeric_node(left) or _is_numeric_node(right)):
                continue
            if op_bytes == b"*":
                lu = _unwrap_parens(left)
                ru = _unwrap_parens(right)
                if (lu is not None and lu.type in _NON_NUMERIC_MUL_TYPES) or (
                    ru is not None and ru.type in _NON_NUMERIC_MUL_TYPES
                ):
                    continue
            new_op, suffix = swap
            mutated, skipped = _build_validated_patch(
                source_bytes, op_node.start_byte, op_node.end_byte, new_op, filename
            )
            if skipped or mutated is None:
                self.last_skipped_syntax += 1
                continue
            start_ln, end_ln = _node_line_range(node)
            orig_bytes = source_bytes[node.start_byte : node.end_byte]
            rel_s = op_node.start_byte - node.start_byte
            rel_e = op_node.end_byte - node.start_byte
            mut_code = _decode(orig_bytes[:rel_s] + new_op + orig_bytes[rel_e:])
            results.append(
                ASTMutationResult(
                    line_no=start_ln,
                    end_line=end_ln,
                    operator_name=f"{self.name}_{suffix}",
                    original_code=_decode(orig_bytes),
                    mutated_code=mut_code,
                    mutated_source=_decode(mutated),
                )
            )
        return results


class BranchConstantFlip(BaseMutationOperator):
    """算子 6 (V1 核心): 分支条件恒真/恒假（覆盖 `if_statement` 与 `elif_clause`）。"""

    name = "BranchConstantFlip"
    is_v1_core = True

    def generate(
        self,
        source_bytes: bytes,
        tree: tree_sitter.Tree,
        target_lines: set[int],
        ignored_ranges: list[tuple[int, int]],
        filename: str = "<mutant>",
    ) -> list[ASTMutationResult]:
        results: list[ASTMutationResult] = []
        self.last_skipped_syntax = 0
        for node in _walk_cst(tree.root_node):
            if node.type not in ("if_statement", "elif_clause"):
                continue
            if _is_in_ignored_range(node, ignored_ranges):
                continue
            cond = node.child_by_field_name("condition")
            if cond is None:
                continue
            if not _matches_target_lines(cond, target_lines) and (
                (node.start_point.row + 1) not in target_lines
            ):
                continue
            if node.type == "if_statement":
                if _is_main_guard_node(node, source_bytes) or _is_type_checking_guard_node(
                    node, source_bytes
                ):
                    continue
                parent_if = node
            else:
                parent_if = node.parent if node.parent is not None else node

            kw = "if" if node.type == "if_statement" else "elif"
            orig_cond_bytes = source_bytes[cond.start_byte : cond.end_byte]
            orig_cond_unwrapped = _unwrap_parens(cond)
            orig_cond_text = _decode(orig_cond_bytes)
            start_ln, _ = _node_line_range(node)
            _, end_ln = _node_line_range(cond)
            unreachable_else = (
                parent_if.type == "if_statement"
                and _has_unreachable_else(parent_if, source_bytes)
            )

            for const_val in (True, False):
                if const_val is True and unreachable_else:
                    continue
                if orig_cond_unwrapped is not None and (
                    (const_val is True and orig_cond_unwrapped.type == "true")
                    or (const_val is False and orig_cond_unwrapped.type == "false")
                ):
                    continue
                const_bytes = b"True" if const_val else b"False"
                repl = _format_expr_replacement(orig_cond_bytes, const_bytes)
                mutated, skipped = _build_validated_patch(
                    source_bytes, cond.start_byte, cond.end_byte, repl, filename
                )
                if skipped or mutated is None:
                    self.last_skipped_syntax += 1
                    continue
                results.append(
                    ASTMutationResult(
                        line_no=start_ln,
                        end_line=end_ln,
                        operator_name=f"{self.name}_To{const_val}",
                        original_code=f"{kw} {orig_cond_text}:",
                        mutated_code=f"{kw} {const_val}:",
                        mutated_source=_decode(mutated),
                    )
                )
        return results


class ReturnNoneMutator(BaseMutationOperator):
    """算子 7 (V1 核心): 返回值置空 (`return expr` -> `return None`)，专抓无断言水单测。"""

    name = "ReturnNoneMutator"
    is_v1_core = True

    def generate(
        self,
        source_bytes: bytes,
        tree: tree_sitter.Tree,
        target_lines: set[int],
        ignored_ranges: list[tuple[int, int]],
        filename: str = "<mutant>",
    ) -> list[ASTMutationResult]:
        results: list[ASTMutationResult] = []
        self.last_skipped_syntax = 0
        for node in _walk_cst(tree.root_node):
            if node.type != "return_statement":
                continue
            if _is_in_ignored_range(node, ignored_ranges):
                continue
            if not _matches_target_lines(node, target_lines):
                continue
            value_children = [c for c in node.named_children if c.type != "comment"]
            if not value_children:
                continue
            # Single `return None` is a no-op
            if len(value_children) == 1 and value_children[0].type == "none":
                continue
            val_start = value_children[0].start_byte
            val_end = value_children[-1].end_byte
            orig_val_bytes = source_bytes[val_start:val_end]
            repl = _format_expr_replacement(orig_val_bytes, b"None")
            mutated, skipped = _build_validated_patch(
                source_bytes, val_start, val_end, repl, filename
            )
            if skipped or mutated is None:
                self.last_skipped_syntax += 1
                continue
            start_ln, end_ln = _node_line_range(node)
            results.append(
                ASTMutationResult(
                    line_no=start_ln,
                    end_line=end_ln,
                    operator_name=self.name,
                    original_code=_decode(source_bytes[node.start_byte : node.end_byte]),
                    mutated_code="return None",
                    mutated_source=_decode(mutated),
                )
            )
        return results


def _is_deduped_boundary_literal(node: tree_sitter.Node, raw_bytes: bytes) -> bool:
    """Skip `0`/`1` directly inside `<`, `<=`, `>`, `>=` (covered by BoundaryCompareSwap)."""
    if raw_bytes not in (b"0", b"1"):
        return False
    parent = node.parent
    while parent is not None and parent.type == "parenthesized_expression":
        parent = parent.parent
    if parent is None or parent.type != "comparison_operator":
        return False
    return any(
        op.type in ("<", "<=", ">", ">=")
        for op in _comparison_operator_nodes(parent)
    )


def _is_tuning_constant_context(node: tree_sitter.Node, source_bytes: bytes) -> bool:
    """Skip literals directly assigned to operational/tuning names or keyword args."""
    parent = node.parent
    while parent is not None and parent.type == "parenthesized_expression":
        parent = parent.parent
    if parent is None:
        return False
    if parent.type == "assignment":
        left = parent.child_by_field_name("left")
        right = parent.child_by_field_name("right")
        if left is not None and right is not None and right.start_byte <= node.start_byte:
            name = _decode(source_bytes[left.start_byte : left.end_byte])
            if _is_tuning_name(name):
                return True
    if parent.type == "keyword_argument":
        kw_name = parent.child_by_field_name("name")
        if kw_name is not None:
            name = _decode(source_bytes[kw_name.start_byte : kw_name.end_byte])
            if _is_tuning_name(name):
                return True
    return False


class NumberOffset(BaseMutationOperator):
    """算子 8 (V1.5 扩展): 数字常量微调 (0 -> 1, 1 -> 0, n -> n + 1)，含确定性剪枝。"""

    name = "NumberOffset"
    is_v1_core = False

    def generate(
        self,
        source_bytes: bytes,
        tree: tree_sitter.Tree,
        target_lines: set[int],
        ignored_ranges: list[tuple[int, int]],
        filename: str = "<mutant>",
    ) -> list[ASTMutationResult]:
        results: list[ASTMutationResult] = []
        self.last_skipped_syntax = 0
        for node in _walk_cst(tree.root_node):
            if node.type not in ("integer", "float"):
                continue
            if _is_in_ignored_range(node, ignored_ranges):
                continue
            if not _matches_target_lines(node, target_lines):
                continue
            raw_bytes = source_bytes[node.start_byte : node.end_byte]
            # Avoid complex/imaginary literals
            if raw_bytes.endswith((b"j", b"J")):
                continue
            if _is_deduped_boundary_literal(node, raw_bytes):
                continue
            if _is_tuning_constant_context(node, source_bytes):
                continue
            raw_text = _decode(raw_bytes)
            try:
                if node.type == "integer":
                    int_val = int(raw_text, 0)
                    if int_val == 0:
                        new_val_str = "1"
                    elif int_val == 1:
                        new_val_str = "0"
                    else:
                        new_val_str = str(int_val + 1)
                else:
                    flt_val = float(raw_text)
                    new_val_str = (
                        "1.0"
                        if flt_val == 0.0
                        else ("0.0" if flt_val == 1.0 else repr(flt_val + 1))
                    )
            except ValueError:
                continue
            repl = new_val_str.encode("utf-8")
            mutated, skipped = _build_validated_patch(
                source_bytes, node.start_byte, node.end_byte, repl, filename
            )
            if skipped or mutated is None:
                self.last_skipped_syntax += 1
                continue
            start_ln, end_ln = _node_line_range(node)
            results.append(
                ASTMutationResult(
                    line_no=start_ln,
                    end_line=end_ln,
                    operator_name=self.name,
                    original_code=raw_text,
                    mutated_code=new_val_str,
                    mutated_source=_decode(mutated),
                )
            )
        return results


class ExceptionSwallow(BaseMutationOperator):
    """算子 9 (V1.5 扩展): 吞掉异常分支 (`except E: ...` -> `except E: pass`)。"""

    name = "ExceptionSwallow"
    is_v1_core = False

    def generate(
        self,
        source_bytes: bytes,
        tree: tree_sitter.Tree,
        target_lines: set[int],
        ignored_ranges: list[tuple[int, int]],
        filename: str = "<mutant>",
    ) -> list[ASTMutationResult]:
        results: list[ASTMutationResult] = []
        self.last_skipped_syntax = 0
        for node in _walk_cst(tree.root_node):
            if node.type != "except_clause":
                continue
            if _is_in_ignored_range(node, ignored_ranges):
                continue
            start_ln = node.start_point.row + 1
            block = next((c for c in node.children if c.type == "block"), None)
            if block is None:
                continue
            if start_ln not in target_lines and not _matches_target_lines(node, target_lines):
                continue
            stmts = [c for c in block.named_children if c.type != "comment"]
            if len(stmts) == 1 and stmts[0].type == "pass_statement":
                continue
            orig_block = source_bytes[block.start_byte : block.end_byte]
            nl_count = orig_block.count(b"\n")
            repl = b"pass" + (b"\n" * nl_count)
            mutated, skipped = _build_validated_patch(
                source_bytes, block.start_byte, block.end_byte, repl, filename
            )
            if skipped or mutated is None:
                self.last_skipped_syntax += 1
                continue
            header_bytes = source_bytes[node.start_byte : block.start_byte].splitlines()[0]
            header = _decode(header_bytes).strip()
            _, end_ln = _node_line_range(node)
            results.append(
                ASTMutationResult(
                    line_no=start_ln,
                    end_line=end_ln,
                    operator_name=self.name,
                    original_code=f"{header} ...",
                    mutated_code=f"{header} pass",
                    mutated_source=_decode(mutated),
                )
            )
        return results


class MemberBreakSkip(BaseMutationOperator):
    """算子 10 (V1.5 扩展): 循环控制翻转 (`break` <-> `continue`)。"""

    name = "MemberBreakSkip"
    is_v1_core = False

    def generate(
        self,
        source_bytes: bytes,
        tree: tree_sitter.Tree,
        target_lines: set[int],
        ignored_ranges: list[tuple[int, int]],
        filename: str = "<mutant>",
    ) -> list[ASTMutationResult]:
        results: list[ASTMutationResult] = []
        self.last_skipped_syntax = 0
        for node in _walk_cst(tree.root_node):
            if node.type not in ("break_statement", "continue_statement"):
                continue
            if _is_in_ignored_range(node, ignored_ranges):
                continue
            if not _matches_target_lines(node, target_lines):
                continue
            if node.type == "break_statement":
                repl, orig_code, mut_code = b"continue", "break", "continue"
                suffix = "BreakToContinue"
            else:
                repl, orig_code, mut_code = b"break", "continue", "break"
                suffix = "ContinueToBreak"
            mutated, skipped = _build_validated_patch(
                source_bytes, node.start_byte, node.end_byte, repl, filename
            )
            if skipped or mutated is None:
                self.last_skipped_syntax += 1
                continue
            start_ln, end_ln = _node_line_range(node)
            results.append(
                ASTMutationResult(
                    line_no=start_ln,
                    end_line=end_ln,
                    operator_name=f"{self.name}_{suffix}",
                    original_code=orig_code,
                    mutated_code=mut_code,
                    mutated_source=_decode(mutated),
                )
            )
        return results


class CollectionMembershipDrop(BaseMutationOperator):
    """算子 11 (V1.5 扩展): 语法安全的容器元素删减 (`in`/`not in` 的 tuple/list/set)。"""

    name = "CollectionMembershipDrop"
    is_v1_core = False

    def generate(
        self,
        source_bytes: bytes,
        tree: tree_sitter.Tree,
        target_lines: set[int],
        ignored_ranges: list[tuple[int, int]],
        filename: str = "<mutant>",
    ) -> list[ASTMutationResult]:
        results: list[ASTMutationResult] = []
        self.last_skipped_syntax = 0
        for node in _walk_cst(tree.root_node):
            if node.type != "comparison_operator":
                continue
            if _is_in_ignored_range(node, ignored_ranges):
                continue
            if not _matches_target_lines(node, target_lines):
                continue
            comp_orig_bytes = source_bytes[node.start_byte : node.end_byte]
            start_ln, end_ln = _node_line_range(node)
            for idx in range(node.child_count):
                if node.field_name_for_child(idx) != "operators":
                    continue
                child = node.child(idx)
                if child is None:
                    continue
                op_bytes = source_bytes[child.start_byte : child.end_byte].strip()
                if op_bytes not in (b"in", b"not in"):
                    continue
                rhs = None
                for nxt in range(idx + 1, node.child_count):
                    cand = node.child(nxt)
                    if cand is not None and cand.type != "comment":
                        rhs = cand
                        break
                container = _unwrap_parens(rhs)
                if container is None or container.type not in ("tuple", "list", "set"):
                    continue
                elts = [c for c in container.named_children if c.type != "comment"]
                if not elts or len(elts) > 8:
                    continue
                if any(e.type in ("list_splat", "generator_expression") for e in elts):
                    continue
                if container.type in ("tuple", "set") and len(elts) < 2:
                    continue
                open_d, close_d = {
                    "tuple": (b"(", b")"),
                    "list": (b"[", b"]"),
                    "set": (b"{", b"}"),
                }[container.type]
                orig_container_bytes = source_bytes[container.start_byte : container.end_byte]
                orig_nl = orig_container_bytes.count(b"\n")
                for elt_idx in range(len(elts)):
                    kept_slices = [
                        source_bytes[e.start_byte : e.end_byte]
                        for i, e in enumerate(elts)
                        if i != elt_idx
                    ]
                    if not kept_slices:
                        inner = b""
                    elif container.type == "tuple" and len(kept_slices) == 1:
                        # Single-element tuple MUST keep trailing comma to avoid degrading to scalar
                        inner = kept_slices[0] + b","
                    else:
                        inner = b", ".join(kept_slices)
                    pad_nl = max(0, orig_nl - inner.count(b"\n"))
                    rebuilt_bytes = open_d + inner + (b"\n" * pad_nl) + close_d
                    mutated, skipped = _build_validated_patch(
                        source_bytes,
                        container.start_byte,
                        container.end_byte,
                        rebuilt_bytes,
                        filename,
                    )
                    if skipped or mutated is None:
                        self.last_skipped_syntax += 1
                        continue
                    display_container = open_d + inner + close_d
                    rel_s = container.start_byte - node.start_byte
                    rel_e = container.end_byte - node.start_byte
                    mut_code = _decode(
                        comp_orig_bytes[:rel_s] + display_container + comp_orig_bytes[rel_e:]
                    )
                    results.append(
                        ASTMutationResult(
                            line_no=start_ln,
                            end_line=end_ln,
                            operator_name=f"{self.name}_DropIdx{elt_idx}",
                            original_code=_decode(comp_orig_bytes),
                            mutated_code=mut_code,
                            mutated_source=_decode(mutated),
                        )
                    )
        return results


CollectionElementDrop = CollectionMembershipDrop

V1_CORE_OPERATORS: tuple[BaseMutationOperator, ...] = (
    BoundaryCompareSwap(),
    EqualitySwap(),
    BoolOpInvert(),
    UnaryNotDrop(),
    ArithmeticSwap(),
    BranchConstantFlip(),
    ReturnNoneMutator(),
)

V15_EXTENDED_OPERATORS: tuple[BaseMutationOperator, ...] = (
    NumberOffset(),
    ExceptionSwallow(),
    MemberBreakSkip(),
    CollectionMembershipDrop(),
)

ALL_OPERATORS: tuple[BaseMutationOperator, ...] = V1_CORE_OPERATORS + V15_EXTENDED_OPERATORS
