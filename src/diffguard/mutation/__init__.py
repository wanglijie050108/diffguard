"""Module 4: Diff-level incremental AST mutation engine and anti-flaky guard."""

from diffguard.mutation.flaky_guard import FlakyCheckResult, FlakyGuard
from diffguard.mutation.generator import (
    GeneratedMutant,
    MutantGenerator,
    build_kill_hint,
    select_stratified_mutants,
)
from diffguard.mutation.operators import (
    ALL_OPERATORS,
    V1_CORE_OPERATORS,
    V15_EXTENDED_OPERATORS,
    ArithmeticSwap,
    BaseMutationOperator,
    BoolOpInvert,
    BoundaryCompareSwap,
    BranchConstantFlip,
    CollectionElementDrop,
    CollectionMembershipDrop,
    EqualitySwap,
    ExceptionSwallow,
    MemberBreakSkip,
    NumberOffset,
    ReturnNoneMutator,
    UnaryNotDrop,
    apply_byte_patch,
    parse_python_cst,
)
from diffguard.mutation.runner import MutantRunner, classify_mutant_outcome

__all__ = [
    "ALL_OPERATORS",
    "ArithmeticSwap",
    "BaseMutationOperator",
    "BoolOpInvert",
    "BoundaryCompareSwap",
    "BranchConstantFlip",
    "CollectionElementDrop",
    "CollectionMembershipDrop",
    "EqualitySwap",
    "ExceptionSwallow",
    "FlakyCheckResult",
    "FlakyGuard",
    "GeneratedMutant",
    "MemberBreakSkip",
    "MutantGenerator",
    "MutantRunner",
    "NumberOffset",
    "ReturnNoneMutator",
    "UnaryNotDrop",
    "V15_EXTENDED_OPERATORS",
    "V1_CORE_OPERATORS",
    "apply_byte_patch",
    "build_kill_hint",
    "classify_mutant_outcome",
    "parse_python_cst",
    "select_stratified_mutants",
]
