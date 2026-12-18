"""Unit tests for Module 4: 10 AST mutation operators, noise filtering, runner, and FlakyGuard."""

from pathlib import Path

from diffguard.config import DiffGuardConfig
from diffguard.models.mutation import MutantStatus
from diffguard.mutation import (
    ArithmeticSwap,
    BoolOpInvert,
    BoundaryCompareSwap,
    BranchConstantFlip,
    CollectionMembershipDrop,
    EqualitySwap,
    ExceptionSwallow,
    FlakyGuard,
    MemberBreakSkip,
    MutantGenerator,
    MutantRunner,
    NumberOffset,
    ReturnNoneMutator,
    UnaryNotDrop,
)
from diffguard.sandbox import LocalSandboxRunner


def test_all_10_mutation_operators_and_bool_guard() -> None:
    # 1. BoundaryCompareSwap
    gen = MutantGenerator(operators=(BoundaryCompareSwap(),))
    m1, _ = gen.generate_for_source("def f(x):\n    return x > 10\n", "a.py", [2])
    assert any(x.mutant.mutated_code == "x >= 10" for x in m1)

    # 2. EqualitySwap
    gen2 = MutantGenerator(operators=(EqualitySwap(),))
    m2, _ = gen2.generate_for_source("def f(x):\n    return x == 0\n", "a.py", [2])
    assert any(x.mutant.mutated_code == "x != 0" for x in m2)

    # 3. BoolOpInvert
    gen3 = MutantGenerator(operators=(BoolOpInvert(),))
    m3, _ = gen3.generate_for_source("def f(a, b):\n    return a and b\n", "a.py", [2])
    assert any(x.mutant.mutated_code == "a or b" for x in m3)

    # 4. UnaryNotDrop
    gen4 = MutantGenerator(operators=(UnaryNotDrop(),))
    m4, _ = gen4.generate_for_source("def f(a):\n    return not a\n", "a.py", [2])
    assert any(x.mutant.mutated_code == "a" for x in m4)

    # 5. ArithmeticSwap
    gen5 = MutantGenerator(operators=(ArithmeticSwap(),))
    m5, _ = gen5.generate_for_source("def f(a, b):\n    return a + b\n", "a.py", [2])
    assert any(x.mutant.mutated_code == "a - b" for x in m5)

    # 6. BranchConstantFlip
    gen6 = MutantGenerator(operators=(BranchConstantFlip(),))
    m6, _ = gen6.generate_for_source(
        "def f(x):\n    if x:\n        return 1\n    return 2\n", "a.py", [2]
    )
    mut_codes = {x.mutant.mutated_code for x in m6}
    assert {"if True:", "if False:"} <= mut_codes

    # 7. ReturnNoneMutator
    gen7 = MutantGenerator(operators=(ReturnNoneMutator(),))
    m7, _ = gen7.generate_for_source("def f(x):\n    return x + 1\n", "a.py", [2])
    assert any(x.mutant.mutated_code == "return None" for x in m7)

    # 8. NumberOffset (must NOT mutate True/False booleans!)
    gen8 = MutantGenerator(operators=(NumberOffset(),))
    m8, _ = gen8.generate_for_source(
        "def f(flag):\n    x = 0\n    y = True\n    return x\n", "a.py", [2, 3]
    )
    assert len(m8) == 1
    assert m8[0].mutant.original_code == "0"
    assert m8[0].mutant.mutated_code == "1"

    # 9. ExceptionSwallow
    gen9 = MutantGenerator(operators=(ExceptionSwallow(),))
    m9, _ = gen9.generate_for_source(
        "def f():\n    try:\n        return 1\n    except ValueError:\n        raise\n",
        "a.py",
        [4],
    )
    assert any("pass" in x.mutant.mutated_code for x in m9)

    # 10. MemberBreakSkip
    gen10 = MutantGenerator(operators=(MemberBreakSkip(),))
    m10, _ = gen10.generate_for_source("def f(xs):\n    for x in xs:\n        break\n", "a.py", [3])
    assert any(x.mutant.mutated_code == "continue" for x in m10)


def test_equivalent_mutant_noise_filtering() -> None:
    source = '''import logging
logger = logging.getLogger(__name__)

def greet(x: int) -> int:
    """Docstring with 1 + 1 should be ignored."""
    logger.info("count=%s", 1 + 1)
    print(10 > 5)
    return x + 1

def __repr__() -> str:
    return "x"
'''
    gen = MutantGenerator(include_v15=True)
    mutants, skipped = gen.generate_for_source(source, "src/g.py", list(range(1, 12)))
    assert skipped > 0
    # Only line 8 (`return x + 1`) should produce mutants; lines 4,5,6,7,10,11 filtered out
    assert all(m.mutant.line_no == 8 for m in mutants)


def test_mutant_runner_distinguishes_killed_and_survived(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    src_file = tmp_path / "src" / "adult.py"
    src_code = "def is_adult(age: int) -> bool:\n    return age >= 18\n"
    src_file.write_text(src_code, encoding="utf-8")
    # Weak test: checks 25, misses boundary 18!
    (tmp_path / "tests" / "test_adult.py").write_text(
        "from src.adult import is_adult\ndef test_adult_25():\n    assert is_adult(25) is True\n",
        encoding="utf-8",
    )

    gen = MutantGenerator(operators=(BoundaryCompareSwap(), ReturnNoneMutator()))
    mutants, _ = gen.generate_for_source(src_code, "src/adult.py", [2])
    assert len(mutants) == 2

    cfg = DiffGuardConfig(sandbox_mode="local", mutation_workers=2)
    runner = MutantRunner(cfg)
    with LocalSandboxRunner(tmp_path, cfg) as sandbox:
        summary = runner.run(mutants, sandbox)

    # ReturnNoneMutator is KILLED, BoundaryCompareSwap (>= -> >) SURVIVED!
    assert summary.killed == 1
    assert summary.survived == 1
    assert summary.mutation_score == 0.5
    assert summary.survived_mutants[0].operator_name == "BoundaryCompareSwap_GtEToGt"
    assert MutantStatus.SURVIVED == summary.survived_mutants[0].status


def test_flaky_guard_catches_order_dependent_test(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    flaky_code = """SHARED = []

def test_first_populates():
    SHARED.append(42)
    assert len(SHARED) >= 1

def test_second_assumes_first_ran_before():
    assert 42 in SHARED
"""
    deterministic_code = """def test_a():
    assert 1 + 1 == 2

def test_b():
    assert 2 + 2 == 4
"""
    cfg = DiffGuardConfig(sandbox_mode="local", flaky_rounds=3, flaky_seeds=[1, 2, 3])
    guard = FlakyGuard(cfg)

    with LocalSandboxRunner(tmp_path, cfg) as sandbox:
        res_flaky = guard.verify("tests/test_flaky.py", flaky_code, sandbox)
        res_ok = guard.verify("tests/test_ok.py", deterministic_code, sandbox)

    assert res_flaky.passed is False
    assert res_flaky.failed_seed is not None
    assert res_ok.passed is True
    assert res_ok.rounds_run == 3


def test_mutant_runner_ignores_pytest_collection_usage_exit_codes() -> None:
    """Regression test: pytest exit code 4/5 (usage/no tests ran) must NOT mark mutant KILLED."""
    from unittest.mock import MagicMock

    from diffguard.models.execution import SandboxResult
    from diffguard.sandbox.runner import SandboxExecutionOutput

    gen = MutantGenerator(operators=(BoundaryCompareSwap(),))
    mutants, _ = gen.generate_for_source("def f(x):\n    return x > 1\n", "src/a.py", [2])
    assert len(mutants) == 1

    fake_sandbox = MagicMock()
    fake_sandbox.run_pytest.return_value = SandboxExecutionOutput(
        result=SandboxResult(exit_code=4, duration_ms=10),
        raw_failures=[],
    )
    summary = MutantRunner(DiffGuardConfig()).run(mutants, fake_sandbox)
    assert summary.killed == 0
    assert summary.survived == 0
    assert summary.no_coverage == 1


def test_unreachable_orelse_skips_branch_flip_to_true_without_comments() -> None:
    gen = MutantGenerator(operators=(BranchConstantFlip(),))
    unreachable_cases = [
        "def f(x):\n    if x == 'a':\n        return 1\n    else:\n        assert False\n",
        "def f(x):\n    if x == 'a':\n        return 1\n    else:\n        assert_never(x)\n",
        (
            "def f(x):\n    if x == 'a':\n        return 1\n"
            "    else:\n        raise AssertionError('bad')\n"
        ),
        (
            "def f(x):\n    if x == 'a':\n        return 1\n"
            "    else:\n        raise NotImplementedError\n"
        ),
    ]
    for src in unreachable_cases:
        muts, _ = gen.generate_for_source(src, "src/m.py", [2])
        ops = {m.mutant.operator_name for m in muts}
        assert "BranchConstantFlip_ToTrue" not in ops
        assert "BranchConstantFlip_ToFalse" in ops

    # Normal defensive `else: raise ValueError(...)` must NOT be skipped blindly
    value_err_src = (
        "def f(x):\n    if x == 'a':\n        return 1\n"
        "    else:\n        raise ValueError('bad')\n"
    )
    muts_val, _ = gen.generate_for_source(value_err_src, "src/m.py", [2])
    ops_val = {m.mutant.operator_name for m in muts_val}
    assert {"BranchConstantFlip_ToTrue", "BranchConstantFlip_ToFalse"} <= ops_val


def test_collection_membership_drop_operator() -> None:
    gen = MutantGenerator(operators=(CollectionMembershipDrop(),))
    src = (
        "def check(s, tag):\n"
        "    ok = s in ('socks5', 'socks5h')\n"
        "    bad = tag not in {'a', 'b'}\n"
        "    single = s in ('only',)\n"
        "    return ok and not bad and single\n"
    )
    muts, _ = gen.generate_for_source(src, "src/net.py", [2, 3, 4])
    mut_codes = {m.mutant.mutated_code for m in muts}
    assert "s in ('socks5',)" in mut_codes
    assert "s in ('socks5h',)" in mut_codes
    assert any("tag not in {'b'}" == c or "tag not in {'a'}" == c for c in mut_codes)
    # 1-element tuple on line 4 must generate 0 mutants
    assert all(m.mutant.line_no != 4 for m in muts)
