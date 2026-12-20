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

    # 5. ArithmeticSwap (numeric context guard: `a + 1` mutates, untyped `a + b` skipped)
    gen5 = MutantGenerator(operators=(ArithmeticSwap(),))
    m5_num, _ = gen5.generate_for_source("def f(a):\n    return a + 1\n", "a.py", [2])
    assert any(x.mutant.mutated_code == "a - 1" for x in m5_num)
    m5_dyn, _ = gen5.generate_for_source("def f(a, b):\n    return a + b\n", "a.py", [2])
    assert m5_dyn == []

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
    assert summary.invalid == 1

    fake_sandbox.run_pytest.return_value = SandboxExecutionOutput(
        result=SandboxResult(exit_code=5, duration_ms=10),
        raw_failures=[],
    )
    summary_no_tests = MutantRunner(DiffGuardConfig()).run(mutants, fake_sandbox)
    assert summary_no_tests.killed == 0
    assert summary_no_tests.survived == 0
    assert summary_no_tests.no_tests == 1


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


def test_byte_offset_zero_line_drift_and_multiline_preservation() -> None:
    src = (
        "# header comment\n"
        "\n"
        "def evaluate(a: int, b: bool) -> int:\n"
        "    # keep this comment intact\n"
        "    if (\n"
        "        a >= 10\n"
        "        and b\n"
        "    ):\n"
        "        return (\n"
        "            a + 1\n"
        "        )\n"
        "    elif (\n"
        "        not b\n"
        "        and a == 0\n"
        "    ):\n"
        "        return 0\n"
        "    try:\n"
        "        return a + 2\n"
        "    except ValueError:\n"
        "        x = 1\n"
        "        return x\n"
    )
    gen = MutantGenerator(include_v15=True)
    mutants, _ = gen.generate_for_source(src, "src/eval.py", list(range(1, 22)))
    assert mutants
    orig_nl = src.count("\n")
    for gm in mutants:
        assert gm.mutated_source.count("\n") == orig_nl, gm.mutant.operator_name
        assert "# header comment" in gm.mutated_source
        assert "# keep this comment intact" in gm.mutated_source
        assert gm.mutant.end_line is not None and gm.mutant.end_line >= gm.mutant.line_no
        compile(gm.mutated_source, "<test>", "exec")
    assert any(
        gm.mutant.operator_name.startswith("BranchConstantFlip")
        and gm.mutant.original_code.startswith("elif ")
        for gm in mutants
    )


def test_collection_drop_safety_numeric_guard_and_noise_pruning() -> None:
    # Syntax safety for CollectionMembershipDrop
    src_col = (
        "def check(x, xs):\n"
        "    a = x in (1, 2)\n"
        "    b = x in {1}\n"
        "    c = x in [1, *xs]\n"
        "    d = x in [1]\n"
        "    return a or b or c or d\n"
    )
    muts_col, _ = MutantGenerator(operators=(CollectionMembershipDrop(),)).generate_for_source(
        src_col, "src/c.py", [2, 3, 4, 5]
    )
    by_line = {}
    for gm in muts_col:
        by_line.setdefault(gm.mutant.line_no, []).append(gm.mutant.mutated_code)
    assert by_line[2] == ["x in (2,)", "x in (1,)"]
    assert 3 not in by_line  # 1-element set skipped (never `{}` dict)
    assert 4 not in by_line  # *starred skipped
    assert by_line[5] == ["x in []"]

    # ArithmeticSwap skips non-numeric `+`
    src_add = (
        "def add_cases(a, b):\n"
        "    s = 'a' + 'b'\n"
        "    l = [1] + [2]\n"
        "    d = a + b\n"
        "    n = a + 1\n"
        "    return s, l, d, n\n"
    )
    muts_add, _ = MutantGenerator(operators=(ArithmeticSwap(),)).generate_for_source(
        src_add, "src/a.py", [2, 3, 4, 5]
    )
    assert [m.mutant.line_no for m in muts_add] == [5]

    # Pure-syntax noise pruning & NumberOffset dedup/tuning constants
    src_noise = (
        "from typing import TYPE_CHECKING\n"
        "import warnings\n"
        "TIMEOUT_SEC = 5\n"
        "def __format__(self, spec: str) -> str:\n"
        "    return str(self)\n"
        "def f(x: int) -> int:\n"
        "    assert x > 0\n"
        "    warnings.warn('hi')\n"
        "    if TYPE_CHECKING:\n"
        "        return 1\n"
        "    if x > 0:\n"
        "        return x + 2\n"
        "    return 9\n"
    )
    muts_noise, _ = MutantGenerator(include_v15=True).generate_for_source(
        src_noise, "src/n.py", list(range(1, 14))
    )
    noise_lines = {m.mutant.line_no for m in muts_noise}
    assert 3 not in noise_lines  # TIMEOUT_SEC
    assert 5 not in noise_lines  # __format__
    assert 7 not in noise_lines  # assert
    assert 8 not in noise_lines  # warnings.warn
    assert 9 not in noise_lines and 10 not in noise_lines  # TYPE_CHECKING
    # Line 11 `x > 0` must NOT emit NumberOffset for `0` (deduped with BoundaryCompareSwap)
    line11_ops = [m.mutant.operator_name for m in muts_noise if m.mutant.line_no == 11]
    assert "NumberOffset" not in line11_ops
    assert any(op.startswith("BoundaryCompareSwap") for op in line11_ops)


def test_stratified_sampling_max_per_line_and_priority_tiers() -> None:
    from diffguard.mutation import select_stratified_mutants

    src = "def f(a, b):\n    if a >= 1 and a + 2 > 0:\n        return a + 3\n    return 0\n"
    muts, _ = MutantGenerator(include_v15=True).generate_for_source(src, "src/s.py", [2, 3])
    picked = select_stratified_mutants(muts, max_mutants=6, max_per_line=2)
    counts: dict[int, int] = {}
    for gm in picked:
        counts[gm.mutant.line_no] = counts.get(gm.mutant.line_no, 0) + 1
    assert all(c <= 2 for c in counts.values())
    line2_ops = [gm.mutant.operator_name for gm in picked if gm.mutant.line_no == 2]
    assert all(not op.startswith(("ArithmeticSwap", "NumberOffset")) for op in line2_ops)


def test_seven_level_verdict_precedence_honest_score_and_top15_routing() -> None:
    from unittest.mock import MagicMock

    from diffguard.models.execution import SandboxResult
    from diffguard.mutation import classify_mutant_outcome
    from diffguard.sandbox.runner import SandboxExecutionOutput

    # Precedence: UNSAFE_LOCAL > TIMEOUT > INVALID > NO_TESTS > HOOK_MISSED > KILLED > SURVIVED
    assert (
        classify_mutant_outcome(
            1, timed_out=True, audit_violations=[{"event": "open"}], hook_hit=False
        )
        == MutantStatus.UNSAFE_LOCAL
    )
    assert classify_mutant_outcome(1, timed_out=True, hook_hit=False) == MutantStatus.TIMEOUT
    for bad_rc in (2, 3, 4, 99):
        assert classify_mutant_outcome(bad_rc, hook_hit=False) == MutantStatus.INVALID
    assert classify_mutant_outcome(5, hook_hit=False) == MutantStatus.NO_TESTS
    assert (
        classify_mutant_outcome(0, hook_hit=False, has_file_override=True)
        == MutantStatus.HOOK_MISSED
    )
    assert classify_mutant_outcome(1, hook_hit=True) == MutantStatus.KILLED
    assert classify_mutant_outcome(0, hook_hit=True) == MutantStatus.SURVIVED

    # Honest score excludes TIMEOUT/INVALID/NO_TESTS/UNSAFE_LOCAL/HOOK_MISSED from denominator
    src = "\n".join(
        [
            "def f(a, b, c, d, e, g, h):",
            "    return (a > 1) and (b > 2) and (c > 3) and (d > 4)"
            " and (e > 5) and (g > 6) and (h > 7)",
        ]
    )
    muts, _ = MutantGenerator(operators=(BoundaryCompareSwap(),)).generate_for_source(
        src, "src/m.py", [2]
    )
    assert len(muts) == 7
    outcomes = [
        SandboxExecutionOutput(
            result=SandboxResult(exit_code=0, duration_ms=1),
            audit_violations=[{"event": "open"}],
        ),
        SandboxExecutionOutput(result=SandboxResult(exit_code=124, timed_out=True, duration_ms=1)),
        SandboxExecutionOutput(result=SandboxResult(exit_code=2, duration_ms=1)),
        SandboxExecutionOutput(result=SandboxResult(exit_code=5, duration_ms=1)),
        SandboxExecutionOutput(
            result=SandboxResult(exit_code=0, duration_ms=1),
            hook_hit=False,
        ),
        SandboxExecutionOutput(result=SandboxResult(exit_code=1, failed_count=1, duration_ms=1)),
        SandboxExecutionOutput(result=SandboxResult(exit_code=0, passed_count=1, duration_ms=1)),
    ]
    fake_sb = MagicMock()
    fake_sb.is_local = False
    fake_sb.run_pytest.side_effect = outcomes
    # Provide 20 tests including 2 slow (>3000ms) tests to verify top-15 + slow filter
    routed_tests = [f"tests/test_other.py::test_{i}" for i in range(18)] + [
        "tests/test_m.py::test_slow",
        "tests/test_m.py::test_fast",
    ]
    durations = {"tests/test_m.py::test_slow": 5000, "tests/test_m.py::test_fast": 5}
    summary = MutantRunner(DiffGuardConfig(mutation_workers=1)).run(
        muts,
        fake_sb,
        line_to_tests_by_file={"src/m.py": {2: routed_tests}},
        test_durations_ms=durations,
    )
    assert summary.unsafe_local == 1
    assert summary.timeout_count == 1
    assert summary.timeout_killed == 0
    assert summary.invalid == 1
    assert summary.no_tests == 1
    assert summary.hook_missed == 1
    assert summary.killed == 1
    assert summary.survived == 1
    assert summary.covered_mutation_score == 0.5
    assert summary.mutation_score == 0.5
    called_targets = fake_sb.run_pytest.call_args_list[0].kwargs["tests"]
    assert len(called_targets) == 15
    assert called_targets[0] == "tests/test_m.py::test_fast"
    assert "tests/test_m.py::test_slow" not in called_targets


def test_collection_error_with_exit_code_1_is_invalid_not_killed() -> None:
    from unittest.mock import MagicMock

    from diffguard.models.execution import SandboxResult
    from diffguard.mutation.runner import classify_mutant_outcome
    from diffguard.sandbox.runner import SandboxExecutionOutput

    assert classify_mutant_outcome(1, collection_error=True) == MutantStatus.INVALID
    assert classify_mutant_outcome(1, collection_error=False) == MutantStatus.KILLED

    gen = MutantGenerator(operators=(BoundaryCompareSwap(),))
    muts, _ = gen.generate_for_source("def f(x: int) -> bool:\n    return x > 1\n", "src/m.py", [2])
    assert len(muts) >= 1

    # Simulated pytest -x stopping on ModuleNotFoundError with exit_code=1
    coll_err_out = SandboxExecutionOutput(
        result=SandboxResult(
            exit_code=1,
            passed_count=0,
            failed_count=1,
            duration_ms=10,
            stdout_tail=(
                "ERROR tests/property/test_markers_prepared_environment.py\n"
                "stopping after 1 failures"
            ),
        ),
        raw_failures=[
            {
                "test_name": "tests.property.test_markers_prepared_environment",
                "message": "collection failure",
                "traceback": "ModuleNotFoundError: No module named 'hypothesis'",
            }
        ],
    )
    fake_sb = MagicMock()
    fake_sb.is_local = False
    fake_sb.run_pytest.return_value = coll_err_out
    summary_inv = MutantRunner(DiffGuardConfig(mutation_workers=1)).run(muts[:1], fake_sb)
    assert summary_inv.invalid == 1
    assert summary_inv.killed == 0
    assert summary_inv.mutation_score is None

    # Real single-test assertion failure with exit_code=1 and passed_count=0 remains KILLED
    real_kill_out = SandboxExecutionOutput(
        result=SandboxResult(
            exit_code=1,
            passed_count=0,
            failed_count=1,
            duration_ms=10,
            stdout_tail="FAILED tests/test_m.py::test_boundary",
        ),
        raw_failures=[
            {
                "test_name": "tests.test_m::test_boundary",
                "message": "AssertionError: assert True is False",
                "traceback": "assert f(1) is False",
            }
        ],
    )
    fake_sb.run_pytest.return_value = real_kill_out
    summary_kill = MutantRunner(DiffGuardConfig(mutation_workers=1)).run(muts[:1], fake_sb)
    assert summary_kill.killed == 1
    assert summary_kill.invalid == 0
    assert summary_kill.mutation_score == 1.0
