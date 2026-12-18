"""Diff-scoped mutant generator with equivalent/noise context filtering."""

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path

from diffguard.models.diff import ChangeType, FileDiff
from diffguard.models.mutation import Mutant, MutantStatus
from diffguard.mutation.operators import (
    ALL_OPERATORS,
    V1_CORE_OPERATORS,
    BaseMutationOperator,
    get_node_uid,
    prepare_ast_with_uids,
)

_LOGGER_NAMES = frozenset({"logger", "logging", "log", "print"})

# Lower rank number = higher defect-detection priority during stratified sampling.
_OPERATOR_PRIORITY_TIERS: tuple[tuple[str, int], ...] = (
    ("BoundaryCompareSwap", 1),
    ("BoolOpInvert", 1),
    ("EqualitySwap", 1),
    ("CollectionMembershipDrop", 1),
    ("ExceptionSwallow", 1),
    ("BranchConstantFlip", 2),
    ("UnaryNotDrop", 2),
    ("ReturnNoneMutator", 2),
    ("ArithmeticSwap", 3),
    ("NumberOffset", 3),
    ("MemberBreakSkip", 3),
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
    if operator_name.startswith("CollectionMembershipDrop"):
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
) -> list["GeneratedMutant"]:
    """Select up to `max_mutants` evenly across changed files and code regions by operator tier.

    Replaces naive `mutants[:N]` head-slicing so multi-file or large diffs still receive
    balanced high-signal mutation coverage across every modified file and function block.
    """
    if max_mutants <= 0 or len(mutants) <= max_mutants:
        return list(mutants)

    from collections import defaultdict, deque

    # Group by file -> 15-line region bucket so every file and function region gets turns.
    by_file_buckets: dict[str, dict[int, list[GeneratedMutant]]] = defaultdict(
        lambda: defaultdict(list)
    )
    file_order: list[str] = []
    for item in mutants:
        fp = item.mutant.file_path
        if fp not in by_file_buckets:
            file_order.append(fp)
        bucket = item.mutant.line_no // 15
        by_file_buckets[fp][bucket].append(item)

    # Build per-file round-robin queues of region queues, sorted internally by operator priority.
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
    """Detect narrow, high-risk destructive side effects (`shutil.rmtree`, `os.system`, SQL).

    Intentionally excludes common mocked operations like `subprocess.*`, `os.remove`, and `unlink`
    to avoid high false-positive rates in CLI and utility repositories.
    """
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


def _mark_subtree(node: ast.AST, ignored: set[int]) -> None:
    for sub in ast.walk(node):
        ignored.add(get_node_uid(sub))


def _is_logging_or_print_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Name) and func.id == "print":
        return True
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        if func.value.id in _LOGGER_NAMES:
            return True
    return False


def collect_ignored_node_uids(tree: ast.Module) -> set[int]:
    """Filter out non-functional / equivalent-mutant contexts:

    - Docstrings on modules, classes, and functions
    - `logger.*` / `logging.*` / `print(...)` calls
    - Type annotations (`arg.annotation`, `returns`, `AnnAssign.annotation`)
    - `__repr__` and `__str__` methods
    - `if __name__ == "__main__":` and `if TYPE_CHECKING:` blocks
    """
    ignored: set[int] = set()

    for node in ast.walk(tree):
        # 1. Docstrings
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                _mark_subtree(node.body[0], ignored)

        # 2. __repr__ / __str__ methods + function annotations
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name in ("__repr__", "__str__"):
                _mark_subtree(node, ignored)
                continue
            if node.returns is not None:
                _mark_subtree(node.returns, ignored)
            for arg in [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]:
                if arg.annotation is not None:
                    _mark_subtree(arg.annotation, ignored)
            if node.args.vararg and node.args.vararg.annotation:
                _mark_subtree(node.args.vararg.annotation, ignored)
            if node.args.kwarg and node.args.kwarg.annotation:
                _mark_subtree(node.args.kwarg.annotation, ignored)

        # 3. AnnAssign annotations
        if isinstance(node, ast.AnnAssign) and node.annotation is not None:
            _mark_subtree(node.annotation, ignored)

        # 4. logger.* / logging.* / print(...)
        if isinstance(node, ast.Call) and _is_logging_or_print_call(node):
            _mark_subtree(node, ignored)

        # 5. __main__ and TYPE_CHECKING guards
        if isinstance(node, ast.If):
            test = node.test
            is_type_check = (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
                isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
            )
            is_main = (
                isinstance(test, ast.Compare)
                and isinstance(test.left, ast.Name)
                and test.left.id == "__name__"
            )
            if is_type_check or is_main:
                _mark_subtree(node, ignored)

    return ignored


class MutantGenerator:
    """Diff 级增量单点变异体生成器（仅对 PR 变更行生成变异体并过滤等价噪音）。"""

    def __init__(
        self,
        include_v15: bool = True,
        operators: tuple[BaseMutationOperator, ...] | None = None,
    ) -> None:
        if operators is not None:
            self.operators = operators
        else:
            self.operators = ALL_OPERATORS if include_v15 else V1_CORE_OPERATORS

    def generate_for_source(
        self,
        source: str,
        file_path: str,
        changed_lines: list[int],
    ) -> tuple[list[GeneratedMutant], int]:
        """Generate single-point mutants on `changed_lines`. Returns `(mutants, skipped_count)`."""
        if not changed_lines:
            return [], 0
        try:
            tree = prepare_ast_with_uids(source)
        except SyntaxError:
            return [], 0

        target_lines = set(changed_lines)
        ignored_uids = collect_ignored_node_uids(tree)
        import_time_lines = collect_import_time_lines(tree)
        func_unsafe_ranges: list[tuple[int, int, list[str]]] = []
        for fn_node in ast.walk(tree):
            if isinstance(fn_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                effects = detect_unsafe_side_effects(fn_node)
                if effects:
                    end_ln = int(getattr(fn_node, "end_lineno", fn_node.lineno) or fn_node.lineno)
                    func_unsafe_ranges.append((fn_node.lineno, end_ln, effects))

        # Count ignored AST nodes on changed lines for observability
        skipped_count = sum(
            1
            for n in ast.walk(tree)
            if get_node_uid(n) in ignored_uids
            and getattr(n, "lineno", 0) in target_lines
            and isinstance(n, (ast.Call, ast.Expr, ast.FunctionDef, ast.AsyncFunctionDef))
        )

        generated: list[GeneratedMutant] = []
        counter = 0

        for op in self.operators:
            op_results = op.generate(tree, target_lines=target_lines, ignored_uids=ignored_uids)
            for res in op_results:
                counter += 1
                line_effects: set[str] = set()
                for start_ln, end_ln, effs in func_unsafe_ranges:
                    if start_ln <= res.line_no <= end_ln:
                        line_effects.update(effs)
                sorted_effects = sorted(line_effects)
                is_imp_time = res.line_no in import_time_lines
                mutant_id = f"{file_path}:{res.line_no}:{op.name}:{counter}"
                mutant = Mutant(
                    mutant_id=mutant_id,
                    file_path=file_path,
                    line_no=res.line_no,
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
