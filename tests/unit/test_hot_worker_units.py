"""Direct in-process unit tests for `hot_worker.py` and `_kernel_shared.py` helpers."""

from __future__ import annotations

import types

import pytest

from diffguard import _kernel_shared as ks
from diffguard import hot_worker as hw
from diffguard.verify_dsl import format_delta_dsl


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


def test_hot_worker_exception_group_expands_sub_exceptions() -> None:
    try:
        raise ExceptionGroup(
            "invalid metadata",
            [ValueError("bad version"), KeyError("missing name")],
        )
    except ExceptionGroup:
        info = pytest.ExceptionInfo.from_current()
        details = hw._extract_exc_details(info, None)
    assert "ValueError: bad version" in details["msg"]
    assert "KeyError" in details["msg"]

    # Smart AssertionError preview keeps RHS when LHS is long (>360 chars)
    long_lhs = "1 + " * 100 + "1"
    try:
        raise AssertionError(f"{long_lhs} in 'actual short output'")
    except AssertionError:
        info_a = pytest.ExceptionInfo.from_current()
        det_a = hw._extract_exc_details(info_a, None)
    assert "actual short output" in det_a["msg"]
    assert "..." in det_a["msg"]

    # __cause__ expansion
    try:
        try:
            raise KeyError("inner_key")
        except KeyError as inner:
            raise RuntimeError("outer failure") from inner
    except RuntimeError:
        info_c = pytest.ExceptionInfo.from_current()
        det_c = hw._extract_exc_details(info_c, None)
    assert "caused by KeyError" in det_c["msg"]


def test_dont_read_from_input_blocks_stdin() -> None:
    guard = hw._DontReadFromInput()
    assert guard.isatty() is False
    with pytest.raises(OSError, match="stdin"):
        guard.readline()
    with pytest.raises(OSError, match="stdin"):
        guard.read()
    with pytest.raises(OSError, match="stdin"):
        iter(guard)


def test_executable_lines_skips_comments_and_docstrings() -> None:
    src = (
        '"""Module doc."""\n\n'
        "def fn(x: int) -> int:\n"
        '    """Function doc\n'
        "    line 2.\n"
        '    """\n'
        "    # comment line\n"
        "    y = (\n"
        "        x + 1\n"
        "    )\n"
        "    return y\n"
    )
    lns = hw._executable_lines(src)
    assert 1 not in lns  # module docstring
    assert 4 not in lns and 5 not in lns and 6 not in lns  # function docstring
    assert 7 not in lns  # comment
    assert 10 not in lns  # closing paren
    assert 8 in lns and 11 in lns


def test_extract_locals_hint_filters_pytest_rewriter_vars() -> None:
    fake_frame = types.SimpleNamespace(
        f_code=types.SimpleNamespace(co_filename="tests/test_sample.py"),
        f_locals={
            "@py_assert0": "junk",
            "@py_format6": "junk_fmt",
            "_private": "skip",
            "actual": "real_val",
        },
    )
    fake_tb = types.SimpleNamespace(tb_frame=fake_frame, tb_next=None)
    fake_info = types.SimpleNamespace(typename="AssertionError", tb=fake_tb)
    hint = hw._extract_locals_hint(fake_info, "assert actual == 'other'", None)  # type: ignore[arg-type]
    assert "@py_assert0" not in hint
    assert "@py_format6" not in hint
    assert "_private" not in hint
    assert "actual='real_val'" in hint


def test_executable_lines_excludes_module_constants_and_class_attrs() -> None:
    src = (
        "import re\n"
        'PATTERN = re.compile(\n    r"abc",\n    re.IGNORECASE,\n)\n\n'
        "class Holder:\n"
        "    VALUE = 42\n"
        "    def compute(self, x: int) -> int:\n"
        '        """Method doc."""\n'
        "        if x > 0:\n"
        "            return x + 1\n"
        "        return 0\n"
    )
    lns = hw._executable_lines(src)
    assert 1 not in lns  # module import
    assert 2 not in lns and 3 not in lns and 4 not in lns  # module constant
    assert 7 not in lns and 8 not in lns  # class header and class attr
    assert 9 not in lns and 10 not in lns  # def header and docstring
    assert 11 in lns and 12 in lns and 13 in lns


def test_is_internal_frame_preserves_repo_named_pluggy(tmp_path: object) -> None:
    from pathlib import Path

    repo = Path(str(tmp_path)) / "pluggy"
    repo_test = repo / "testing" / "test_pluginmanager.py"
    repo_test.parent.mkdir(parents=True)
    repo_test.write_text("", encoding="utf-8")
    assert hw._is_internal_frame(str(repo_test), repo.resolve()) is False
    ext_pluggy = "/venv/lib/python3.12/site-packages/pluggy/_manager.py"
    assert hw._is_internal_frame(ext_pluggy, repo.resolve()) is True
    assert hw._is_internal_frame("/venv/site-packages/_pytest/runner.py", repo.resolve()) is True


def test_format_exc_message_preserves_did_you_mean() -> None:
    class Sample:
        _prereleases = True

    try:
        _ = Sample().prereleases  # type: ignore[attr-defined]
    except AttributeError:
        info = pytest.ExceptionInfo.from_current()
        details = hw._extract_exc_details(info, None)
    assert "Did you mean: '_prereleases'?" in details["msg"]


def test_format_delta_dsl_empty_exc_msg_omits_baseline_failed() -> None:
    from diffguard.verify_dsl import format_delta_dsl

    dsl = format_delta_dsl(
        {
            "verdict": "FAIL",
            "scope": "FAST_ADDED_NODEIDS(1)",
            "elapsed_ms": 12.0,
            "reason": "BASELINE_FAILED",
            "nodeid": "tests/test_a.py::test_x",
            "exc": "AssertionError",
            "msg": "",
        }
    )
    assert "AssertionError" in dsl
    assert "BASELINE_FAILED" not in dsl


def test_analyze_diff_guards_multiline_and_enclosing_guard() -> None:
    src = (
        "def process(items: list[int], mode: str) -> int:\n"
        "    if (\n"
        "        mode == 'special'\n"
        "        and len(items) > 0\n"
        "    ):\n"
        "        total = sum(\n"
        "            x for x in items if x > 0\n"
        "        )\n"
        "        return total\n"
        "    return 0\n"
    )
    mapped, guard_map, stmt_snips = hw._analyze_diff_guards(src, {7})
    assert 6 in mapped
    assert 6 in guard_map
    g_ln, g_end, g_snip, g_ids = guard_map[6]
    assert g_ln == 2
    assert g_end == 5
    assert "mode == 'special'" in g_snip
    assert "len(items) > 0" in g_snip
    assert "mode" in g_ids and "items" in g_ids
    assert "sum(" in stmt_snips[6]

    # Multi-line if header continuation line maps to head line with full snippet (not "(if ()")
    mapped_if, _gm_if, snips_if = hw._analyze_diff_guards(src, {3})
    assert 2 in mapped_if
    assert "mode == 'special'" in snips_if[2]


def test_find_stringio_buffers_finds_self_file_and_console_file() -> None:
    import io

    direct = io.StringIO()
    nested = io.StringIO()
    console_obj = types.SimpleNamespace(file=nested)
    self_obj = types.SimpleNamespace(file=direct, console=console_obj)
    bufs = hw._find_stringio_buffers((self_obj,), {})
    found_ids = {id(b) for _lbl, b in bufs}
    assert id(direct) in found_ids
    assert id(nested) in found_ids


def test_extract_exc_details_prefers_test_frame_over_callers_and_mock(tmp_path: object) -> None:
    import traceback
    from pathlib import Path

    repo = (Path(str(tmp_path)) / "pluggy").resolve()
    test_fr = traceback.FrameSummary(
        str(repo / "tests" / "test_sample.py"), 42, "test_it", line="assert x == 1"
    )
    caller_fr = traceback.FrameSummary(
        str(repo / "src" / "pluggy" / "_callers.py"),
        126,
        "_multicall",
        line="res = hook_impl.function(*args)",
    )
    orig_extract = traceback.extract_tb
    traceback.extract_tb = lambda _tb: traceback.StackSummary.from_list([test_fr, caller_fr])  # type: ignore[assignment]
    try:
        fake_info = types.SimpleNamespace(
            value=AssertionError("bad"),
            typename="AssertionError",
            tb=None,
        )
        details = hw._extract_exc_details(fake_info, repo)  # type: ignore[arg-type]
    finally:
        traceback.extract_tb = orig_extract
    assert details["loc"].endswith("test_sample.py:42")
    assert details["stmt"] == "assert x == 1"
    assert "_callers.py:126" in details["tb"]


def test_locals_exc_types_includes_failed() -> None:
    assert "Failed" in hw._LOCALS_EXC_TYPES


def test_format_delta_dsl_emits_guard_on_fail_and_weak_oracle() -> None:
    from diffguard.verify_dsl import format_delta_dsl

    dsl_fail = format_delta_dsl(
        {
            "verdict": "FAIL",
            "scope": "FAST_ADDED_NODEIDS(1)",
            "elapsed_ms": 15.0,
            "nodeid": "tests/test_x.py::test_a",
            "exc": "AssertionError",
            "msg": "1 != 2",
            "guard_trace": "pkg/m.py:10 (if flag:) [flag=False]",
        }
    )
    assert "guard=pkg/m.py:10 (if flag:) [flag=False]" in dsl_fail

    dsl_weak = format_delta_dsl(
        {
            "verdict": "WEAK_ORACLE",
            "scope": "FAST_ADDED_NODEIDS(1)",
            "elapsed_ms": 20.0,
            "reason": "NEW=PASS & OLD=PASS",
            "guard_trace": "pkg/m.py:10 (if mode == 's':) [mode='n']",
        }
    )
    assert "guard=pkg/m.py:10 (if mode == 's':) [mode='n']" in dsl_weak


def test_repair_context_nameerror_self_and_pytest_hints(tmp_path: object) -> None:
    from pathlib import Path

    from diffguard.repair_context import build_repair_context

    repo = Path(str(tmp_path)).resolve()
    (repo / "src").mkdir()
    hint_self = build_repair_context(
        repo,
        changed_src_files=[],
        exc="NameError",
        msg="name 'self' is not defined",
    )
    assert "HINT: top-level pytest function has no 'self'" in hint_self

    hint_pt = build_repair_context(
        repo,
        changed_src_files=[],
        exc="NameError",
        msg="name 'pytest' is not defined",
    )
    assert "IMPORT_HINT: import pytest" in hint_pt


def test_tier_a_missing_owner_attr_does_not_raise_keyerror(tmp_path: object) -> None:
    import subprocess
    import sys
    from pathlib import Path

    repo = Path(str(tmp_path)).resolve()
    pkg = repo / "pkg"
    pkg.mkdir()
    (repo / "tests").mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "stats.py").write_text(
        "def _calc_old(x: int) -> int:\n    return x + 1\n\n"
        "def run(x: int) -> int:\n    return _calc_old(x)\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_stats.py").write_text(
        "from pkg.stats import run\n\ndef test_ok() -> None:\n    assert run(1) == 2\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@dg.local"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "DG"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=repo, check=True)
    (pkg / "stats.py").write_text(
        "def _calc_old(x: int) -> int:\n    return x + 2\n\n"
        "def run(x: int) -> int:\n    return _calc_old(x)\n",
        encoding="utf-8",
    )
    sess = hw.HotPytestSession(str(repo), str(repo / ".dg_cache"), [], [])
    # Passing a non-existent Tier-A function name must not crash with KeyError
    res = sess.verify(
        {
            "test_file": "tests/test_stats.py",
            "nodeids": ["tests/test_stats.py::test_ok"],
            "patches": [
                {
                    "src_file": "pkg/stats.py",
                    "tier": "A",
                    "old_src": "def _calc_missing(x: int) -> int:\n    return x\n",
                    "new_src": "def _calc_missing(x: int) -> int:\n    return x + 1\n",
                    "funcs": [{"cls": None, "name": "_calc_missing"}],
                    "changed_lines": [2],
                }
            ],
            "check_head": True,
        }
    )
    assert res["verdict"] in ("FAIL", "WEAK_ORACLE", "WARN", "PASS")
    assert sys.executable


def test_format_exc_message_preserves_multiline_assertion_diff() -> None:
    exc = AssertionError("assert ' (DEPRECATED)' not in 'Usage:\\n  (DEPRECATED)'\n  - a\n  + b")
    msg = hw._format_exc_message(exc, "AssertionError")
    assert "\n" in msg
    assert "  - a" in msg
    assert "  + b" in msg


def test_extract_locals_prefers_failing_frame_for_non_assertion() -> None:
    test_fr = types.SimpleNamespace(
        f_code=types.SimpleNamespace(co_filename="tests/test_x.py"),
        f_locals={"pm": "manager_obj"},
    )
    src_fr = types.SimpleNamespace(
        f_code=types.SimpleNamespace(co_filename="src/pkg/core.py"),
        f_locals={"hook_impl_opts": {"tryfirst": True}},
    )
    tb = types.SimpleNamespace(
        tb_frame=test_fr, tb_next=types.SimpleNamespace(tb_frame=src_fr, tb_next=None)
    )
    info = types.SimpleNamespace(typename="KeyError", tb=tb)
    hint = hw._extract_locals_hint(info, "val = hook_impl_opts['wrapper']", None)  # type: ignore[arg-type]
    assert "hook_impl_opts=" in hint
    assert "pm='manager_obj'" in hint


def test_also_failed_summary_prefers_distinct_test_and_includes_loc() -> None:
    plugin = hw._FastReportPlugin()
    plugin.first_fail_node = "tests/test_a.py::test_x[0]"
    plugin.first_fail_exc = "AssertionError"
    plugin.failures = [
        {
            "nodeid": "tests/test_a.py::test_x[0]",
            "exc": "AssertionError",
            "msg": "m0",
            "loc": "t:1",
        },
        {
            "nodeid": "tests/test_a.py::test_x[1]",
            "exc": "AssertionError",
            "msg": "m1",
            "loc": "t:1",
        },
        {
            "nodeid": "tests/test_a.py::test_x[2]",
            "exc": "TypeError",
            "msg": "bad type",
            "loc": "t:2",
        },
        {
            "nodeid": "tests/test_a.py::test_y[0]",
            "exc": "ValueError",
            "msg": "bad val",
            "loc": "t:9",
        },
        {
            "nodeid": "tests/test_a.py::test_y[1]",
            "exc": "ValueError",
            "msg": "dup val",
            "loc": "t:9",
        },
    ]
    summary = plugin.also_failed_summary()
    assert "test_y[0] @ t:9: ValueError: bad val" in summary
    assert "test_x[1]" not in summary
    assert "test_x[2] @ t:2: TypeError: bad type" in summary
    assert "test_y[1]" not in summary
    assert summary.index("test_y[0]") < summary.index("test_x[2]")


def test_extract_exc_details_strips_leading_runner_frames(tmp_path: object) -> None:
    import traceback
    from pathlib import Path

    repo = (Path(str(tmp_path)) / "pluggy").resolve()
    runner_fr = traceback.FrameSummary(
        str(repo / "src" / "pluggy" / "_callers.py"), 126, "_multicall", line="res = fn()"
    )
    test_fr = traceback.FrameSummary(
        str(repo / "testing" / "test_pm.py"), 12, "test_it", line="foo()"
    )
    src_fr = traceback.FrameSummary(
        str(repo / "src" / "pluggy" / "_hooks.py"), 88, "__init__", line="opts['wrapper']"
    )
    orig_extract = traceback.extract_tb
    traceback.extract_tb = lambda _tb: traceback.StackSummary.from_list(
        [runner_fr, test_fr, src_fr]
    )  # type: ignore[assignment]
    try:
        info = types.SimpleNamespace(value=KeyError("wrapper"), typename="KeyError", tb=None)
        det = hw._extract_exc_details(info, repo)  # type: ignore[arg-type]
    finally:
        traceback.extract_tb = orig_extract
    assert "_callers.py" not in det["tb"]
    assert "test_pm.py:12" in det["tb"]
    assert "_hooks.py:88" in det["tb"]


def test_capture_buf_exposes_bytes_buffer() -> None:
    buf = hw._CaptureBuf()
    buf.write("text")
    buf.buffer.write(b"raw")
    assert buf.getvalue() == "text"
    assert buf.buffer.getvalue() == b"raw"


def test_probe_repr_normalizes_memory_addresses_before_truncation() -> None:
    def _mk() -> object:
        def very_long_inner_closure_name_for_truncation_test() -> int:
            return 1

        return very_long_inner_closure_name_for_truncation_test

    r1 = hw._probe_repr(_mk(), 80)
    r2 = hw._probe_repr(_mk(), 80)
    assert r1 == r2
    assert "0x" not in r1

    class _Box:
        pass

    assert hw._probe_repr(_Box(), 80) == hw._probe_repr(_Box(), 80)

    def _alpha() -> None:
        pass

    def _beta() -> None:
        pass

    assert hw._probe_repr(_alpha, 120) != hw._probe_repr(_beta, 120)


def test_resolve_verdict_mixed_diff_blocks_missing_added_symbol_pass() -> None:
    v_mixed, r_mixed = ks.resolve_verdict(
        has_assert=True,
        assert_map={"t::a": 1},
        check_head=True,
        refactor=False,
        old_failed=True,
        old_catch_valid=False,
        head_collection_masked=False,
        old_invalid_reason=(
            "SIGNATURE_OR_SYMBOL_ABSENT_ON_HEAD:NameError missing added symbol `is_safe` on HEAD"
        ),
        killed=3,
        total_mut=3,
        diff_kind="MIXED",
    )
    assert v_mixed == "WEAK_ORACLE"
    assert "MIXED_DIFF_MODIFIED_NOT_CAUGHT" in r_mixed
    assert "is_safe" in r_mixed

    v_add, r_add = ks.resolve_verdict(
        has_assert=True,
        assert_map={"t::a": 1},
        check_head=True,
        refactor=False,
        old_failed=True,
        old_catch_valid=False,
        head_collection_masked=False,
        old_invalid_reason=(
            "SIGNATURE_OR_SYMBOL_ABSENT_ON_HEAD:NameError missing added symbol `is_safe` on HEAD"
        ),
        killed=3,
        total_mut=3,
        diff_kind="PURELY_ADDITIVE",
    )
    assert v_add == "PASS"
    assert "NEW_SYMBOL_MUTANTS_KILLED" in r_add

    v_kw, r_kw = ks.resolve_verdict(
        has_assert=True,
        assert_map={"t::a": 1},
        check_head=True,
        refactor=False,
        old_failed=True,
        old_catch_valid=False,
        head_collection_masked=False,
        old_invalid_reason=(
            "SIGNATURE_OR_SYMBOL_ABSENT_ON_HEAD:TypeError unexpected added kwarg `strict` on HEAD"
        ),
        killed=3,
        total_mut=3,
        diff_kind="MIXED",
    )
    assert v_kw == "PASS"
    assert "NEW_SYMBOL_MUTANTS_KILLED" in r_kw


def test_format_delta_dsl_emits_returned_on_fail_and_single_line_pass() -> None:
    dsl_fail = format_delta_dsl(
        {
            "verdict": "FAIL",
            "scope": "COLD_ISOLATED(1)",
            "elapsed_ms": 120.0,
            "nodeid": "tests/test_v.py::test_err",
            "loc": "tests/test_v.py:5",
            "exc": "Failed",
            "msg": "DID NOT RAISE ValidationError",
            "stmt": "with pytest.raises(ValidationError):",
            "returned_hint": "iban('bad') -> ValidationError: ValidationError(func=iban) "
            "(returned exception object instead of raising)",
        }
    )
    lines = dsl_fail.splitlines()
    assert any(ln.startswith("line=") for ln in lines)
    assert any(ln.startswith("returned=") for ln in lines)
    line_idx = next(i for i, ln in enumerate(lines) if ln.startswith("line="))
    ret_idx = next(i for i, ln in enumerate(lines) if ln.startswith("returned="))
    assert ret_idx == line_idx + 1

    dsl_pass = format_delta_dsl(
        {
            "verdict": "PASS",
            "scope": "FAST_ADDED_NODEIDS(1)",
            "elapsed_ms": 50.0,
            "reason": "CAUGHT_HEAD_DIFF",
            "killed_mutants": 1,
            "total_mutants": 1,
        }
    )
    assert "\n" not in dsl_pass


def test_repair_context_expected_attrs_for_local_mock(tmp_path: object) -> None:
    from pathlib import Path

    from diffguard.repair_context import build_repair_context

    repo = (Path(str(tmp_path)) / "wt").resolve()
    (repo / "src" / "wt").mkdir(parents=True)
    (repo / "src" / "wt" / "widgets.py").write_text(
        "class Input:\n"
        "    def __call__(self, field, **kwargs):\n"
        "        kwargs.setdefault('id', field.id)\n"
        "        kwargs.setdefault('name', field.name)\n"
        "        kwargs['value'] = field._value()\n"
        "        return kwargs\n",
        encoding="utf-8",
    )
    hint = build_repair_context(
        repo,
        changed_src_files=["src/wt/widgets.py"],
        loc="src/wt/widgets.py:3",
        exc="AttributeError",
        msg="'FakeField' object has no attribute 'id'",
        stmt="kwargs.setdefault('id', field.id)",
        src_dir="src",
    )
    assert "EXPECTED_ATTRS(field):" in hint
    assert "id" in hint
    assert "_value" in hint
    assert "name" in hint


def test_fail_envelope_prioritizes_repair_over_locals_and_also_failed() -> None:
    dsl = format_delta_dsl(
        {
            "verdict": "FAIL",
            "scope": "FAST_ADDED_NODEIDS(4)",
            "elapsed_ms": 42.0,
            "nodeid": "tests/test_jwt.py::test_decode[alg0]",
            "loc": "tests/test_jwt.py:25",
            "exc": "TypeError",
            "msg": "decode() got an unexpected keyword argument 'bad_opt'",
            "stmt": "jwt.decode(token, bad_opt=True)",
            "returned_hint": "decode() -> None: None",
            "repair_context": "SIG(jwt/api_jwt.py:100): def decode(jwt, key='', algorithms=None)",
            "diff_cov": "1/2 PARTIAL; unreached: jwt/api_jwt.py:150 (return None)",
            "guard_trace": "jwt/api_jwt.py:140 (if verify:) [verify=True]",
            "caller_hint": "CALLED_BY: decode_complete(jwt) -> _verify",
            "tb": "tests/test_jwt.py:25 -> " + "a/b/c.py:10 -> " * 10,
            "locals_hint": "x=" + ("v" * 260),
            "also_failed": "test_other @ tests/test_jwt.py:99: ValueError: " + ("z" * 180),
        }
    )
    assert len(dsl) <= 900
    assert len(dsl.splitlines()) <= 15
    assert "returned=decode() -> None: None" in dsl
    assert "repair=SIG(jwt/api_jwt.py:100):" in dsl
    assert dsl.index("returned=") < dsl.index("repair=") < dsl.index("diff_cov=")


def test_extract_locals_hint_demotes_long_bytes_and_opaque_objects() -> None:
    class _Opaque:
        pass

    opaque = _Opaque()
    blob = b"A" * 64
    fake_frame = types.SimpleNamespace(
        f_code=types.SimpleNamespace(co_filename="tests/test_sample.py"),
        f_locals={
            "blob": blob,
            "obj": opaque,
            "expected": "ok",
            "actual": 42,
        },
    )
    fake_tb = types.SimpleNamespace(tb_frame=fake_frame, tb_next=None)
    fake_info = types.SimpleNamespace(typename="AssertionError", tb=fake_tb)
    hint = hw._extract_locals_hint(
        fake_info,  # type: ignore[arg-type]
        "assert blob and obj and actual == expected",
        None,
        max_chars=280,
    )
    assert "0x" not in hint
    assert hint.index("actual=42") < hint.index("blob=")
    assert hint.index("expected='ok'") < hint.index("obj=")


def test_extract_func_node_skips_typing_overload() -> None:
    src = (
        "from typing import overload\n\n"
        "@overload\n"
        "def parse(x: int) -> int: ...\n\n"
        "@overload\n"
        "def parse(x: str) -> str: ...\n\n"
        "def parse(x: int | str) -> int | str:\n"
        "    return x\n"
    )
    node = hw._extract_func_node(src, None, "parse", "m.py")
    assert node is not None
    assert not hw._is_overload_func(node)
    assert node.lineno == 9


def test_capture_buf_exposes_utf8_encoding() -> None:
    buf = hw._CaptureBuf()
    assert buf.encoding == "utf-8"


def test_compile_slice_isolates_future_annotations_flag() -> None:
    plain_src = "def fn(x: int) -> str:\n    return str(x)\n"
    ns_plain: dict[str, object] = {}
    fn_plain = hw._compile_slice_raw(plain_src, None, "fn", "plain.py", ns_plain)
    assert fn_plain.__annotations__["x"] is int
    assert fn_plain.__annotations__["return"] is str

    future_src = "from __future__ import annotations\n\ndef fn(x: int) -> str:\n    return str(x)\n"
    ns_fut: dict[str, object] = {}
    fn_fut = hw._compile_slice_raw(future_src, None, "fn", "fut.py", ns_fut)
    assert fn_fut.__annotations__["x"] == "int"
    assert fn_fut.__annotations__["return"] == "str"


def test_apply_tier_b_restores_old_added_imports_without_polluting_new() -> None:
    mod = types.ModuleType("_dg_tmp_tierb_mod")
    mod.__dict__["os"] = "ORIGINAL_OS"
    assert "math" not in mod.__dict__
    undo = hw._apply_tier_b(
        mod,
        [],
        {},
        "tmp.py",
        ["import math", "os = 'SHADOWED_OS'"],
    )
    assert "math" in mod.__dict__
    assert mod.__dict__["os"] == "SHADOWED_OS"
    hw._restore_undo(undo)
    assert "math" not in mod.__dict__
    assert mod.__dict__["os"] == "ORIGINAL_OS"
