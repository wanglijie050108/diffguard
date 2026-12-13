"""10 Python AST mutation operators implemented via `ast.NodeTransformer`."""

import ast
import copy
from abc import ABC, abstractmethod
from dataclasses import dataclass

_UID_ATTR = "_diffguard_uid"


@dataclass(frozen=True)
class ASTMutationResult:
    """Single-point AST mutation output."""

    line_no: int
    operator_name: str
    original_code: str
    mutated_code: str
    mutated_source: str


def _assign_node_uids(tree: ast.AST) -> None:
    for idx, node in enumerate(ast.walk(tree)):
        setattr(node, _UID_ATTR, idx)


def _node_uid(node: ast.AST) -> int:
    return int(getattr(node, _UID_ATTR, -1))


def _is_main_guard(node: ast.If) -> bool:
    if isinstance(node.test, ast.Compare) and len(node.test.ops) == 1:
        left = node.test.left
        right = node.test.comparators[0] if node.test.comparators else None
        if (
            isinstance(left, ast.Name)
            and left.id == "__name__"
            and isinstance(right, ast.Constant)
            and right.value == "__main__"
        ):
            return True
    return False


def _is_type_checking_guard(node: ast.If) -> bool:
    if isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
        return True
    if isinstance(node.test, ast.Attribute) and node.test.attr == "TYPE_CHECKING":
        return True
    return False


_UNREACHABLE_RAISE_NAMES = frozenset({"AssertionError", "NotImplementedError"})


def _is_unreachable_orelse(orelse: list[ast.stmt]) -> bool:
    """Return True when a single-statement `else:` explicitly asserts unreachability."""
    if len(orelse) != 1:
        return False
    stmt = orelse[0]
    if isinstance(stmt, ast.Assert):
        return isinstance(stmt.test, ast.Constant) and stmt.test.value is False
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        func = stmt.value.func
        if isinstance(func, ast.Name) and func.id == "assert_never":
            return True
        if isinstance(func, ast.Attribute) and func.attr == "assert_never":
            return True
    if isinstance(stmt, ast.Raise) and stmt.exc is not None:
        exc = stmt.exc
        exc_name = ""
        if isinstance(exc, ast.Name):
            exc_name = exc.id
        elif isinstance(exc, ast.Call):
            if isinstance(exc.func, ast.Name):
                exc_name = exc.func.id
            elif isinstance(exc.func, ast.Attribute):
                exc_name = exc.func.attr
        return exc_name in _UNREACHABLE_RAISE_NAMES
    return False


class BaseMutationOperator(ABC):
    """增量 AST 变异算子抽象基类（每个算子仅对单个 AST 节点做单点克隆变异）。"""

    name: str
    is_v1_core: bool = True

    @abstractmethod
    def generate(
        self,
        tree: ast.Module,
        target_lines: set[int],
        ignored_uids: set[int],
    ) -> list[ASTMutationResult]:
        """Return single-point AST mutations for nodes whose line is in `target_lines`."""


def _clone_and_apply(
    tree: ast.Module,
    transformer: ast.NodeTransformer,
) -> str | None:
    cloned = copy.deepcopy(tree)
    mutated_tree = transformer.visit(cloned)
    ast.fix_missing_locations(mutated_tree)
    try:
        return ast.unparse(mutated_tree)
    except Exception:
        return None


class _ReplaceByUidTransformer(ast.NodeTransformer):
    def __init__(self, target_uid: int, replacement: ast.AST) -> None:
        self.target_uid = target_uid
        self.replacement = replacement

    def generic_visit(self, node: ast.AST) -> ast.AST:
        if _node_uid(node) == self.target_uid:
            return self.replacement
        return super().generic_visit(node)


class BoundaryCompareSwap(BaseMutationOperator):
    """算子 1 (V1 核心): 边界比较翻转 (> <-> >=, < <-> <=)，专抓 Off-by-One 缺陷。"""

    name = "BoundaryCompareSwap"
    is_v1_core = True

    _SWAPS: dict[type[ast.cmpop], tuple[type[ast.cmpop], str]] = {
        ast.Gt: (ast.GtE, "GtToGtE"),
        ast.GtE: (ast.Gt, "GtEToGt"),
        ast.Lt: (ast.LtE, "LtToLtE"),
        ast.LtE: (ast.Lt, "LtEToLt"),
    }

    def generate(
        self,
        tree: ast.Module,
        target_lines: set[int],
        ignored_uids: set[int],
    ) -> list[ASTMutationResult]:
        results: list[ASTMutationResult] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Compare):
                continue
            uid = _node_uid(node)
            ln = getattr(node, "lineno", 0)
            if uid in ignored_uids or ln not in target_lines:
                continue
            orig_code = ast.unparse(node)
            for idx, op in enumerate(node.ops):
                swap = self._SWAPS.get(type(op))
                if swap is None:
                    continue
                new_op_cls, suffix = swap
                mut_node = copy.deepcopy(node)
                mut_node.ops[idx] = new_op_cls()
                mut_code = ast.unparse(mut_node)
                src = _clone_and_apply(tree, _ReplaceByUidTransformer(uid, mut_node))
                if src is not None:
                    results.append(
                        ASTMutationResult(
                            line_no=ln,
                            operator_name=f"{self.name}_{suffix}",
                            original_code=orig_code,
                            mutated_code=mut_code,
                            mutated_source=src,
                        )
                    )
        return results


class EqualitySwap(BaseMutationOperator):
    """算子 2 (V1 核心): 等值判定反向 (== <-> !=)。"""

    name = "EqualitySwap"
    is_v1_core = True

    _SWAPS: dict[type[ast.cmpop], tuple[type[ast.cmpop], str]] = {
        ast.Eq: (ast.NotEq, "EqToNotEq"),
        ast.NotEq: (ast.Eq, "NotEqToEq"),
    }

    def generate(
        self,
        tree: ast.Module,
        target_lines: set[int],
        ignored_uids: set[int],
    ) -> list[ASTMutationResult]:
        results: list[ASTMutationResult] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Compare):
                continue
            uid = _node_uid(node)
            ln = getattr(node, "lineno", 0)
            if uid in ignored_uids or ln not in target_lines:
                continue
            orig_code = ast.unparse(node)
            for idx, op in enumerate(node.ops):
                swap = self._SWAPS.get(type(op))
                if swap is None:
                    continue
                new_op_cls, suffix = swap
                mut_node = copy.deepcopy(node)
                mut_node.ops[idx] = new_op_cls()
                mut_code = ast.unparse(mut_node)
                src = _clone_and_apply(tree, _ReplaceByUidTransformer(uid, mut_node))
                if src is not None:
                    results.append(
                        ASTMutationResult(
                            line_no=ln,
                            operator_name=f"{self.name}_{suffix}",
                            original_code=orig_code,
                            mutated_code=mut_code,
                            mutated_source=src,
                        )
                    )
        return results


class BoolOpInvert(BaseMutationOperator):
    """算子 3 (V1 核心): 布尔逻辑反转 (and <-> or)。"""

    name = "BoolOpInvert"
    is_v1_core = True

    def generate(
        self,
        tree: ast.Module,
        target_lines: set[int],
        ignored_uids: set[int],
    ) -> list[ASTMutationResult]:
        results: list[ASTMutationResult] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.BoolOp):
                continue
            uid = _node_uid(node)
            ln = getattr(node, "lineno", 0)
            if uid in ignored_uids or ln not in target_lines:
                continue
            orig_code = ast.unparse(node)
            mut_node = copy.deepcopy(node)
            if isinstance(node.op, ast.And):
                mut_node.op = ast.Or()
                suffix = "AndToOr"
            elif isinstance(node.op, ast.Or):
                mut_node.op = ast.And()
                suffix = "OrToAnd"
            else:
                continue
            mut_code = ast.unparse(mut_node)
            src = _clone_and_apply(tree, _ReplaceByUidTransformer(uid, mut_node))
            if src is not None:
                results.append(
                    ASTMutationResult(
                        line_no=ln,
                        operator_name=f"{self.name}_{suffix}",
                        original_code=orig_code,
                        mutated_code=mut_code,
                        mutated_source=src,
                    )
                )
        return results


class UnaryNotDrop(BaseMutationOperator):
    """算子 4 (V1 核心): 去掉 `not` 一元取反 (not x -> x)。"""

    name = "UnaryNotDrop"
    is_v1_core = True

    def generate(
        self,
        tree: ast.Module,
        target_lines: set[int],
        ignored_uids: set[int],
    ) -> list[ASTMutationResult]:
        results: list[ASTMutationResult] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.UnaryOp) or not isinstance(node.op, ast.Not):
                continue
            uid = _node_uid(node)
            ln = getattr(node, "lineno", 0)
            if uid in ignored_uids or ln not in target_lines:
                continue
            orig_code = ast.unparse(node)
            mut_node = copy.deepcopy(node.operand)
            mut_code = ast.unparse(mut_node)
            src = _clone_and_apply(tree, _ReplaceByUidTransformer(uid, mut_node))
            if src is not None:
                results.append(
                    ASTMutationResult(
                        line_no=ln,
                        operator_name=self.name,
                        original_code=orig_code,
                        mutated_code=mut_code,
                        mutated_source=src,
                    )
                )
        return results


class ArithmeticSwap(BaseMutationOperator):
    """算子 5 (V1 核心): 算术运算符替换 (+ <-> -, * <-> /)。"""

    name = "ArithmeticSwap"
    is_v1_core = True

    _SWAPS: dict[type[ast.operator], tuple[type[ast.operator], str]] = {
        ast.Add: (ast.Sub, "AddToSub"),
        ast.Sub: (ast.Add, "SubToAdd"),
        ast.Mult: (ast.Div, "MultToDiv"),
        ast.Div: (ast.Mult, "DivToMult"),
    }

    def generate(
        self,
        tree: ast.Module,
        target_lines: set[int],
        ignored_uids: set[int],
    ) -> list[ASTMutationResult]:
        results: list[ASTMutationResult] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.BinOp):
                continue
            uid = _node_uid(node)
            ln = getattr(node, "lineno", 0)
            if uid in ignored_uids or ln not in target_lines:
                continue
            swap = self._SWAPS.get(type(node.op))
            if swap is None:
                continue
            # Avoid noisy string concatenation -> subtraction TypeError mutants
            if isinstance(node.op, ast.Add) and (
                (isinstance(node.left, ast.Constant) and isinstance(node.left.value, str))
                or (isinstance(node.right, ast.Constant) and isinstance(node.right.value, str))
            ):
                continue
            new_op_cls, suffix = swap
            orig_code = ast.unparse(node)
            mut_node = copy.deepcopy(node)
            mut_node.op = new_op_cls()
            mut_code = ast.unparse(mut_node)
            src = _clone_and_apply(tree, _ReplaceByUidTransformer(uid, mut_node))
            if src is not None:
                results.append(
                    ASTMutationResult(
                        line_no=ln,
                        operator_name=f"{self.name}_{suffix}",
                        original_code=orig_code,
                        mutated_code=mut_code,
                        mutated_source=src,
                    )
                )
        return results


class BranchConstantFlip(BaseMutationOperator):
    """算子 6 (V1 核心): 分支条件强制恒真/恒假 (`if cond:` -> `if True:` / `if False:`)。"""

    name = "BranchConstantFlip"
    is_v1_core = True

    def generate(
        self,
        tree: ast.Module,
        target_lines: set[int],
        ignored_uids: set[int],
    ) -> list[ASTMutationResult]:
        results: list[ASTMutationResult] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.If):
                continue
            uid = _node_uid(node)
            ln = getattr(node, "lineno", 0)
            if uid in ignored_uids or ln not in target_lines:
                continue
            if _is_main_guard(node) or _is_type_checking_guard(node):
                continue
            orig_cond = ast.unparse(node.test)
            for const_val in (True, False):
                if const_val is True and _is_unreachable_orelse(node.orelse):
                    continue
                if isinstance(node.test, ast.Constant) and node.test.value is const_val:
                    continue
                mut_node = copy.deepcopy(node)
                mut_node.test = ast.Constant(value=const_val)
                src = _clone_and_apply(tree, _ReplaceByUidTransformer(uid, mut_node))
                if src is not None:
                    results.append(
                        ASTMutationResult(
                            line_no=ln,
                            operator_name=f"{self.name}_To{const_val}",
                            original_code=f"if {orig_cond}:",
                            mutated_code=f"if {const_val}:",
                            mutated_source=src,
                        )
                    )
        return results


class ReturnNoneMutator(BaseMutationOperator):
    """算子 7 (V1 核心): 返回值置空 (`return expr` -> `return None`)，专抓无断言水单测。"""

    name = "ReturnNoneMutator"
    is_v1_core = True

    def generate(
        self,
        tree: ast.Module,
        target_lines: set[int],
        ignored_uids: set[int],
    ) -> list[ASTMutationResult]:
        results: list[ASTMutationResult] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Return) or node.value is None:
                continue
            if isinstance(node.value, ast.Constant) and node.value.value is None:
                continue
            uid = _node_uid(node)
            ln = getattr(node, "lineno", 0)
            if uid in ignored_uids or ln not in target_lines:
                continue
            orig_code = ast.unparse(node)
            mut_node = copy.deepcopy(node)
            mut_node.value = ast.Constant(value=None)
            mut_code = ast.unparse(mut_node)
            src = _clone_and_apply(tree, _ReplaceByUidTransformer(uid, mut_node))
            if src is not None:
                results.append(
                    ASTMutationResult(
                        line_no=ln,
                        operator_name=self.name,
                        original_code=orig_code,
                        mutated_code=mut_code,
                        mutated_source=src,
                    )
                )
        return results


class NumberOffset(BaseMutationOperator):
    """算子 8 (V1.5 扩展): 数字常量微调 (0 -> 1, 1 -> 0, n -> n + 1)，严格排除 bool。"""

    name = "NumberOffset"
    is_v1_core = False

    def generate(
        self,
        tree: ast.Module,
        target_lines: set[int],
        ignored_uids: set[int],
    ) -> list[ASTMutationResult]:
        results: list[ASTMutationResult] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant):
                continue
            # CRITICAL: bool is a subclass of int in Python!
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                continue
            uid = _node_uid(node)
            ln = getattr(node, "lineno", 0)
            if uid in ignored_uids or ln not in target_lines:
                continue
            val = node.value
            if val == 0:
                new_val: int | float = 1
            elif val == 1:
                new_val = 0
            else:
                new_val = val + 1
            orig_code = ast.unparse(node)
            mut_node = ast.Constant(value=new_val)
            mut_code = ast.unparse(mut_node)
            src = _clone_and_apply(tree, _ReplaceByUidTransformer(uid, mut_node))
            if src is not None:
                results.append(
                    ASTMutationResult(
                        line_no=ln,
                        operator_name=self.name,
                        original_code=orig_code,
                        mutated_code=mut_code,
                        mutated_source=src,
                    )
                )
        return results


class ExceptionSwallow(BaseMutationOperator):
    """算子 9 (V1.5 扩展): 吞掉异常分支 (`except E: ...` -> `except E: pass`)。"""

    name = "ExceptionSwallow"
    is_v1_core = False

    def generate(
        self,
        tree: ast.Module,
        target_lines: set[int],
        ignored_uids: set[int],
    ) -> list[ASTMutationResult]:
        results: list[ASTMutationResult] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler):
                continue
            if len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                continue
            uid = _node_uid(node)
            ln = getattr(node, "lineno", 0)
            if uid in ignored_uids or ln not in target_lines:
                continue
            orig_code = ast.unparse(node)
            mut_node = copy.deepcopy(node)
            mut_node.body = [ast.Pass()]
            mut_code = ast.unparse(mut_node)
            src = _clone_and_apply(tree, _ReplaceByUidTransformer(uid, mut_node))
            if src is not None:
                results.append(
                    ASTMutationResult(
                        line_no=ln,
                        operator_name=self.name,
                        original_code=orig_code.splitlines()[0] + " ...",
                        mutated_code=mut_code,
                        mutated_source=src,
                    )
                )
        return results


class MemberBreakSkip(BaseMutationOperator):
    """算子 10 (V1.5 扩展): 循环控制翻转 (`break` <-> `continue`)。"""

    name = "MemberBreakSkip"
    is_v1_core = False

    def generate(
        self,
        tree: ast.Module,
        target_lines: set[int],
        ignored_uids: set[int],
    ) -> list[ASTMutationResult]:
        results: list[ASTMutationResult] = []
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Break, ast.Continue)):
                continue
            uid = _node_uid(node)
            ln = getattr(node, "lineno", 0)
            if uid in ignored_uids or ln not in target_lines:
                continue
            if isinstance(node, ast.Break):
                mut_node: ast.AST = ast.Continue()
                orig_code, mut_code, suffix = "break", "continue", "BreakToContinue"
            else:
                mut_node = ast.Break()
                orig_code, mut_code, suffix = "continue", "break", "ContinueToBreak"
            src = _clone_and_apply(tree, _ReplaceByUidTransformer(uid, mut_node))
            if src is not None:
                results.append(
                    ASTMutationResult(
                        line_no=ln,
                        operator_name=f"{self.name}_{suffix}",
                        original_code=orig_code,
                        mutated_code=mut_code,
                        mutated_source=src,
                    )
                )
        return results


class CollectionMembershipDrop(BaseMutationOperator):
    """算子 11 (V1.5 扩展): 逐个删减 `in`/`not in` 集合/元组字面量元素，精准狙击成员变更。"""

    name = "CollectionMembershipDrop"
    is_v1_core = False

    def generate(
        self,
        tree: ast.Module,
        target_lines: set[int],
        ignored_uids: set[int],
    ) -> list[ASTMutationResult]:
        results: list[ASTMutationResult] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Compare):
                continue
            uid = _node_uid(node)
            ln = getattr(node, "lineno", 0)
            if uid in ignored_uids or ln not in target_lines:
                continue
            orig_code = ast.unparse(node)
            for idx, op in enumerate(node.ops):
                if not isinstance(op, (ast.In, ast.NotIn)):
                    continue
                comp = node.comparators[idx]
                if not isinstance(comp, (ast.Tuple, ast.List, ast.Set)):
                    continue
                if not (2 <= len(comp.elts) <= 8):
                    continue
                if any(isinstance(e, ast.Starred) for e in comp.elts):
                    continue
                for elt_idx in range(len(comp.elts)):
                    mut_node = copy.deepcopy(node)
                    mut_comp = mut_node.comparators[idx]
                    assert isinstance(mut_comp, (ast.Tuple, ast.List, ast.Set))
                    mut_comp.elts = [e for i, e in enumerate(mut_comp.elts) if i != elt_idx]
                    mut_code = ast.unparse(mut_node)
                    src = _clone_and_apply(tree, _ReplaceByUidTransformer(uid, mut_node))
                    if src is not None:
                        results.append(
                            ASTMutationResult(
                                line_no=ln,
                                operator_name=f"{self.name}_DropIdx{elt_idx}",
                                original_code=orig_code,
                                mutated_code=mut_code,
                                mutated_source=src,
                            )
                        )
        return results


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


def prepare_ast_with_uids(source: str) -> ast.Module:
    """Parse Python source into an AST and tag every node with a deterministic UID."""
    tree = ast.parse(source)
    _assign_node_uids(tree)
    return tree


def get_node_uid(node: ast.AST) -> int:
    return _node_uid(node)
