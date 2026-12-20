"""Diff-scoped mutant generator with pure-syntax CST noise filtering and 4-tier sampling."""

import ast
import re
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path

import tree_sitter

from diffguard.models.diff import ChangeType, FileDiff
from diffguard.models.mutation import Mutant, MutantStatus
from diffguard.mutation.operators import (
    ALL_OPERATORS,
    V1_CORE_OPERATORS,
    BaseMutationOperator,
    _is_main_guard_node,
    _is_type_checking_guard_node,
    _walk_cst,
    parse_python_cst,
)

_LOGGER_NAMES = frozenset({"logger", "logging", "log"})
_DISPLAY_DUNDERS = frozenset({"__repr__", "__str__", "__format__"})

# Frozen v2.0 RFC 4-tier priority buckets (lower rank = higher defect-detection priority).
_OPERATOR_PRIORITY_TIERS: tuple[tuple[str, int], ...] = (
    # Tier 1
    ("BoundaryCompareSwap", 1),
    ("EqualitySwap", 1),
    ("BoolOpInvert", 1),
    ("CollectionMembershipDrop", 1),
    ("CollectionElementDrop", 1),
    # Tier 2
    ("UnaryNotDrop", 2),
    ("BranchConstantFlip", 2),
    ("ExceptionSwallow", 2),
    # Tier 3
    ("ReturnNoneMutator", 3),
    ("MemberBreakSkip", 3),
    # Tier 4
    ("ArithmeticSwap", 4),
    ("NumberOffset", 4),
)


def _operator_priority(operator_name: str) -> int:
    for prefix, rank in _OPERATOR_PRIORITY_TIERS:
        if operator_name.startswith(prefix):
            return rank
    return 4


def build_kill_hint(operator_name: str, original_code: str, mutated_code: str) -> str:
    """Return concrete, actionable assertion guidance for humans and local Coding Agents."""
    if operator_name.startswith("BoundaryCompareSwap"):
        return (
            f"Assert the exact boundary input where both sides of `{original_code}` are equal "
            f"so `{mutated_code}` produces a different branch/return value."
        )
    if operator_name.startswith("BoolOpInvert"):
        return (
            f"Test mixed truthy/falsy combinations for `{original_code}` (one side True, the "
            f"other False) to distinguish `and` from `or`."
        )
    if operator_name.startswith("EqualitySwap"):
        return (
            f"Assert both matching and non-matching inputs around `{original_code}` and verify "
            "the exact return value or side effect."
        )
    if operator_name.startswith(("CollectionMembershipDrop", "CollectionElementDrop")):
        return (
            f"Include a test case exercising the specific dropped member between "
            f"`{original_code}` and `{mutated_code}`."
        )
    if operator_name.startswith("ExceptionSwallow"):
        return (
            f"Verify error propagation or handler behavior when `{original_code}` triggers "
            "(e.g. via `pytest.raises(...)` or asserting error state)."
        )
    if operator_name.startswith("BranchConstantFlip_ToTrue"):
        return f"Test an input where `{original_code}` evaluates to False (else/fallthrough path)."
    if operator_name.startswith("BranchConstantFlip_ToFalse"):
        return f"Test an input where `{original_code}` evaluates to True (taken branch path)."
    if operator_name.startswith("UnaryNotDrop"):
        return f"Assert distinct outcomes for truthy vs falsy inputs to `{original_code}`."
    if operator_name.startswith("ReturnNoneMutator"):
        return (
            f"Assert the exact non-None return value produced by `{original_code}` "
            "(avoid bare call without return assertion)."
        )
    if operator_name.startswith("ArithmeticSwap"):
        return (
            f"Use non-zero, non-identity numeric inputs (avoid 0 or 1) and assert exact output "
            f"for `{original_code}`."
        )
    if operator_name.startswith("NumberOffset"):
        return (
            f"Assert exact numeric threshold/value dependent on constant `{original_code}` "
            f"(distinguishing it from `{mutated_code}`)."
        )
    if operator_name.startswith("MemberBreakSkip"):
        return (
            "Provide a multi-element iterable where subsequent elements after the early exit "
            "would alter the result if `break` became `continue`."
        )
    return f"Add a specific assertion distinguishing `{original_code}` from `{mutated_code}`."


def select_stratified_mutants(
    mutants: list["GeneratedMutant"],
    max_mutants: int,
    max_per_line: int = 2,
) -> list["GeneratedMutant"]:
    """Select up to `max_mutants` across 4 priority tiers, capping at `max_per_line` per line."""
    if max_mutants <= 0 or len(mutants) <= max_mutants:
        return list(mutants)

    # First cap per (file_path, line_no) keeping the highest-priority operators on each line.
    if max_per_line > 0:
        by_line: dict[tuple[str, int], list[GeneratedMutant]] = defaultdict(list)
        line_order: list[tuple[str, int]] = []
        for item in mutants:
            key = (item.mutant.file_path, item.mutant.line_no)
            if key not in by_line:
                line_order.append(key)
            by_line[key].append(item)
        capped: list[GeneratedMutant] = []
        for key in line_order:
            ranked_line = sorted(
                by_line[key],
                key=lambda gm: (
                    _operator_priority(gm.mutant.operator_name),
                    gm.mutant.operator_name,
                ),
            )
            capped.extend(ranked_line[:max_per_line])
    else:
        capped = list(mutants)

    if len(capped) <= max_mutants:
        return capped

    # Group by file -> 15-line region bucket so every file and function region gets turns.
    by_file_buckets: dict[str, dict[int, list[GeneratedMutant]]] = defaultdict(
        lambda: defaultdict(list)
    )
    file_order: list[str] = []
    for item in capped:
        fp = item.mutant.file_path
        if fp not in by_file_buckets:
            file_order.append(fp)
        bucket = item.mutant.line_no // 15
        by_file_buckets[fp][bucket].append(item)

    per_file_queues: dict[str, deque[deque[GeneratedMutant]]] = {}
    for fp in file_order:
        region_queues: deque[deque[GeneratedMutant]] = deque()
        for bucket in sorted(by_file_buckets[fp].keys()):
            ranked = sorted(
                by_file_buckets[fp][bucket],
                key=lambda gm: (_operator_priority(gm.mutant.operator_name), gm.mutant.line_no),
            )
            region_queues.append(deque(ranked))
        per_file_queues[fp] = region_queues

    selected: list[GeneratedMutant] = []
    active_files = deque(file_order)
    while active_files and len(selected) < max_mutants:
        fp = active_files.popleft()
        regions = per_file_queues[fp]
        if not regions:
            continue
        reg_q = regions.popleft()
        selected.append(reg_q.popleft())
        if reg_q:
            regions.append(reg_q)
        if regions:
            active_files.append(fp)

    return selected


_SQL_DESTRUCTIVE_RE = re.compile(
    r"\b(DROP\s+TABLE|TRUNCATE(?:\s+TABLE)?\s+[A-Za-z_\"`\[]+|TRUNCATE\s+TABLE)\b",
    re.IGNORECASE,
)


def _mark_node_lines(node: ast.AST, out: set[int]) -> None:
    for sub in ast.walk(node):
        ln = getattr(sub, "lineno", None)
        if isinstance(ln, int):
            out.add(ln)
            end_ln = getattr(sub, "end_lineno", None)
            if isinstance(sub, ast.expr) and isinstance(end_ln, int) and end_ln >= ln:
                out.update(range(ln, end_ln + 1))


def collect_import_time_lines(tree: ast.Module) -> set[int]:
    """Return line numbers executed at module import / class definition time (outside functions)."""
    lines: set[int] = set()

    def _visit(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                _mark_node_lines(dec, lines)
            for default_node in node.args.defaults:
                _mark_node_lines(default_node, lines)
            for kw_default in node.args.kw_defaults:
                if kw_default is not None:
                    _mark_node_lines(kw_default, lines)
            return
        if isinstance(node, ast.ClassDef):
            lines.add(node.lineno)
            for dec in node.decorator_list:
                _mark_node_lines(dec, lines)
            for base in node.bases:
                _mark_node_lines(base, lines)
            for kw in node.keywords:
                _mark_node_lines(kw, lines)
            for stmt in node.body:
                _visit(stmt)
            return
        ln = getattr(node, "lineno", None)
        if isinstance(ln, int):
            lines.add(ln)
            end_ln = getattr(node, "end_lineno", None)
            if isinstance(node, ast.expr) and isinstance(end_ln, int) and end_ln >= ln:
                lines.update(range(ln, end_ln + 1))
        for child in ast.iter_child_nodes(node):
            _visit(child)

    for stmt in tree.body:
        _visit(stmt)
    return lines


def detect_unsafe_side_effects(node: ast.AST) -> list[str]:
    """Detect narrow, high-risk destructive side effects (`shutil.rmtree`, `os.system`, SQL)."""
    reasons: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            fn = sub.func
            if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
                if fn.value.id == "shutil" and fn.attr == "rmtree":
                    reasons.add("shutil.rmtree")
                elif fn.value.id == "os" and fn.attr == "system":
                    reasons.add("os.system")
            elif isinstance(fn, ast.Name) and fn.id == "rmtree":
                reasons.add("shutil.rmtree")
        elif isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            match = _SQL_DESTRUCTIVE_RE.search(sub.value)
            if match:
                token = " ".join(match.group(1).upper().split()[:2])
                reasons.add(f"SQL {token}")
    return sorted(reasons)


@dataclass
class GeneratedMutant:
    """Executable mutant pairing a domain `Mutant` record with its full mutated file source."""

    mutant: Mutant
    mutated_source: str
    is_import_time: bool = False
    unsafe_side_effects: list[str] = field(default_factory=list)


def _is_noise_call(node: tree_sitter.Node, source_bytes: bytes) -> bool:
    fn = node.child_by_field_name("function")
    if fn is None:
        return False
    if fn.type == "identifier" and source_bytes[fn.start_byte : fn.end_byte] == b"print":
        return True
    if fn.type == "attribute":
        obj = fn.child_by_field_name("object")
        attr = fn.child_by_field_name("attribute")
        if obj is not None and obj.type == "identifier":
            obj_name = source_bytes[obj.start_byte : obj.end_byte].decode("utf-8", errors="replace")
            if obj_name in _LOGGER_NAMES:
                return True
            if (
                obj_name == "warnings"
                and attr is not None
                and source_bytes[attr.start_byte : attr.end_byte] == b"warn"
            ):
                return True
    return False


def _first_stmt_is_docstring(block_or_module: tree_sitter.Node) -> tree_sitter.Node | None:
    for child in block_or_module.named_children:
        if child.type == "comment":
            continue
        if child.type == "expression_statement":
            exprs = [c for c in child.named_children if c.type != "comment"]
            if len(exprs) == 1 and exprs[0].type in ("string", "concatenated_string"):
                return child
        return None
    return None


def collect_ignored_byte_ranges(
    tree: tree_sitter.Tree,
    source_bytes: bytes,
) -> tuple[list[tuple[int, int]], list[int]]:
    """Collect pure-syntax deterministic noise byte ranges and representative line numbers.

    Excludes:
    - Module/class/function docstrings
    - `logger.*`, `logging.*`, `log.*`, `print(...)`, `warnings.warn(...)` calls
    - `assert` statements
    - Type annotations (`type` nodes, `return_type`, `type_alias_statement`)
    - Display dunder methods (`__repr__`, `__str__`, `__format__`)
    - `if __name__ == "__main__":` and `if TYPE_CHECKING:` blocks
    """
    ranges: list[tuple[int, int]] = []
    marker_lines: list[int] = []

    def _ignore(node: tree_sitter.Node, *, count_marker: bool = False) -> None:
        ranges.append((node.start_byte, node.end_byte))
        if count_marker:
            marker_lines.append(node.start_point.row + 1)

    for node in _walk_cst(tree.root_node):
        ntype = node.type
        if ntype == "module":
            doc = _first_stmt_is_docstring(node)
            if doc is not None:
                _ignore(doc, count_marker=True)
        elif ntype == "class_definition":
            body = node.child_by_field_name("body")
            if body is not None:
                doc = _first_stmt_is_docstring(body)
                if doc is not None:
                    _ignore(doc, count_marker=True)
        elif ntype == "function_definition":
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                fn_name = source_bytes[name_node.start_byte : name_node.end_byte].decode(
                    "utf-8", errors="replace"
                )
                if fn_name in _DISPLAY_DUNDERS:
                    _ignore(node, count_marker=True)
                    continue
            ret_type = node.child_by_field_name("return_type")
            if ret_type is not None:
                _ignore(ret_type)
            body = node.child_by_field_name("body")
            if body is not None:
                doc = _first_stmt_is_docstring(body)
                if doc is not None:
                    _ignore(doc, count_marker=True)
        elif ntype in ("type", "type_alias_statement"):
            _ignore(node, count_marker=(ntype == "type_alias_statement"))
        elif ntype == "assert_statement":
            _ignore(node, count_marker=True)
        elif ntype == "call" and _is_noise_call(node, source_bytes):
            _ignore(node, count_marker=True)
        elif ntype == "if_statement" and (
            _is_main_guard_node(node, source_bytes)
            or _is_type_checking_guard_node(node, source_bytes)
        ):
            _ignore(node, count_marker=True)

    return ranges, marker_lines


class MutantGenerator:
    """Diff 级增量字节偏移变异体生成器（仅对变更行生成变异体并过滤确定性噪音）。"""

    def __init__(
        self,
        include_v15: bool = True,
        operators: tuple[BaseMutationOperator, ...] | None = None,
    ) -> None:
        if operators is not None:
            self.operators = operators
        else:
            self.operators = ALL_OPERATORS if include_v15 else V1_CORE_OPERATORS
        self.last_skipped_syntax: int = 0

    def generate_for_source(
        self,
        source: str,
        file_path: str,
        changed_lines: list[int],
    ) -> tuple[list[GeneratedMutant], int]:
        """Generate single-point mutants on `changed_lines`. Returns `(mutants, skipped_count)`."""
        self.last_skipped_syntax = 0
        if not changed_lines:
            return [], 0

        source_bytes = source.encode("utf-8")
        try:
            ast_tree = ast.parse(source)
        except SyntaxError:
            return [], 0

        cst_tree = parse_python_cst(source_bytes)
        target_lines = set(changed_lines)
        ignored_ranges, marker_lines = collect_ignored_byte_ranges(cst_tree, source_bytes)
        import_time_lines = collect_import_time_lines(ast_tree)

        func_unsafe_ranges: list[tuple[int, int, list[str]]] = []
        for fn_node in ast.walk(ast_tree):
            if isinstance(fn_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                effects = detect_unsafe_side_effects(fn_node)
                if effects:
                    end_ln = int(getattr(fn_node, "end_lineno", fn_node.lineno) or fn_node.lineno)
                    func_unsafe_ranges.append((fn_node.lineno, end_ln, effects))

        skipped_count = sum(1 for ln in marker_lines if ln in target_lines)
        skipped_syntax = 0
        generated: list[GeneratedMutant] = []
        counter = 0

        for op in self.operators:
            op_results = op.generate(
                source_bytes,
                cst_tree,
                target_lines=target_lines,
                ignored_ranges=ignored_ranges,
                filename=file_path,
            )
            skipped_syntax += op.last_skipped_syntax
            for res in op_results:
                counter += 1
                end_ln_val = res.end_line or res.line_no
                line_effects: set[str] = set()
                for start_ln, end_ln, effs in func_unsafe_ranges:
                    if start_ln <= res.line_no <= end_ln:
                        line_effects.update(effs)
                sorted_effects = sorted(line_effects)
                is_imp_time = any(
                    ln in import_time_lines for ln in range(res.line_no, end_ln_val + 1)
                )
                mutant_id = f"{file_path}:{res.line_no}:{op.name}:{counter}"
                mutant = Mutant(
                    mutant_id=mutant_id,
                    file_path=file_path,
                    line_no=res.line_no,
                    end_line=end_ln_val,
                    operator_name=res.operator_name,
                    original_code=res.original_code,
                    mutated_code=res.mutated_code,
                    status=MutantStatus.SURVIVED,  # initial status prior to execution
                    kill_hint=build_kill_hint(
                        res.operator_name,
                        res.original_code,
                        res.mutated_code,
                    ),
                    unsafe_side_effect_reasons=sorted_effects,
                )
                generated.append(
                    GeneratedMutant(
                        mutant=mutant,
                        mutated_source=res.mutated_source,
                        is_import_time=is_imp_time,
                        unsafe_side_effects=sorted_effects,
                    )
                )

        self.last_skipped_syntax = skipped_syntax
        return generated, skipped_count

    def generate_for_diffs(
        self,
        repo_path: Path,
        file_diffs: list[FileDiff],
    ) -> tuple[list[GeneratedMutant], int]:
        """Generate incremental mutants across all non-test Python `FileDiff` objects."""
        all_mutants: list[GeneratedMutant] = []
        total_skipped = 0

        for fd in file_diffs:
            if (
                fd.is_test_file
                or fd.change_type == ChangeType.DELETED
                or not fd.file_path.endswith(".py")
                or not fd.added_lines
            ):
                continue

            abs_path = repo_path / fd.file_path
            if not abs_path.is_file():
                continue

            source = abs_path.read_text(encoding="utf-8", errors="replace")
            mutants, skipped = self.generate_for_source(
                source=source,
                file_path=fd.file_path,
                changed_lines=fd.added_lines,
            )
            all_mutants.extend(mutants)
            total_skipped += skipped

        return all_mutants, total_skipped
