"""Diff-scoped mutant generator with equivalent/noise context filtering."""

import ast
from dataclasses import dataclass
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


@dataclass
class GeneratedMutant:
    """Executable mutant pairing a domain `Mutant` record with its full mutated file source."""

    mutant: Mutant
    mutated_source: str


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
                mutant_id = f"{file_path}:{res.line_no}:{op.name}:{counter}"
                mutant = Mutant(
                    mutant_id=mutant_id,
                    file_path=file_path,
                    line_no=res.line_no,
                    operator_name=res.operator_name,
                    original_code=res.original_code,
                    mutated_code=res.mutated_code,
                    status=MutantStatus.SURVIVED,  # initial status prior to execution
                )
                generated.append(GeneratedMutant(mutant=mutant, mutated_source=res.mutated_source))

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
