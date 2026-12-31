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
        assert len(dsl_assert.splitlines()) <= 15
        assert len(dsl_assert) <= 900
        assert dsl_assert.startswith("FAIL | scope=")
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


def test_hot_worker_reused_turn2_resolves_conftest_fixture(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "pkg" / "svc.py").write_text(
        "def greet(name: str) -> str:\n    return name\n", encoding="utf-8"
    )
    (repo / "tests" / "conftest.py").write_text(
        "import pytest\n\n@pytest.fixture\ndef sample_name() -> str:\n    return 'world'\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "pkg" / "svc.py").write_text(
        "def greet(name: str) -> str:\n    return f'hi {name}'\n", encoding="utf-8"
    )
    tf = repo / "tests" / "test_svc.py"
    tf.write_text(
        "from pkg.svc import greet\n\n"
        "def test_t1(sample_name: str) -> None:\n"
        "    assert isinstance(greet(sample_name), str)\n",
        encoding="utf-8",
    )
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral", idle_timeout_sec=None)
    try:
        r1 = pool.verify(analyze_repo_diff(repo))
        assert r1["verdict"] == "WEAK_ORACLE"
        assert r1["reused_worker"] is False

        tf.write_text(
            "from pkg.svc import greet\n\n"
            "def test_t1(sample_name: str) -> None:\n"
            "    assert isinstance(greet(sample_name), str)\n\n"
            "def test_t2(sample_name: str) -> None:\n"
            "    assert greet(sample_name) == 'hi world'\n",
            encoding="utf-8",
        )
        r2 = pool.verify(analyze_repo_diff(repo))
        assert r2["reused_worker"] is True
        assert r2["verdict"] == "PASS", r2
        assert r2.get("exc") != "FixtureLookupError"
    finally:
        pool.close()


def test_hot_worker_stdin_read_fails_fast_instead_of_timeout(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "pkg" / "inp.py").write_text(
        "def ask() -> str:\n    return input('? ')\n", encoding="utf-8"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "pkg" / "inp.py").write_text(
        "def ask() -> str:\n    return input('? ').strip()\n", encoding="utf-8"
    )
    (repo / "tests" / "test_inp.py").write_text(
        "from pkg.inp import ask\n\ndef test_reads_stdin() -> None:\n    assert ask() == 'y'\n",
        encoding="utf-8",
    )
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral", idle_timeout_sec=None)
    try:
        t0 = time.perf_counter()
        res = pool.verify(analyze_repo_diff(repo), timeout_sec=5.0)
        elapsed = time.perf_counter() - t0
        assert res["verdict"] == "FAIL"
        assert res["exc"] == "OSError"
        assert "stdin" in format_delta_dsl(res).lower()
        assert elapsed < 4.5
    finally:
        pool.close()


def test_hot_worker_all_tests_skipped_returns_fail(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "pkg" / "sk.py").write_text("def fn(x: int) -> int:\n    return x\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "pkg" / "sk.py").write_text(
        "def fn(x: int) -> int:\n    return x + 1\n", encoding="utf-8"
    )
    (repo / "tests" / "test_sk.py").write_text(
        "import pytest\nfrom pkg.sk import fn\n\n"
        "@pytest.mark.skip(reason='linux only')\n"
        "def test_skipped() -> None:\n"
        "    assert fn(1) == 2\n",
        encoding="utf-8",
    )
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral", idle_timeout_sec=None)
    try:
        res = pool.verify(analyze_repo_diff(repo), timeout_sec=5.0)
        assert res["verdict"] == "FAIL"
        assert res["reason"] == "ALL_TESTS_SKIPPED"
        assert "linux only" in format_delta_dsl(res)
    finally:
        pool.close()


def test_weak_oracle_emits_diff_cov_and_counterfactual_diff(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "pkg" / "mathx.py").write_text(
        "def compute(x: int) -> int:\n    if x > 10:\n        return x * 2\n    return x\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "pkg" / "mathx.py").write_text(
        "def compute(x: int) -> int:\n    if x > 10:\n        return x * 3\n    return x\n",
        encoding="utf-8",
    )
    tf = repo / "tests" / "test_mathx.py"
    tf.write_text(
        "from pkg.mathx import compute\n\n"
        "def test_unasserted_diff() -> None:\n"
        "    out = compute(20)\n"
        "    assert out > 0\n",
        encoding="utf-8",
    )
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral", idle_timeout_sec=None)
    try:
        r_diff = pool.verify(analyze_repo_diff(repo), timeout_sec=5.0)
        assert r_diff["verdict"] == "WEAK_ORACLE"
        dsl_diff = format_delta_dsl(r_diff)
        assert "DIFF_NOT_ASSERTED" in dsl_diff
        assert "NEW=60" in dsl_diff and "OLD=40" in dsl_diff
        assert "diff_cov=" in dsl_diff and "ALL_HIT" in dsl_diff

        tf.write_text(
            "from pkg.mathx import compute\n\n"
            "def test_unreached_branch() -> None:\n"
            "    assert compute(2) == 2\n",
            encoding="utf-8",
        )
        r_unr = pool.verify(analyze_repo_diff(repo), timeout_sec=5.0)
        assert r_unr["verdict"] == "WEAK_ORACLE"
        dsl_unr = format_delta_dsl(r_unr)
        assert "0/1 UNREACHED" in dsl_unr
        assert "SAME_OUTPUT" in dsl_unr
    finally:
        pool.close()


def test_weak_oracle_void_all_hit_emits_side_effect_not_asserted(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "pkg" / "buf.py").write_text(
        "def emit(items: list[str], msg: str) -> None:\n"
        '    """Emit doc."""\n'
        "    # old comment\n"
        "    items.append(msg)\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "pkg" / "buf.py").write_text(
        "def emit(items: list[str], msg: str) -> None:\n"
        '    """Emit doc updated."""\n'
        "    # new comment\n"
        "    items.append(msg.upper())\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_buf.py").write_text(
        "from pkg.buf import emit\n\n"
        "def test_weak_void() -> None:\n"
        "    items: list[str] = []\n"
        "    emit(items, 'hi')\n"
        "    assert len(items) == 1\n",
        encoding="utf-8",
    )
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral", idle_timeout_sec=None)
    try:
        res = pool.verify(analyze_repo_diff(repo), timeout_sec=5.0)
        dsl = format_delta_dsl(res)
        assert res["verdict"] == "WEAK_ORACLE"
        assert "1/1 ALL_HIT" in dsl
        assert "DIFF_STATE_NOT_ASSERTED" in dsl
        assert "NEW=['HI']" in dsl and "OLD=['hi']" in dsl
    finally:
        pool.close()


def test_new_fail_emits_locals_hint_import_hint_and_caller_hint(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "pkg" / "err.py").write_text(
        "class SpecialError(Exception):\n    pass\n", encoding="utf-8"
    )
    (repo / "pkg" / "core.py").write_text(
        "def _helper(x: int) -> int:\n"
        "    return x + 1\n\n"
        "def run_api(x: int) -> int:\n"
        "    return _helper(x)\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "pkg" / "core.py").write_text(
        "def _helper(x: int) -> int:\n"
        "    return x + 2\n\n"
        "def run_api(x: int) -> int:\n"
        "    return _helper(x)\n",
        encoding="utf-8",
    )
    tf = repo / "tests" / "test_core.py"
    tf.write_text(
        "def test_missing_import() -> None:\n    err = SpecialError('boom')\n    assert err\n",
        encoding="utf-8",
    )
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral", idle_timeout_sec=None)
    try:
        r_imp = pool.verify(analyze_repo_diff(repo), timeout_sec=5.0)
        dsl_imp = format_delta_dsl(r_imp)
        assert r_imp["verdict"] == "FAIL"
        assert "IMPORT_HINT: from pkg.err import SpecialError" in dsl_imp
        assert "caller=CALLED_BY: run_api(x: int) -> _helper" in dsl_imp

        tf.write_text(
            "from pkg.core import run_api\n\n"
            "def test_bad_assert_locals() -> None:\n"
            "    actual = run_api(3)\n"
            "    assert actual == 4\n\n"
            "def test_second_fail() -> None:\n"
            "    raise TypeError('second')\n",
            encoding="utf-8",
        )
        r_loc = pool.verify(analyze_repo_diff(repo), timeout_sec=5.0)
        dsl_loc = format_delta_dsl(r_loc)
        assert "locals=actual=5" in dsl_loc
        assert "also_failed=test_second_fail @ tests/test_core.py:8: TypeError: second" in dsl_loc
    finally:
        pool.close()


def test_preloaded_pytest_dependency_repo_is_not_shadowed(tmp_path: Path) -> None:
    """Target repo defining `iniconfig` (pre-loaded by `import pytest`) must not be shadowed."""
    import shutil

    import iniconfig as real_iniconfig

    repo = tmp_path / "iniconfig_repo"
    pkg_dir = repo / "src" / "iniconfig"
    pkg_dir.mkdir(parents=True)
    real_pkg_dir = Path(real_iniconfig.__file__).parent
    for py_file in real_pkg_dir.glob("*.py"):
        shutil.copy2(py_file, pkg_dir / py_file.name)
    init_file = pkg_dir / "__init__.py"
    base_init = init_file.read_text(encoding="utf-8")
    (repo / "tests").mkdir()
    init_file.write_text(
        base_init + "\n\ndef custom_parse(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_ini.py").write_text(
        "from iniconfig import custom_parse\n\n"
        "def test_base() -> None:\n    assert custom_parse(1) == 2\n",
        encoding="utf-8",
    )
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@dg.local")
    _git(repo, "config", "user.name", "DG")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    init_file.write_text(
        base_init + "\n\ndef custom_parse(x: int) -> int:\n    return x + 2\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_ini.py").write_text(
        "from iniconfig import custom_parse\n\n"
        "def test_base() -> None:\n    assert custom_parse(1) == 2\n\n"
        "def test_new_behavior() -> None:\n    assert custom_parse(3) == 5\n",
        encoding="utf-8",
    )

    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral", idle_timeout_sec=None)
    try:
        r = pool.verify(analyze_repo_diff(repo), timeout_sec=10.0)
        assert r["verdict"] == "PASS", format_delta_dsl(r)
        assert r["old_failed"] is True
        assert r["old_catch_valid"] is True
    finally:
        pool.close()


def test_v34_guard_trace_lru_cache_and_stream_counterfactual(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "pkg" / "guard_mod.py").write_text(
        "from functools import lru_cache\n\n"
        "@lru_cache(maxsize=16)\n"
        "def dispatch(x: int, mode: str = 'normal') -> int:\n"
        "    if mode == 'special':\n"
        "        return x + 1\n"
        "    return x\n\n"
        "class Writer:\n"
        "    def __init__(self, stream: object) -> None:\n"
        "        self.file = stream\n\n"
        "    def emit(self, text: str, markup: bool = False) -> None:\n"
        "        if markup:\n"
        "            self.file.write(f'<{text}>')  # type: ignore[attr-defined]\n"
        "        else:\n"
        "            self.file.write(text)  # type: ignore[attr-defined]\n",
        encoding="utf-8",
    )
    tf = repo / "tests" / "test_guard_mod.py"
    tf.write_text(
        "from pkg.guard_mod import dispatch\n\n"
        "def test_base() -> None:\n    assert dispatch(2) == 2\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    (repo / "pkg" / "guard_mod.py").write_text(
        "from functools import lru_cache\n\n"
        "@lru_cache(maxsize=16)\n"
        "def dispatch(x: int, mode: str = 'normal') -> int:\n"
        "    if mode == 'special':\n"
        "        return x + 10\n"
        "    return x\n\n"
        "class Writer:\n"
        "    def __init__(self, stream: object) -> None:\n"
        "        self.file = stream\n\n"
        "    def emit(self, text: str, markup: bool = False) -> None:\n"
        "        if markup:\n"
        "            self.file.write(f'<{text}>')  # type: ignore[attr-defined]\n"
        "        else:\n"
        "            self.file.write(text)  # type: ignore[attr-defined]\n",
        encoding="utf-8",
    )

    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral", idle_timeout_sec=None)
    try:
        # 1. guard_trace captures mode='normal' when changed line under `if` is unreached
        tf.write_text(
            "from pkg.guard_mod import dispatch\n\n"
            "def test_base() -> None:\n    assert dispatch(2) == 2\n\n"
            "def test_weak_guard() -> None:\n    assert dispatch(3, mode='normal') == 3\n",
            encoding="utf-8",
        )
        r_guard = pool.verify(analyze_repo_diff(repo), timeout_sec=10.0)
        assert r_guard["verdict"] == "WEAK_ORACLE"
        assert "0/1 UNREACHED" in r_guard["diff_cov"]
        assert "mode='normal'" in r_guard["guard_trace"]
        assert "guard=" in format_delta_dsl(r_guard)

        # 2. lru_cache-decorated function must report 1/1 ALL_HIT on second verify (cache cleared!)
        tf.write_text(
            "from pkg.guard_mod import dispatch\n\n"
            "def test_base() -> None:\n    assert dispatch(2) == 2\n\n"
            "def test_fail_cached() -> None:\n"
            "    assert dispatch(5, mode='special') == 15\n"
            "    assert dispatch(5, mode='special') == 999\n",
            encoding="utf-8",
        )
        r_cache = pool.verify(analyze_repo_diff(repo), timeout_sec=10.0)
        assert r_cache["verdict"] == "FAIL"
        assert "1/1 ALL_HIT" in r_cache["diff_cov"]

        # 3. Stream counterfactual: revert dispatch and change Writer.emit default behavior
        (repo / "pkg" / "guard_mod.py").write_text(
            "from functools import lru_cache\n\n"
            "@lru_cache(maxsize=16)\n"
            "def dispatch(x: int, mode: str = 'normal') -> int:\n"
            "    if mode == 'special':\n"
            "        return x + 1\n"
            "    return x\n\n"
            "class Writer:\n"
            "    def __init__(self, stream: object) -> None:\n"
            "        self.file = stream\n\n"
            "    def emit(self, text: str, markup: bool = False) -> None:\n"
            "        if markup:\n"
            "            self.file.write(f'<{text}>')  # type: ignore[attr-defined]\n"
            "        else:\n"
            "            self.file.write(f'[{text}]')  # type: ignore[attr-defined]\n",
            encoding="utf-8",
        )
        tf.write_text(
            "import io\n"
            "from pkg.guard_mod import Writer\n\n"
            "def test_stream_diff() -> None:\n"
            "    buf = io.StringIO()\n"
            "    Writer(buf).emit('hi')\n"
            "    assert buf.getvalue() != ''\n",
            encoding="utf-8",
        )
        r_stream = pool.verify(analyze_repo_diff(repo), timeout_sec=10.0)
        assert r_stream["verdict"] == "WEAK_ORACLE"
        assert "DIFF_STREAM_NOT_ASSERTED" in r_stream["counterfactual_diff"]
        assert "[hi]" in r_stream["counterfactual_diff"]

        # 4. Stream identical on NEW & OLD (markup=True bypasses changed else branch)
        tf.write_text(
            "import io\n"
            "from pkg.guard_mod import Writer\n\n"
            "def test_stream_same() -> None:\n"
            "    buf = io.StringIO()\n"
            "    Writer(buf).emit('hi', markup=True)\n"
            "    assert buf.getvalue() == '<hi>'\n",
            encoding="utf-8",
        )
        r_same = pool.verify(analyze_repo_diff(repo), timeout_sec=10.0)
        assert r_same["verdict"] == "WEAK_ORACLE"
        assert "0/1 UNREACHED" in r_same["diff_cov"]
        assert "markup=True" in r_same["guard_trace"]
    finally:
        pool.close()


def test_v35_src_init_layout_and_shadow_dir(tmp_path: Path) -> None:
    from diffguard.daemon_pool import _build_old_shadow_dir
    from diffguard.utils import is_src_layout_root

    repo = tmp_path / "val_repo"
    (repo / "src" / "valpkg").mkdir(parents=True)
    (repo / "src" / "__init__.py").write_text('"""root"""\n', encoding="utf-8")
    (repo / "src" / "valpkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "valpkg" / "uri.py").write_text(
        "def ok() -> bool:\n    return True\n", encoding="utf-8"
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_uri.py").write_text(
        "from valpkg.uri import ok\ndef test_ok(): assert ok()\n", encoding="utf-8"
    )
    # Without src-layout config, src/__init__.py means real `src` package
    assert is_src_layout_root(repo) is False
    # With [tool.pytest] pythonpath = ["src"], it is a src-layout root
    (repo / "pyproject.toml").write_text('[tool.pytest]\npythonpath = ["src"]\n', encoding="utf-8")
    assert is_src_layout_root(repo) is True

    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@dg.local")
    _git(repo, "config", "user.name", "DG")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "src" / "valpkg" / "uri.py").write_text(
        "def ok() -> bool:\n    return False\n", encoding="utf-8"
    )
    analysis = analyze_repo_diff(repo)
    shadow = tmp_path / "shadow_old"
    _build_old_shadow_dir(repo, "HEAD", analysis.patches, shadow)
    assert (shadow / "valpkg" / "uri.py").is_file()
    assert not (shadow / "src" / "valpkg" / "uri.py").exists()


def test_v35_host_runtime_cold_isolation_and_asyncio_reset(tmp_path: Path) -> None:
    # 1. Package named `pluggy` must route to COLD_ISOLATED even for Tier-A diff
    pr = tmp_path / "pluggy_fake"
    (pr / "src" / "pluggy").mkdir(parents=True)
    (pr / "testing").mkdir()
    (pr / "src" / "pluggy" / "__init__.py").write_text("", encoding="utf-8")
    (pr / "src" / "pluggy" / "mod.py").write_text(
        "def f(x: int) -> int:\n    return x\n", encoding="utf-8"
    )
    (pr / "testing" / "test_mod.py").write_text(
        "from pluggy.mod import f\n\ndef test_f() -> None:\n    assert f(1) == 1\n",
        encoding="utf-8",
    )
    _git(pr, "init", "-q")
    _git(pr, "config", "user.email", "t@dg.local")
    _git(pr, "config", "user.name", "DG")
    _git(pr, "add", ".")
    _git(pr, "commit", "-q", "-m", "base")
    (pr / "src" / "pluggy" / "mod.py").write_text(
        "def f(x: int) -> int:\n    return x + 1\n", encoding="utf-8"
    )
    (pr / "testing" / "test_mod.py").write_text(
        "from pluggy.mod import f\n\ndef test_f() -> None:\n    assert f(1) == 2\n",
        encoding="utf-8",
    )
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "n1", idle_timeout_sec=None)
    try:
        # Fake `pluggy` lacks pytest's own PluginManager API, so cold worker fails fast
        # while proving `_PYTEST_HOST_RUNTIME_PKGS` routed the Tier-A diff to COLD_ISOLATED.
        r_plug = pool.verify(analyze_repo_diff(pr), timeout_sec=10.0)
        assert r_plug["scope"].startswith("COLD_ISOLATED(")
        assert r_plug.get("reused_worker") is not True
    finally:
        pool.close()

    # 2. asyncio.run() followed by get_event_loop() across NEW/OLD must NOT false-pass
    ar = _init_repo(tmp_path / "async_repo")
    (ar / "pkg" / "amod.py").write_text("def val() -> int:\n    return 1\n", encoding="utf-8")
    (ar / "tests" / "test_amod.py").write_text(
        "import asyncio, warnings\n"
        "from pkg.amod import val\n\n"
        "def test_a_loop() -> None:\n"
        "    with warnings.catch_warnings():\n"
        "        warnings.simplefilter('ignore', DeprecationWarning)\n"
        "        loop = asyncio.get_event_loop()\n"
        "        assert loop is not None\n\n"
        "def test_b_run() -> None:\n"
        "    async def inner() -> int:\n"
        "        return 42\n"
        "    assert asyncio.run(inner()) == 42\n",
        encoding="utf-8",
    )
    _git(ar, "add", ".")
    _git(ar, "commit", "-q", "-m", "base")
    (ar / "pkg" / "amod.py").write_text("def val() -> int:\n    return 2\n", encoding="utf-8")
    pool2 = DaemonPool(sys.executable, neutral_dir=tmp_path / "n2", idle_timeout_sec=None)
    try:
        r_async = pool2.verify(
            analyze_repo_diff(ar),
            test_file="tests/test_amod.py",
            nodeids=["tests/test_amod.py::test_a_loop", "tests/test_amod.py::test_b_run"],
            timeout_sec=10.0,
        )
        assert r_async["verdict"] == "WEAK_ORACLE"
    finally:
        pool2.close()


def test_v35_tier_c_weak_diag_multiline_guard_state_delta_and_repair(tmp_path: Path) -> None:
    from diffguard.repair_context import build_repair_context

    # 1a. Tier C WEAK_ORACLE UNREACHED skips noisy unreached mutants
    tc = _init_repo(tmp_path / "tc_weak")
    (tc / "pkg" / "decmod.py").write_text(
        "from functools import lru_cache\n\n"
        "@lru_cache(maxsize=8)\n"
        "def calc(x: int) -> int:\n"
        "    if x > 10:\n"
        "        return x * 2\n"
        "    return x + 1\n",
        encoding="utf-8",
    )
    (tc / "tests" / "test_decmod.py").write_text(
        "from pkg.decmod import calc\n\ndef test_small() -> None:\n    assert calc(1) == 2\n",
        encoding="utf-8",
    )
    _git(tc, "add", ".")
    _git(tc, "commit", "-q", "-m", "base")
    (tc / "pkg" / "decmod.py").write_text(
        "from functools import lru_cache\n\n"
        "@lru_cache(maxsize=8)\n"
        "def calc(x: int) -> int:\n"
        "    if x > 10:\n"
        "        return x * 3\n"
        "    return x + 1\n",
        encoding="utf-8",
    )
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "n3", idle_timeout_sec=None)
    try:
        r_tc = pool.verify(
            analyze_repo_diff(tc),
            test_file="tests/test_decmod.py",
            nodeids=["tests/test_decmod.py::test_small"],
            timeout_sec=10.0,
        )
        assert r_tc["verdict"] == "WEAK_ORACLE"
        assert "COLD_WEAK_ORACLE" in r_tc["counterfactual_diff"]
        assert "UNREACHED" in r_tc["diff_cov"]
        assert r_tc["total_mutants"] == 0

        # 1b. Tier C WEAK_ORACLE when changed line IS reached runs mutants & emits survived=
        (tc / "pkg" / "decmod.py").write_text(
            "from functools import lru_cache\n\n"
            "@lru_cache(maxsize=8)\n"
            "def calc(x: int) -> int:\n"
            "    if x > 10:\n"
            "        return x * 2\n"
            "    if x > 0 or x == 0:\n"
            "        return x + 1\n"
            "    return 0\n",
            encoding="utf-8",
        )
        (tc / "tests" / "test_decmod.py").write_text(
            "from pkg.decmod import calc\n\ndef test_pos() -> None:\n    assert calc(1) == 2\n",
            encoding="utf-8",
        )
        r_tc_hit = pool.verify(
            analyze_repo_diff(tc),
            test_file="tests/test_decmod.py",
            nodeids=["tests/test_decmod.py::test_pos"],
            timeout_sec=10.0,
        )
        assert r_tc_hit["verdict"] == "WEAK_ORACLE"
        assert "COLD_WEAK_ORACLE" in r_tc_hit["counterfactual_diff"]
        assert r_tc_hit["total_mutants"] >= 1
        assert "survived=" in format_delta_dsl(r_tc_hit)
    finally:
        pool.close()

    # 2. Multi-line `if (...)` guard trace + shallow mutable state delta
    mg = _init_repo(tmp_path / "ml_guard")
    (mg / "pkg" / "m.py").write_text(
        "def fmt(items: list[int], flag: bool) -> int:\n"
        "    if (\n"
        "        isinstance(items, list)\n"
        "        and len(items) == 1\n"
        "        and flag\n"
        "    ):\n"
        "        return items[0] + 1\n"
        "    return 0\n\n"
        "class Box:\n"
        "    def __init__(self) -> None:\n"
        "        self.items: list[int] = []\n\n"
        "    def record(self, x: int) -> None:\n"
        "        self.items.append(x)\n",
        encoding="utf-8",
    )
    tf = mg / "tests" / "test_m.py"
    tf.write_text(
        "from pkg.m import fmt, Box\n\n"
        "def test_fmt_false() -> None:\n    assert fmt([1], False) == 0\n",
        encoding="utf-8",
    )
    _git(mg, "add", ".")
    _git(mg, "commit", "-q", "-m", "base")
    (mg / "pkg" / "m.py").write_text(
        "def fmt(items: list[int], flag: bool) -> int:\n"
        "    if (\n"
        "        isinstance(items, list)\n"
        "        and len(items) == 1\n"
        "        and flag\n"
        "    ):\n"
        "        return items[0] + 9\n"
        "    return 0\n\n"
        "class Box:\n"
        "    def __init__(self) -> None:\n"
        "        self.items: list[int] = []\n\n"
        "    def record(self, x: int) -> None:\n"
        "        self.items.append(x)\n",
        encoding="utf-8",
    )
    pool2 = DaemonPool(sys.executable, neutral_dir=tmp_path / "n4", idle_timeout_sec=None)
    try:
        r_mg = pool2.verify(
            analyze_repo_diff(mg),
            test_file="tests/test_m.py",
            nodeids=["tests/test_m.py::test_fmt_false"],
            timeout_sec=10.0,
        )
        assert r_mg["verdict"] == "WEAK_ORACLE"
        assert "flag=False" in r_mg["guard_trace"]
        assert "len(items) == 1" in r_mg["guard_trace"]

        # Shallow mutable state delta when returning None
        (mg / "pkg" / "m.py").write_text(
            "def fmt(items: list[int], flag: bool) -> int:\n"
            "    if (\n"
            "        isinstance(items, list)\n"
            "        and len(items) == 1\n"
            "        and flag\n"
            "    ):\n"
            "        return items[0] + 1\n"
            "    return 0\n\n"
            "class Box:\n"
            "    def __init__(self) -> None:\n"
            "        self.items: list[int] = []\n\n"
            "    def record(self, x: int) -> None:\n"
            "        self.items.append(x * 2)\n",
            encoding="utf-8",
        )
        tf.write_text(
            "from pkg.m import Box\n\ndef test_rec() -> None:\n"
            "    b = Box()\n    b.record(3)\n    assert b.items\n",
            encoding="utf-8",
        )
        r_st = pool2.verify(
            analyze_repo_diff(mg),
            test_file="tests/test_m.py",
            nodeids=["tests/test_m.py::test_rec"],
            timeout_sec=10.0,
        )
        assert r_st["verdict"] == "WEAK_ORACLE"
        assert "DIFF_STATE_NOT_ASSERTED" in r_st["counterfactual_diff"]
        assert "self.items" in r_st["counterfactual_diff"]
    finally:
        pool2.close()

    # 3. repair_context: @property tag, @dataclass sig, and `with pytest.raises` body callee
    rc_dir = tmp_path / "rc_repo"
    (rc_dir / "src").mkdir(parents=True)
    (rc_dir / "tests").mkdir()
    (rc_dir / "src" / "api.py").write_text(
        "from dataclasses import dataclass\n\n"
        "@dataclass\n"
        "class Opts:\n"
        "    width: int\n"
        "    height: int | None = None\n\n"
        "class Rng:\n"
        "    @property\n"
        "    def is_empty(self) -> bool:\n"
        "        return False\n\n"
        "def canon(name: str, *, validate: bool = False) -> str:\n"
        "    return name\n",
        encoding="utf-8",
    )
    (rc_dir / "tests" / "test_api.py").write_text(
        "def test_r() -> None:\n    with pytest.raises(ValueError):\n        canon('x')\n",
        encoding="utf-8",
    )
    h_prop = build_repair_context(
        rc_dir,
        changed_src_files=["src/api.py"],
        exc="TypeError",
        msg="'bool' object is not callable",
        stmt="assert r.is_empty() is False",
    )
    assert "@property def Rng.is_empty" in h_prop

    h_dc = build_repair_context(
        rc_dir,
        changed_src_files=["src/api.py"],
        exc="TypeError",
        msg="Opts() missing 1 required positional argument: 'width'",
    )
    assert "@dataclass class Opts(width: int, height: int | None=None)" in h_dc

    h_with = build_repair_context(
        rc_dir,
        changed_src_files=["src/api.py"],
        exc="Failed",
        msg="DID NOT RAISE ValueError",
        loc="tests/test_api.py:2",
        stmt="with pytest.raises(ValueError):",
    )
    assert "canon(name: str, *, validate: bool=False)" in h_with


def test_v36_closure_repr_no_false_diff_not_asserted(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    mod = repo / "pkg" / "fac.py"
    mod.write_text(
        "def make_getter(flag: bool):\n"
        "    def __inner_getter(x: int) -> int:\n"
        "        return x + 1\n"
        "    return __inner_getter\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    mod.write_text(
        "def make_getter(flag: bool):\n"
        "    def __inner_getter(x: int) -> int:\n"
        "        return x + (2 if flag else 1)\n"
        "    return __inner_getter\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_fac.py").write_text(
        "from pkg.fac import make_getter\n\n"
        "def test_weak_closure() -> None:\n"
        "    g = make_getter(False)\n"
        "    assert callable(g)\n"
        "    assert g(1) == 2\n",
        encoding="utf-8",
    )
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral")
    try:
        res = pool.verify(analyze_repo_diff(repo))
        assert res["verdict"] == "WEAK_ORACLE"
        assert "DIFF_NOT_ASSERTED" not in res["counterfactual_diff"]
        assert "SAME_OUTPUT" in res["counterfactual_diff"]
        assert "0x" not in res["counterfactual_diff"]
    finally:
        pool.close()


def test_v36_mixed_diff_blocks_false_pass_on_added_helper(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    mod = repo / "pkg" / "quote_mod.py"
    mod.write_text(
        "def quote(s: str) -> str:\n"
        "    if '%' in s:\n"
        "        return s.replace('%', '%25')\n"
        "    return s\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    mod.write_text(
        "def is_safe(s: str) -> bool:\n"
        "    return '%' not in s\n\n"
        "def quote(s: str) -> str:\n"
        "    if is_safe(s):\n"
        "        return s\n"
        "    return s.replace('%', '%25')\n",
        encoding="utf-8",
    )
    tf = repo / "tests" / "test_quote.py"
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral")
    try:
        tf.write_text(
            "from pkg.quote_mod import quote\n\n"
            "def test_quote_weak() -> None:\n"
            "    from pkg.quote_mod import is_safe\n"
            "    assert is_safe('abc') is True\n"
            "    assert quote('abc') == 'abc'\n",
            encoding="utf-8",
        )
        analysis = analyze_repo_diff(repo)
        assert analysis.diff_kind == "MIXED"
        r_weak = pool.verify(analysis)
        assert r_weak["verdict"] == "WEAK_ORACLE"
        assert "MIXED_DIFF_MODIFIED_NOT_CAUGHT" in r_weak["reason"]
        assert "is_safe" in r_weak["reason"]
        assert "is_safe" not in r_weak.get("counterfactual_diff", "")

        mod.write_text(
            "def is_safe(s: str) -> bool:\n"
            "    return ' ' not in s\n\n"
            "def quote(s: str) -> str:\n"
            "    if is_safe(s):\n"
            "        return s\n"
            "    return s.replace(' ', '%20')\n",
            encoding="utf-8",
        )
        tf.write_text(
            "from pkg.quote_mod import quote\n\n"
            "def test_quote_strong() -> None:\n"
            "    assert quote('a b') == 'a%20b'\n"
            "    assert quote('abc') == 'abc'\n",
            encoding="utf-8",
        )
        r_pass = pool.verify(analyze_repo_diff(repo))
        assert r_pass["old_catch_valid"] is True
        assert r_pass["verdict"] in ("PASS", "WARN")
        assert "CAUGHT_HEAD_DIFF" in r_pass["reason"]
    finally:
        pool.close()


def test_v36_did_not_raise_returned_hint_hot_and_cold(tmp_path: Path) -> None:
    # Hot Tier A
    repo_a = _init_repo(tmp_path / "hot")
    mod_a = repo_a / "pkg" / "val_a.py"
    mod_a.write_text(
        "class CustomError(Exception):\n    pass\n\ndef check(v: str):\n    return v\n",
        encoding="utf-8",
    )
    _git(repo_a, "add", ".")
    _git(repo_a, "commit", "-q", "-m", "base")
    mod_a.write_text(
        "class CustomError(Exception):\n    pass\n\n"
        "def check(v: str):\n"
        "    if v == 'bad':\n"
        "        return CustomError('bad')\n"
        "    return {'ok': v}\n",
        encoding="utf-8",
    )
    tf_a = repo_a / "tests" / "test_val_a.py"
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral")
    try:
        tf_a.write_text(
            "import pytest\nfrom pkg.val_a import CustomError, check\n\n"
            "def test_exc() -> None:\n"
            "    with pytest.raises(CustomError):\n"
            "        check('bad')\n",
            encoding="utf-8",
        )
        r_exc = pool.verify(analyze_repo_diff(repo_a))
        assert r_exc["verdict"] == "FAIL"
        assert "CustomError" in r_exc["returned_hint"]
        assert "returned exception object instead of raising" in r_exc["returned_hint"]
        assert "returned=" in format_delta_dsl(r_exc)

        tf_a.write_text(
            "import pytest\nfrom pkg.val_a import CustomError, check\n\n"
            "def test_dict() -> None:\n"
            "    with pytest.raises(CustomError):\n"
            "        check('ok')\n",
            encoding="utf-8",
        )
        r_dict = pool.verify(analyze_repo_diff(repo_a))
        assert r_dict["verdict"] == "FAIL"
        assert "-> dict:" in r_dict["returned_hint"]
    finally:
        pool.close()

    # Cold Tier C
    repo_c = _init_repo(tmp_path / "cold")
    mod_c = repo_c / "pkg" / "val_c.py"
    mod_c.write_text(
        "def _wrap(fn):\n    return fn\n\n"
        "class CustomError(Exception):\n    pass\n\n"
        "def check_c(v: str):\n    return v\n",
        encoding="utf-8",
    )
    _git(repo_c, "add", ".")
    _git(repo_c, "commit", "-q", "-m", "base")
    mod_c.write_text(
        "def _wrap(fn):\n    return fn\n\n"
        "class CustomError(Exception):\n    pass\n\n"
        "@_wrap\n"
        "def check_c(v: str):\n"
        "    if v == 'bad':\n"
        "        return CustomError('bad_c')\n"
        "    return v\n",
        encoding="utf-8",
    )
    (repo_c / "tests" / "test_val_c.py").write_text(
        "import pytest\nfrom pkg.val_c import CustomError, check_c\n\n"
        "def test_exc_c() -> None:\n"
        "    with pytest.raises(CustomError):\n"
        "        check_c('bad')\n",
        encoding="utf-8",
    )
    pool_c = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral_c")
    try:
        a_c = analyze_repo_diff(repo_c)
        assert a_c.tier == "C"
        r_c = pool_c.verify(a_c)
        assert r_c["verdict"] == "FAIL"
        assert "CustomError" in r_c["returned_hint"]
        assert "returned exception object instead of raising" in r_c["returned_hint"]
    finally:
        pool_c.close()


def test_v36_tier_c_parallel_pass_fail_cancel_and_unreached(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    mod = repo / "pkg" / "tc.py"
    mod.write_text(
        "def _id(fn):\n    return fn\n\n"
        "@_id\n"
        "def compute(x: int) -> int:\n"
        "    if x > 10:\n"
        "        return x + 1\n"
        "    return x\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    mod.write_text(
        "def _id(fn):\n    return fn\n\n"
        "@_id\n"
        "def compute(x: int) -> int:\n"
        "    if x > 10:\n"
        "        return x + 2\n"
        "    return x\n",
        encoding="utf-8",
    )
    tf = repo / "tests" / "test_tc.py"
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral")
    try:
        # 1. Tier C PASS (standby cold_once + parallel OLD)
        tf.write_text(
            "from pkg.tc import compute\n\ndef test_big() -> None:\n    assert compute(11) == 13\n",
            encoding="utf-8",
        )
        a_pass = analyze_repo_diff(repo)
        assert a_pass.tier == "C"
        r_pass = pool.verify(a_pass)
        assert r_pass["verdict"] == "PASS"
        assert r_pass["reason"] == "CAUGHT_HEAD_DIFF"

        # 2. Tier C FAIL cleanly cancels OLD
        tf.write_text(
            "from pkg.tc import compute\n\n"
            "def test_fail() -> None:\n"
            "    assert compute(11) == 999\n",
            encoding="utf-8",
        )
        r_fail = pool.verify(analyze_repo_diff(repo))
        assert r_fail["verdict"] == "FAIL"
        assert r_fail["reason"] == "BASELINE_FAILED"

        # 3. Tier C WEAK_ORACLE UNREACHED suppresses unreached mutants
        tf.write_text(
            "from pkg.tc import compute\n\ndef test_small() -> None:\n    assert compute(1) == 1\n",
            encoding="utf-8",
        )
        r_unreached = pool.verify(analyze_repo_diff(repo))
        assert r_unreached["verdict"] == "WEAK_ORACLE"
        assert r_unreached["diff_hit_total"] == 0
        assert r_unreached["total_mutants"] == 0
        assert r_unreached["mutants"] == []
        assert "UNREACHED" in r_unreached["diff_cov"]
    finally:
        pool.close()


def test_v36_capsys_fixture_works_hot_and_cold(tmp_path: Path) -> None:
    # Hot Tier A
    repo_a = _init_repo(tmp_path / "hot")
    mod_a = repo_a / "pkg" / "printer.py"
    mod_a.write_text(
        "def emit(msg: str) -> None:\n    print('old:' + msg)\n",
        encoding="utf-8",
    )
    _git(repo_a, "add", ".")
    _git(repo_a, "commit", "-q", "-m", "base")
    mod_a.write_text(
        "def emit(msg: str) -> None:\n    print('new:' + msg)\n",
        encoding="utf-8",
    )
    (repo_a / "tests" / "test_printer.py").write_text(
        "from pkg.printer import emit\n\n"
        "def test_emit_capsys(capsys) -> None:\n"
        "    emit('hi')\n"
        "    assert capsys.readouterr().out == 'new:hi\\n'\n",
        encoding="utf-8",
    )
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "n_hot")
    try:
        a_hot = analyze_repo_diff(repo_a)
        assert a_hot.tier == "A"
        r_hot = pool.verify(a_hot)
        assert r_hot["verdict"] == "PASS"
        assert r_hot["reason"] == "CAUGHT_HEAD_DIFF"
    finally:
        pool.close()

    # Cold Tier C
    repo_c = _init_repo(tmp_path / "cold")
    mod_c = repo_c / "pkg" / "printer_c.py"
    mod_c.write_text(
        "def _id(fn):\n    return fn\n\n"
        "@_id\n"
        "def emit_c(msg: str) -> None:\n    print('old:' + msg)\n",
        encoding="utf-8",
    )
    _git(repo_c, "add", ".")
    _git(repo_c, "commit", "-q", "-m", "base")
    mod_c.write_text(
        "def _id(fn):\n    return fn\n\n"
        "@_id\n"
        "def emit_c(msg: str) -> None:\n    print('new:' + msg)\n",
        encoding="utf-8",
    )
    (repo_c / "tests" / "test_printer_c.py").write_text(
        "from pkg.printer_c import emit_c\n\n"
        "def test_emit_capsys_c(capsys) -> None:\n"
        "    emit_c('hi')\n"
        "    assert capsys.readouterr().out == 'new:hi\\n'\n",
        encoding="utf-8",
    )
    pool_c = DaemonPool(sys.executable, neutral_dir=tmp_path / "n_cold")
    try:
        a_cold = analyze_repo_diff(repo_c)
        assert a_cold.tier == "C"
        r_cold = pool_c.verify(a_cold)
        assert r_cold["verdict"] == "PASS"
        assert r_cold["reason"] == "CAUGHT_HEAD_DIFF"
    finally:
        pool_c.close()


def test_nested_git_repo_hot_session_isolates_rootdir_and_conftest_fixtures(
    tmp_path: Path,
) -> None:
    outer = tmp_path / "outer"
    outer.mkdir()
    (outer / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n',
        encoding="utf-8",
    )
    _git(outer, "init", "-q")
    _git(outer, "config", "user.email", "t@dg.local")
    _git(outer, "config", "user.name", "DG")
    _git(outer, "add", ".")
    _git(outer, "commit", "-q", "-m", "outer")

    inner = _init_repo(outer / "inner")
    (inner / "pkg" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (inner / "tests" / "conftest.py").write_text(
        "import pytest\n\n@pytest.fixture\ndef base_num() -> int:\n    return 5\n",
        encoding="utf-8",
    )
    _git(inner, "add", ".")
    _git(inner, "commit", "-q", "-m", "inner")

    (inner / "pkg" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b + 1\n",
        encoding="utf-8",
    )
    (inner / "tests" / "test_calc.py").write_text(
        "from pkg.calc import add\n\n"
        "def test_missing_fix(no_such_fix: int) -> None:\n"
        "    assert add(no_such_fix, 1) == 2\n",
        encoding="utf-8",
    )
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral", idle_timeout_sec=None)
    try:
        res = pool.verify(analyze_repo_diff(inner), timeout_sec=10.0)
        assert res["verdict"] == "FAIL"
        assert res["nodeid"] == "tests/test_calc.py::test_missing_fix"
        dsl = format_delta_dsl(res)
        assert "FIXTURES(tests/conftest.py): base_num(function)" in dsl
    finally:
        pool.close()


def test_tier_b_old_added_imports_isolation_and_non_pep563_annotations(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    mod = repo / "pkg" / "ann.py"
    mod.write_text(
        "from math import floor\n\ndef compute(x: int) -> int:\n    return floor(x) + 1\n",
        encoding="utf-8",
    )
    tf = repo / "tests" / "test_ann.py"
    tf.write_text(
        "import pkg.ann as ann\n\ndef test_base() -> None:\n    assert ann.compute(2) == 3\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    # Tier B change: remove `from math import floor`, add param `step: int = 2` (no PEP 563)
    mod.write_text(
        "def compute(x: int, step: int = 2) -> int:\n    return x + step\n",
        encoding="utf-8",
    )
    tf.write_text(
        "import pkg.ann as ann\n\n"
        "def test_new_isolated() -> None:\n"
        "    assert not hasattr(ann, 'floor')\n"
        "    assert ann.compute.__annotations__['x'] is int\n"
        "    assert ann.compute(2) == 4\n",
        encoding="utf-8",
    )
    pool = DaemonPool(sys.executable, neutral_dir=tmp_path / "neutral", idle_timeout_sec=None)
    try:
        a = analyze_repo_diff(repo)
        assert a.tier == "B"
        res = pool.verify(a, timeout_sec=10.0)
        assert res["verdict"] == "PASS", format_delta_dsl(res)
    finally:
        pool.close()


def test_daemon_pool_concurrent_io_lock_devnull_stderr_and_cache_cleanup(
    tmp_path: Path,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from diffguard.daemon_pool import _spawn_popen_kwargs

    assert _spawn_popen_kwargs(tmp_path, {})["stderr"] == subprocess.DEVNULL

    repo = _init_repo(tmp_path)
    (repo / "pkg" / "conc.py").write_text(
        "def inc(x: int) -> int:\n    return x + 1\n", encoding="utf-8"
    )
    (repo / "tests" / "test_conc.py").write_text(
        "from pkg.conc import inc\n\ndef test_ok() -> None:\n    assert inc(1) == 2\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    (repo / "pkg" / "conc.py").write_text(
        "def inc(x: int) -> int:\n    return x + 2\n", encoding="utf-8"
    )
    (repo / "tests" / "test_conc.py").write_text(
        "from pkg.conc import inc\n\n"
        "def test_ok() -> None:\n    assert inc(1) == 3\n\n"
        "def test_two() -> None:\n    assert inc(4) == 6\n",
        encoding="utf-8",
    )
    neutral = tmp_path / "neutral"
    pool = DaemonPool(sys.executable, neutral_dir=neutral, idle_timeout_sec=None)
    try:
        analysis = analyze_repo_diff(repo)
        # Warm active worker first so concurrent threads contend on the same _WorkerProc._io_lock
        first = pool.verify(analysis, timeout_sec=10.0)
        assert first["verdict"] == "PASS"
        with ThreadPoolExecutor(max_workers=4) as ex:
            results = list(ex.map(lambda _: pool.verify(analysis, timeout_sec=10.0), range(4)))
        assert all(r["verdict"] == "PASS" for r in results)
    finally:
        pool.close()
    assert list(neutral.glob("cache_*")) == []
