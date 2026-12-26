"""Direct in-process unit tests for `hot_worker.py` and `_kernel_shared.py` helpers."""

from __future__ import annotations

import types

import pytest

from diffguard import _kernel_shared as ks
from diffguard import hot_worker as hw


def test_is_absent_symbol_or_sig_error_variants() -> None:
    ok, msg = ks.is_absent_symbol_or_sig_error(
        "ModuleNotFoundError", "No module named 'pkg.fresh'", set(), set(), {"fresh"}
    )
    assert ok and "fresh" in msg

    ok, msg = ks.is_absent_symbol_or_sig_error(
        "ImportError", "cannot import name 'new_fn' from 'pkg.m'", {"new_fn"}, set()
    )
    assert ok and ks.extract_backtick_name(msg) == "new_fn"

    ok, _ = ks.is_absent_symbol_or_sig_error(
        "AttributeError", "'Obj' has no attribute 'message'", {"message"}, set()
    )
    assert ok

    ok, _ = ks.is_absent_symbol_or_sig_error(
        "NameError", "name 'brand_new' is not defined", {"brand_new"}, set()
    )
    assert ok

    ok, _ = ks.is_absent_symbol_or_sig_error(
        "TypeError", "f() got an unexpected keyword argument 'flag'", set(), {"flag"}
    )
    assert ok

    ok, _ = ks.is_absent_symbol_or_sig_error("AssertionError", "1 != 2", {"new_fn"}, {"flag"})
    assert not ok


def test_test_has_assertion_cases() -> None:
    src = (
        "import pytest\n\n"
        "def test_empty() -> None:\n    x = 1\n    _ = x\n\n"
        "def test_assert() -> None:\n    assert 1 == 1\n\n"
        "def test_raises() -> None:\n    with pytest.raises(ValueError):\n        int('x')\n"
    )
    assert ks.test_has_assertion(src, "test_empty") == (False, 0)
    assert ks.test_has_assertion(src, "test_assert") == (True, 1)
    assert ks.test_has_assertion(src, "test_raises") == (True, 1)
    assert ks.test_has_assertion("def broken(:\n", "test_x") == (True, 0)


def test_generate_tier1_mutants_and_round_robin() -> None:
    src = (
        "def check(x: int, flag: bool) -> bool:\n"
        "    if x > 0 and not flag:\n"
        "        return True\n"
        "    return False\n"
    )
    muts = hw._generate_tier1_mutants(src, None, "check", "m.py", [2, 3], max_mutants=6)
    ops = {m[2] for m in muts}
    assert "Compare_GtToGtE" in ops
    assert "BoolOp_AndToOr" in ops or "UnaryNotDrop" in ops
    assert "ReturnNone" in ops or "BranchToTrue" in ops

    selected = ks.select_round_robin_mutants(
        [
            (False, "a_new.py", ["n1", "n2", "n3"]),
            (True, "z_mod.py", ["m1", "m2"]),
        ],
        max_mutants=3,
    )
    assert selected == ["m1", "n1", "m2"]


def test_evaluate_old_failures_and_exc_helpers() -> None:
    catch, reason = ks.evaluate_old_failures(
        [
            {"phase": "call", "exc": "NameError", "msg": "name 'added' is not defined"},
            {"phase": "call", "exc": "AssertionError", "msg": "1 != 2"},
        ],
        {"added"},
        set(),
        set(),
    )
    assert catch is True and reason == ""

    catch, reason = ks.evaluate_old_failures(
        [{"phase": "setup", "exc": "KeyError", "msg": "'k'"}], set(), set(), set()
    )
    assert not catch and "NON_CALL_PHASE_FAIL:setup:KeyError" == reason

    # Exercise _extract_exc_details & _parse_collection_error
    try:
        raise ValueError("boom line")
    except ValueError:
        import sys

        info = pytest.ExceptionInfo.from_current()
        del sys
        details = hw._extract_exc_details(info, None)
        assert "boom line" in details["msg"] and details["loc"]

    fake_report = types.SimpleNamespace(
        nodeid="tests/test_x.py",
        longrepr="tests/test_x.py:3: in <module>\nE   ImportError: cannot import name 'foo'\n",
    )
    ce = hw._parse_collection_error(fake_report)  # type: ignore[arg-type]
    assert ce["exc"] == "ImportError" and "foo" in ce["msg"]
