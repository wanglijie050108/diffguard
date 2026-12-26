"""Integration tests for DiffGuard v3.0 hot daemon, Tier C shadow isolation, and guardrails."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from diffguard.daemon_pool import DaemonPool
from diffguard.diff_ast import analyze_repo_diff
from diffguard.verify_dsl import format_delta_dsl


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return proc.stdout


def _init_repo(tmp_path: Path, *, src_layout: bool = False) -> Path:
    base = tmp_path / "src" / "pkg" if src_layout else tmp_path / "pkg"
    base.mkdir(parents=True)
    (tmp_path / "tests").mkdir()
    (base / "__init__.py").write_text("", encoding="utf-8")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@dg.local")
    _git(tmp_path, "config", "user.name", "DG")
    return tmp_path


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        proc = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        return str(pid) in proc.stdout
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def test_new_baseline_failure_completeness_and_repair_context(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "pkg" / "calc.py").write_text(
        "def compute_total(price: int, tax: int = 0) -> int:\n    return price + tax\n",
        encoding="utf-8",
    )
    (repo / "tests" / "conftest.py").write_text(
        "import pytest\n\n@pytest.fixture\ndef default_price() -> int:\n    return 100\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_calc.py").write_text(
        "from pkg.calc import compute_total\n\n"
        "def test_ok(default_price: int) -> None:\n"
        "    assert compute_total(default_price) == 100\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    (repo / "pkg" / "calc.py").write_text(
        "def compute_total(price: int, tax: int = 0) -> int:\n    return price + tax + 1\n",
        encoding="utf-8",
    )

    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral")
    try:
        # 1. AssertionError with --tb=no must still carry loc, exc, msg, stmt, tb, repair SIG
        (repo / "tests" / "test_calc.py").write_text(
            "from pkg.calc import compute_total\n\n"
            "def test_ok(default_price: int) -> None:\n"
            "    assert compute_total(default_price) == 100\n\n"
            "def test_bad_assert(default_price: int) -> None:\n"
            "    assert compute_total(default_price, tax=5) == 105\n",
            encoding="utf-8",
        )
        r_assert = pool.verify(analyze_repo_diff(repo))
        assert r_assert["verdict"] == "FAIL"
        dsl_assert = format_delta_dsl(r_assert)
        assert "\n" not in dsl_assert
        assert "tests/test_calc.py::test_bad_assert" in dsl_assert
        assert "test_calc.py:7" in dsl_assert
        assert "AssertionError" in dsl_assert
        assert "line=assert compute_total" in dsl_assert
        assert "SIG(pkg/calc.py:1)" in dsl_assert

        # 2. TypeError unexpected kwarg -> repair includes exact function signature
        (repo / "tests" / "test_calc.py").write_text(
            "from pkg.calc import compute_total\n\n"
            "def test_ok(default_price: int) -> None:\n"
            "    assert compute_total(default_price) == 100\n\n"
            "def test_bad_kw() -> None:\n"
            "    assert compute_total(10, discount=2) == 8\n",
            encoding="utf-8",
        )
        r_kw = pool.verify(analyze_repo_diff(repo))
        dsl_kw = format_delta_dsl(r_kw)
        assert "TypeError" in dsl_kw
        assert "compute_total(price: int, tax: int=0)" in dsl_kw

        # 3. Missing fixture -> repair lists conftest fixtures
        (repo / "tests" / "test_calc.py").write_text(
            "from pkg.calc import compute_total\n\n"
            "def test_ok(default_price: int) -> None:\n"
            "    assert compute_total(default_price) == 100\n\n"
            "def test_missing_fix(no_such_fixture: int) -> None:\n"
            "    assert compute_total(no_such_fixture) == 1\n",
            encoding="utf-8",
        )
        r_fix = pool.verify(analyze_repo_diff(repo))
        dsl_fix = format_delta_dsl(r_fix)
        assert "FIXTURES(tests/conftest.py): default_price(function)" in dsl_fix

        # 4. Collection SyntaxError -> structured collection error DSL
        (repo / "tests" / "test_calc.py").write_text(
            "def test_broken(:\n    pass\n",
            encoding="utf-8",
        )
        r_col = pool.verify(analyze_repo_diff(repo), nodeids=["tests/test_calc.py::test_broken"])
        assert r_col["verdict"] == "FAIL"
        assert r_col["reason"] == "COLLECTION_ERROR"
        dsl_col = format_delta_dsl(r_col)
        assert "FAIL | scope=" in dsl_col
        assert "SyntaxError" in dsl_col
    finally:
        pool.close()


def test_tier_c_cold_isolated_zero_overwrite_and_refactor(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, src_layout=True)
    mod_file = repo / "src" / "pkg" / "cells.py"
    mod_file.write_text(
        "from functools import lru_cache\n\n"
        "@lru_cache(maxsize=8)\n"
        "def width(cp: int) -> int:\n"
        "    if cp > 100:\n"
        "        return 0\n"
        "    return 1\n",
        encoding="utf-8",
    )
    test_file = repo / "tests" / "test_cells.py"
    test_file.write_text(
        "from pkg.cells import width\n\ndef test_ascii() -> None:\n    assert width(65) == 1\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    new_src = (
        "from functools import lru_cache\n\n"
        "@lru_cache(maxsize=8)\n"
        "def width(cp: int) -> int:\n"
        "    if cp > 100:\n"
        "        return 1\n"
        "    return 1\n"
    )
    mod_file.write_text(new_src, encoding="utf-8")
    # Weak test passes on both NEW and OLD
    test_file.write_text(
        "from pkg.cells import width\n\n"
        "def test_ascii() -> None:\n    assert width(65) == 1\n\n"
        "def test_weak() -> None:\n    assert width(10) == 1\n",
        encoding="utf-8",
    )

    before_bytes = mod_file.read_bytes()
    before_status = _git(repo, "status", "--porcelain")
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral")
    try:
        a = analyze_repo_diff(repo)
        assert a.tier == "C"
        r_weak = pool.verify(a)
        assert r_weak["scope"] == "COLD_ISOLATED(1)"
        assert r_weak["verdict"] == "WEAK_ORACLE"

        # Strong test catches OLD behavior -> PASS
        test_file.write_text(
            "from pkg.cells import width\n\n"
            "def test_ascii() -> None:\n    assert width(65) == 1\n\n"
            "def test_high() -> None:\n    assert width(200) == 1\n",
            encoding="utf-8",
        )
        before_status = _git(repo, "status", "--porcelain")
        r_pass = pool.verify(analyze_repo_diff(repo))
        assert r_pass["scope"] == "COLD_ISOLATED(1)"
        assert r_pass["verdict"] == "PASS"
        assert r_pass["reason"] == "CAUGHT_HEAD_DIFF"

        # refactor=True detects behavior change on Tier C
        r_ref_fail = pool.verify(analyze_repo_diff(repo), refactor=True)
        assert r_ref_fail["verdict"] == "FAIL"
        assert r_ref_fail["reason"] == "REFACTOR_BEHAVIOR_CHANGED"

        # Zero overwrite verification
        assert mod_file.read_bytes() == before_bytes
        assert _git(repo, "status", "--porcelain") == before_status
    finally:
        pool.close()


def test_untracked_new_py_file_full_verification_loop(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "pkg" / "base.py").write_text("V = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    (repo / "pkg" / "fresh.py").write_text(
        "def classify(n: int) -> str:\n    if n >= 10:\n        return 'high'\n    return 'low'\n",
        encoding="utf-8",
    )
    tf = repo / "tests" / "test_fresh.py"
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral")
    try:
        # 1. Zero-assert test -> WEAK_ORACLE (NO_ASSERTION)
        tf.write_text(
            "from pkg.fresh import classify\n\ndef test_new() -> None:\n    classify(10)\n",
            encoding="utf-8",
        )
        r0 = pool.verify(analyze_repo_diff(repo))
        assert r0["scope"] == "COLD_ISOLATED(1)"
        assert r0["verdict"] == "WEAK_ORACLE"
        assert "NO_ASSERTION" in r0["reason"]

        # 2. Tautological assertion -> WEAK_ORACLE (mutants survive!)
        tf.write_text(
            "from pkg.fresh import classify\n\n"
            "def test_new() -> None:\n"
            "    assert isinstance(classify(10), str)\n",
            encoding="utf-8",
        )
        r1 = pool.verify(analyze_repo_diff(repo))
        assert r1["verdict"] == "WEAK_ORACLE"
        assert r1["old_catch_valid"] is False
        assert "SIGNATURE_OR_SYMBOL_ABSENT_ON_HEAD" in r1["old_invalid_reason"]
        assert r1["killed_mutants"] < r1["total_mutants"]

        # 3. Strong boundary test -> PASS (NEW_SYMBOL_MUTANTS_KILLED)
        tf.write_text(
            "from pkg.fresh import classify\n\n"
            "def test_new() -> None:\n"
            "    assert classify(10) == 'high'\n"
            "    assert classify(9) == 'low'\n",
            encoding="utf-8",
        )
        r2 = pool.verify(analyze_repo_diff(repo))
        assert r2["verdict"] == "PASS"
        assert r2["total_mutants"] >= 2
        assert r2["killed_mutants"] == r2["total_mutants"]
        assert "NEW_SYMBOL_MUTANTS_KILLED" in r2["reason"]
    finally:
        pool.close()


def test_refactor_mode_hot_tier_a(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "pkg" / "mathx.py").write_text(
        "def double(x: int) -> int:\n    return x + x\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_mathx.py").write_text(
        "from pkg.mathx import double\n\ndef test_d() -> None:\n    assert double(3) == 6\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    # Equivalent refactor
    (repo / "pkg" / "mathx.py").write_text(
        "def double(x: int) -> int:\n    return x * 2\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_mathx.py").write_text(
        "from pkg.mathx import double\n\n"
        "def test_d() -> None:\n    assert double(3) == 6\n\n"
        "def test_d_more() -> None:\n    assert double(5) == 10\n",
        encoding="utf-8",
    )
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral")
    try:
        r_eq = pool.verify(analyze_repo_diff(repo), refactor=True)
        assert r_eq["verdict"] == "PASS"
        assert r_eq["reason"] == "REFACTOR_EQUIVALENT"
        assert r_eq["total_mutants"] == 0

        # Non-equivalent change in refactor mode -> FAIL
        (repo / "pkg" / "mathx.py").write_text(
            "def double(x: int) -> int:\n    return x * 3\n",
            encoding="utf-8",
        )
        (repo / "tests" / "test_mathx.py").write_text(
            "from pkg.mathx import double\n\n"
            "def test_d() -> None:\n    assert double(3) == 9\n\n"
            "def test_d_more() -> None:\n    assert double(5) == 15\n",
            encoding="utf-8",
        )
        r_chg = pool.verify(analyze_repo_diff(repo), refactor=True)
        assert r_chg["verdict"] == "FAIL"
        assert r_chg["reason"] == "REFACTOR_BEHAVIOR_CHANGED"
    finally:
        pool.close()


def test_added_kwarg_and_conftest_recycle_hot_safety(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "pkg" / "svc.py").write_text(
        "def format_tag(name: str) -> str:\n    return name.strip()\n",
        encoding="utf-8",
    )
    (repo / "tests" / "conftest.py").write_text(
        "import pytest\n\n@pytest.fixture\ndef k() -> str:\n    return ' ab '\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_svc.py").write_text(
        "from pkg.svc import format_tag\n\n"
        "def test_old() -> None:\n    assert format_tag(' a ') == 'a'\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    (repo / "pkg" / "svc.py").write_text(
        "def format_tag(name: str, uppercase: bool = False) -> str:\n"
        "    val = name.strip()\n"
        "    if uppercase:\n"
        "        return val.upper()\n"
        "    return val\n\n"
        "def brand_new(n: int) -> int:\n"
        "    if n >= 1:\n"
        "        return n * 2\n"
        "    return -1\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_svc.py").write_text(
        "from pkg.svc import brand_new, format_tag\n\n"
        "def test_old() -> None:\n    assert format_tag(' a ') == 'a'\n\n"
        "def test_full(k: str) -> None:\n"
        "    assert format_tag(k, uppercase=True) == 'AB'\n"
        "    assert format_tag(k, uppercase=False) == 'ab'\n"
        "    assert brand_new(2) == 4\n"
        "    assert brand_new(1) == 2\n"
        "    assert brand_new(0) == -1\n",
        encoding="utf-8",
    )
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral")
    try:
        r1 = pool.verify(analyze_repo_diff(repo))
        assert r1["verdict"] == "PASS"
        assert r1["old_catch_valid"] is False
        assert "SIGNATURE_OR_SYMBOL_ABSENT_ON_HEAD" in r1["old_invalid_reason"]
        assert r1["killed_mutants"] == r1["total_mutants"] >= 2

        # Modify conftest.py -> must recycle worker & fail test_full expecting 'AB'
        (repo / "tests" / "conftest.py").write_text(
            "import pytest\n\n@pytest.fixture\ndef k() -> str:\n    return ' zz '\n",
            encoding="utf-8",
        )
        r2 = pool.verify(analyze_repo_diff(repo))
        assert r2["reused_worker"] is False
        assert r2["verdict"] == "FAIL"
        assert r2["exc"] == "AssertionError"
    finally:
        pool.close()


def test_watchdog_kills_descendant_process_tree_and_recovers(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    pid_file = tmp_path / "child.pid"
    (repo / "pkg" / "loop.py").write_text(
        "def run_fn(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_loop.py").write_text(
        "from pkg.loop import run_fn\n\ndef test_base() -> None:\n    assert run_fn(1) == 2\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    (repo / "pkg" / "loop.py").write_text(
        "def run_fn(x: int) -> int:\n    return x + 2\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_loop.py").write_text(
        "import subprocess, sys\n"
        "from pathlib import Path\n"
        "from pkg.loop import run_fn\n\n"
        "def test_hang() -> None:\n"
        "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"    Path({str(pid_file)!r}).write_text(str(child.pid), encoding='utf-8')\n"
        "    child.wait()\n",
        encoding="utf-8",
    )
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral")
    try:
        t0 = time.perf_counter()
        r_to = pool.verify(analyze_repo_diff(repo), timeout_sec=0.8)
        dur = time.perf_counter() - t0
        assert r_to["verdict"] == "TIMEOUT"
        assert dur < 4.0
        if pid_file.is_file():
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            assert not _pid_alive(child_pid), f"Descendant PID {child_pid} leaked!"

        # Next call MUST auto-promote standby and pass
        (repo / "tests" / "test_loop.py").write_text(
            "from pkg.loop import run_fn\n\ndef test_ok() -> None:\n    assert run_fn(2) == 4\n",
            encoding="utf-8",
        )
        r_ok = pool.verify(analyze_repo_diff(repo), timeout_sec=5.0)
        assert r_ok["verdict"] == "PASS"
    finally:
        pool.close()


def test_pure_mutation_mode_check_head_false(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    mod_file = repo / "pkg" / "rules.py"
    mod_file.write_text(
        "from functools import lru_cache\n\n"
        "def tier_a_ok(n: int) -> bool:\n"
        "    if n >= 10:\n"
        "        return True\n"
        "    return False\n\n"
        "@lru_cache(maxsize=8)\n"
        "def tier_c_ok(n: int) -> int:\n"
        "    if n > 5:\n"
        "        return 1\n"
        "    return 0\n",
        encoding="utf-8",
    )
    tf = repo / "tests" / "test_rules.py"
    tf.write_text(
        "from pkg.rules import tier_a_ok, tier_c_ok\n\n"
        "def test_base() -> None:\n"
        "    assert tier_a_ok(20) is True\n"
        "    assert tier_c_ok(1) == 0\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    # Tier A pure mutation: weak test leaves boundary mutant alive, strong kills all
    mod_file.write_text(
        "from functools import lru_cache\n\n"
        "def tier_a_ok(n: int) -> bool:\n"
        "    if n >= 10:\n"
        "        return True\n"
        "    return n == 9\n\n"
        "@lru_cache(maxsize=8)\n"
        "def tier_c_ok(n: int) -> int:\n"
        "    if n > 5:\n"
        "        return 1\n"
        "    return 0\n",
        encoding="utf-8",
    )
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral")
    try:
        tf.write_text(
            "from pkg.rules import tier_a_ok, tier_c_ok\n\n"
            "def test_base() -> None:\n"
            "    assert tier_a_ok(20) is True\n"
            "    assert tier_c_ok(1) == 0\n\n"
            "def test_weak_a() -> None:\n"
            "    assert isinstance(tier_a_ok(10), bool)\n",
            encoding="utf-8",
        )
        r_a_weak = pool.verify(analyze_repo_diff(repo), check_head=False)
        assert r_a_weak["verdict"] == "WEAK_ORACLE"
        assert r_a_weak["old_failed"] is False
        assert "SURVIVED_MUTANTS:" in r_a_weak["reason"]
        dsl_a = format_delta_dsl(r_a_weak)
        assert "survived=" in dsl_a

        tf.write_text(
            "from pkg.rules import tier_a_ok, tier_c_ok\n\n"
            "def test_base() -> None:\n"
            "    assert tier_a_ok(20) is True\n"
            "    assert tier_c_ok(1) == 0\n\n"
            "def test_strong_a() -> None:\n"
            "    assert tier_a_ok(10) is True\n"
            "    assert tier_a_ok(9) is True\n"
            "    assert tier_a_ok(8) is False\n",
            encoding="utf-8",
        )
        r_a_pass = pool.verify(analyze_repo_diff(repo), check_head=False)
        assert r_a_pass["verdict"] == "PASS"
        assert r_a_pass["reason"] == "PURE_MUTATION_KILLED"

        # Tier C pure mutation (cold shadow path without HEAD run)
        mod_file.write_text(
            "from functools import lru_cache\n\n"
            "def tier_a_ok(n: int) -> bool:\n"
            "    if n >= 10:\n"
            "        return True\n"
            "    return False\n\n"
            "@lru_cache(maxsize=8)\n"
            "def tier_c_ok(n: int) -> int:\n"
            "    if n >= 5:\n"
            "        return 2\n"
            "    return 0\n",
            encoding="utf-8",
        )
        tf.write_text(
            "from pkg.rules import tier_a_ok, tier_c_ok\n\n"
            "def test_base() -> None:\n"
            "    assert tier_a_ok(20) is True\n"
            "    assert tier_c_ok(1) == 0\n\n"
            "def test_weak_c() -> None:\n"
            "    assert tier_c_ok(10) == 2\n",
            encoding="utf-8",
        )
        r_c_weak = pool.verify(analyze_repo_diff(repo), check_head=False)
        assert r_c_weak["scope"] == "COLD_ISOLATED(1)"
        assert r_c_weak["verdict"] == "WEAK_ORACLE"
        assert "survived=" in format_delta_dsl(r_c_weak)

        tf.write_text(
            "from pkg.rules import tier_a_ok, tier_c_ok\n\n"
            "def test_base() -> None:\n"
            "    assert tier_a_ok(20) is True\n"
            "    assert tier_c_ok(1) == 0\n\n"
            "def test_strong_c() -> None:\n"
            "    assert tier_c_ok(5) == 2\n"
            "    assert tier_c_ok(4) == 0\n",
            encoding="utf-8",
        )
        r_c_pass = pool.verify(analyze_repo_diff(repo), check_head=False)
        assert r_c_pass["scope"] == "COLD_ISOLATED(1)"
        assert r_c_pass["verdict"] == "PASS"
        assert r_c_pass["reason"] == "PURE_MUTATION_KILLED"
    finally:
        pool.close()


def test_tier_c_flat_layout_shadow_meta_path_finder(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, src_layout=False)
    mod = repo / "pkg" / "flat_cells.py"
    mod.write_text(
        "from functools import lru_cache\n\n"
        "@lru_cache(maxsize=8)\n"
        "def cell_w(cp: int) -> int:\n"
        "    if cp > 1000:\n"
        "        return 0\n"
        "    return 1\n",
        encoding="utf-8",
    )
    tf = repo / "tests" / "test_flat_cells.py"
    tf.write_text(
        "from pkg.flat_cells import cell_w\n\n"
        "def test_ascii() -> None:\n"
        "    assert cell_w(65) == 1\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    mod.write_text(
        "from functools import lru_cache\n\n"
        "@lru_cache(maxsize=8)\n"
        "def cell_w(cp: int) -> int:\n"
        "    if cp > 1000:\n"
        "        return 1\n"
        "    return 1\n",
        encoding="utf-8",
    )
    tf.write_text(
        "from pkg.flat_cells import cell_w\n\n"
        "def test_ascii() -> None:\n"
        "    assert cell_w(65) == 1\n\n"
        "def test_nerd() -> None:\n"
        "    assert cell_w(2000) == 1\n",
        encoding="utf-8",
    )
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral")
    try:
        res = pool.verify(analyze_repo_diff(repo))
        assert res["scope"] == "COLD_ISOLATED(1)"
        assert res["old_failed"] is True
        assert res["old_catch_valid"] is True
        assert res["verdict"] == "PASS"
    finally:
        pool.close()


def test_purely_additive_with_import_and_dunder_all_passes(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    mod = repo / "pkg" / "helpers.py"
    mod.write_text(
        '__all__ = ["base_fn"]\n\ndef base_fn(x: int) -> int:\n    return x\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    mod.write_text(
        "import os\n\n"
        '__all__ = ["base_fn", "new_helper"]\n\n'
        "def base_fn(x: int) -> int:\n    return x\n\n"
        "def new_helper(x: int) -> int:\n"
        "    if x >= 5:\n"
        "        return x + len(os.sep)\n"
        "    return 0\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_helpers.py").write_text(
        "from pkg.helpers import new_helper\n\n"
        "def test_new_helper() -> None:\n"
        "    assert new_helper(5) == 6\n"
        "    assert new_helper(4) == 0\n",
        encoding="utf-8",
    )
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral")
    try:
        analysis = analyze_repo_diff(repo)
        assert analysis.diff_kind == "PURELY_ADDITIVE"
        res = pool.verify(analysis)
        assert res["verdict"] == "PASS"
        assert "NEW_SYMBOL_MUTANTS_KILLED" in res["reason"]
    finally:
        pool.close()


def test_mixed_diff_collection_masking_and_round_robin_mutants(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    utils = repo / "pkg" / "utils.py"
    core = repo / "pkg" / "core.py"
    utils.write_text("def noop() -> int:\n    return 0\n", encoding="utf-8")
    core.write_text(
        "from functools import lru_cache\n\n"
        "@lru_cache(maxsize=4)\n"
        "def use_rich(flag: str) -> bool:\n"
        "    if flag == '1':\n"
        "        return True\n"
        "    return False\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    # Add new helper in utils.py + modify pre-existing use_rich in core.py (mirrors typer_1edb5992)
    utils.write_text(
        "def noop() -> int:\n    return 0\n\n"
        "def parse_boolean_env_var(val: str) -> bool:\n"
        "    if val == 'yes':\n"
        "        return True\n"
        "    if val == 'on':\n"
        "        return True\n"
        "    if val == 'true':\n"
        "        return True\n"
        "    return False\n",
        encoding="utf-8",
    )
    core.write_text(
        "from functools import lru_cache\n\n"
        "@lru_cache(maxsize=4)\n"
        "def use_rich(flag: str) -> bool:\n"
        "    if flag == '0':\n"
        "        return False\n"
        "    return True\n",
        encoding="utf-8",
    )
    tf = repo / "tests" / "test_mixed.py"
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral")
    try:
        # Test A: top-level import of added symbol masks sibling core.py test on HEAD
        tf.write_text(
            "from pkg.core import use_rich\n"
            "from pkg.utils import parse_boolean_env_var\n\n"
            "def test_parse() -> None:\n"
            "    assert parse_boolean_env_var('yes') is True\n"
            "    assert parse_boolean_env_var('no') is False\n\n"
            "def test_rich() -> None:\n"
            "    assert use_rich('0') is False\n"
            "    assert use_rich('x') is True\n",
            encoding="utf-8",
        )
        analysis = analyze_repo_diff(repo)
        assert analysis.diff_kind == "MIXED"
        r_masked = pool.verify(analysis, max_mutants=3)
        assert r_masked["verdict"] == "WEAK_ORACLE"
        assert "HEAD_COLLECTION_MASKED" in r_masked["reason"]
        assert "parse_boolean_env_var" in r_masked["reason"]
        assert any(m["file"] == "pkg/core.py" for m in r_masked["mutants"])

        # Test B: move import inside helper test body (listed BEFORE sibling test!)
        tf.write_text(
            "from pkg.core import use_rich\n\n"
            "def test_parse() -> None:\n"
            "    from pkg.utils import parse_boolean_env_var\n"
            "    assert parse_boolean_env_var('yes') is True\n"
            "    assert parse_boolean_env_var('no') is False\n\n"
            "def test_rich() -> None:\n"
            "    assert use_rich('0') is False\n"
            "    assert use_rich('x') is True\n",
            encoding="utf-8",
        )
        r_ok = pool.verify(analyze_repo_diff(repo), max_mutants=3)
        assert r_ok["verdict"] == "PASS"
        assert r_ok["reason"] == "CAUGHT_HEAD_DIFF"
    finally:
        pool.close()


def test_hot_worker_non_short_circuiting_fake_fail(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    mod = repo / "pkg" / "hotx.py"
    mod.write_text("def existing(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    mod.write_text(
        "def existing(x: int) -> int:\n    return x + 2\n\n"
        "def added_fn(x: int) -> int:\n    return x * 3\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_hotx.py").write_text(
        "from pkg.hotx import added_fn, existing\n\n"
        "def test_1_added() -> None:\n    assert added_fn(2) == 6\n\n"
        "def test_2_existing() -> None:\n    assert existing(1) == 3\n",
        encoding="utf-8",
    )
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral")
    try:
        analysis = analyze_repo_diff(repo)
        assert analysis.tier == "B"
        res = pool.verify(analysis)
        assert res["old_catch_valid"] is True
        assert res["verdict"] == "PASS"
        assert res["reason"] == "CAUGHT_HEAD_DIFF"
    finally:
        pool.close()


def test_daemon_pool_idle_ttl_reap_rewarm_and_inflight_guard(tmp_path: Path) -> None:
    import threading

    repo = _init_repo(tmp_path)
    (repo / "pkg" / "ttl.py").write_text("def f(x: int) -> int:\n    return x\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "pkg" / "ttl.py").write_text(
        "def f(x: int) -> int:\n    return x + 1\n", encoding="utf-8"
    )
    (repo / "tests" / "test_ttl.py").write_text(
        "import time\nfrom pkg.ttl import f\n\n"
        "def test_slow() -> None:\n    time.sleep(0.45)\n    assert f(1) == 2\n",
        encoding="utf-8",
    )

    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral", idle_timeout_sec=0.3)
    try:
        # In-flight verify longer than 0.3s must NOT be reaped prematurely
        r1 = pool.verify(analyze_repo_diff(repo), timeout_sec=5.0)
        assert r1["verdict"] == "PASS"
        assert pool._active is not None
        act_proc = pool._active.proc
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if pool._active is None and pool._standby is None and act_proc.poll() is not None:
                break
            time.sleep(0.05)
        assert pool._active is None
        assert pool._standby is None
        assert act_proc.poll() is not None

        # Next verify lazily re-warms cleanly
        (repo / "tests" / "test_ttl.py").write_text(
            "from pkg.ttl import f\n\ndef test_fast() -> None:\n    assert f(1) == 2\n",
            encoding="utf-8",
        )
        r2 = pool.verify(analyze_repo_diff(repo), timeout_sec=5.0)
        assert r2["verdict"] == "PASS"
    finally:
        pool.close()
    time.sleep(0.1)
    leaked = [t.name for t in threading.enumerate() if t.name == "dg-v3-standby" and t.is_alive()]
    assert not leaked, f"Leaked standby threads: {leaked}"
