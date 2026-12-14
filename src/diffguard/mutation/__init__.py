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
    CollectionMembershipDrop,
    EqualitySwap,
    ExceptionSwallow,
    MemberBreakSkip,
    NumberOffset,
    ReturnNoneMutator,
    UnaryNotDrop,
)
from diffguard.mutation.runner import MutantRunner

__all__ = [
    "ALL_OPERATORS",
    "ArithmeticSwap",
    "BaseMutationOperator",
    "BoolOpInvert",
    "BoundaryCompareSwap",
    "BranchConstantFlip",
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
    "build_kill_hint",
    "select_stratified_mutants",
]
