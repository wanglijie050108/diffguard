"""Unit tests for Module 1: tree-sitter parser, NetworkX call graph, coverage map, and RTS."""

import subprocess
from pathlib import Path

from diffguard.diff_engine import enrich_file_diffs, parse_repo_diff
from diffguard.impact import (
    CallGraphEngine,
    CoverageMapIndex,
    ImpactSelector,
    PythonTreeSitterParser,
)


def test_tree_sitter_extracts_symbols_and_calls() -> None:
    src = """class Cart:
    def total(self, price: int) -> int:
        return apply_tax(price)

def apply_tax(x: int) -> int:
    return x + 1
"""
    parser = PythonTreeSitterParser()
    symbols = parser.extract_symbols(src, "src/cart.py")
    names = {s.qualified_name for s in symbols}
    assert {"Cart", "Cart.total", "apply_tax"} <= names

    calls = parser.extract_calls(src, "src/cart.py")
    assert any(
        c.caller_id == "src/cart.py::Cart.total" and c.callee_name == "apply_tax" for c in calls
    )


def test_call_graph_reverse_bfs_with_cycle_and_depth_limit(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "core.py").write_text(
        "def leaf(x):\n    return x + 1\n"
        "def cycle_a(x):\n    return cycle_b(x)\n"
        "def cycle_b(x):\n    return cycle_a(x) + leaf(x)\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_core.py").write_text(
        "from src.core import cycle_a\n"
        "def test_cycle():\n    assert cycle_a(1) or True\n"
        "def test_unrelated():\n    assert 1 == 1\n",
        encoding="utf-8",
    )

    cg = CallGraphEngine()
    cg.build(tmp_path)

    # Incremental cache file created
    assert CallGraphEngine.default_cache_path(tmp_path).is_file()

    # Reverse BFS from leaf -> cycle_b -> cycle_a -> test_cycle (3 hops), handles cycle safely
    hits = cg.reverse_bfs(["src/core.py::leaf"], max_depth=4)
    assert "tests/test_core.py::test_cycle" in hits
    assert "tests/test_core.py::test_unrelated" not in hits

    # Depth 1 should not reach 3-hop test_cycle
    shallow = cg.reverse_bfs(["src/core.py::leaf"], max_depth=1)
    assert "tests/test_core.py::test_cycle" not in shallow


def test_hybrid_rts_dynamic_coverage_and_fallbacks(tmp_path: Path) -> None:
    def _git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    _git("init")
    _git("config", "user.email", "test@example.com")
    _git("config", "user.name", "Tester")

    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "src" / "service.py").write_text(
        "def alpha(x: int) -> int:\n"
        "    return x * 2\n\n"
        "def beta(x: int) -> int:\n"
        "    return x + 10\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_service.py").write_text(
        "from src.service import alpha, beta\n\n"
        "def test_alpha():\n"
        "    assert alpha(3) == 6\n\n"
        "def test_beta():\n"
        "    assert beta(3) == 13\n",
        encoding="utf-8",
    )
    _git("add", ".")
    _git("commit", "-m", "base")

    # Build real dynamic coverage map + static call graph
    cg = CallGraphEngine()
    cg.build(tmp_path)
    cov_idx = CoverageMapIndex.run_and_build(tmp_path, src_dir="src")
    assert len(cov_idx.all_tests) == 2

    # Modify ONLY alpha -> RTS should select ONLY test_alpha (50% reduction!)
    (tmp_path / "src" / "service.py").write_text(
        "def alpha(x: int) -> int:\n"
        "    return x * 3\n\n"
        "def beta(x: int) -> int:\n"
        "    return x + 10\n",
        encoding="utf-8",
    )
    _git("add", ".")
    _git("commit", "-m", "modify alpha")

    diffs = enrich_file_diffs(tmp_path, parse_repo_diff(tmp_path, "HEAD~1", "HEAD"))
    selector = ImpactSelector(call_graph=cg, coverage_index=cov_idx)
    res = selector.select(tmp_path, diffs, head_ref="HEAD")

    assert res.fallback_full_run is False
    assert res.selected_tests == ["tests/test_service.py::test_alpha"]
    assert res.reduction_ratio == 0.5

    # Fallback Rule 1: Critical config change (conftest.py)
    (tmp_path / "tests" / "conftest.py").write_text("# shared fixture\n", encoding="utf-8")
    _git("add", ".")
    _git("commit", "-m", "add conftest")
    cfg_diffs = enrich_file_diffs(tmp_path, parse_repo_diff(tmp_path, "HEAD~1", "HEAD"))
    res_fb1 = selector.select(tmp_path, cfg_diffs, head_ref="HEAD")
    assert res_fb1.fallback_full_run is True
    assert "conftest.py" in (res_fb1.fallback_reason or "")

    # Fallback Rule 3: Missing coverage index
    selector_no_cov = ImpactSelector(call_graph=cg, coverage_index=None)
    res_fb3 = selector_no_cov.select(tmp_path, diffs, head_ref="HEAD")
    assert res_fb3.fallback_full_run is True


def test_selector_drops_deselected_static_tests_when_authoritative_list_present(
    tmp_path: Path,
) -> None:
    """Regression test from pallets/click: deselected static tests must not cause exit code 4."""
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "mod.py").write_text("def calc(x: int) -> int:\n    return x + 1\n")
    (tmp_path / "tests" / "test_mod.py").write_text(
        "from src.mod import calc\n"
        "def test_active():\n    assert calc(1) == 2\n"
        "def test_deselected():\n    assert calc(2) == 3\n"
    )
    cg = CallGraphEngine()
    cg.build(tmp_path)

    # Simulate pytest --collect-only returning only test_active[a] (test_deselected deselected)
    cov_idx = CoverageMapIndex(
        line_to_tests={"src/mod.py": {2: ["tests/test_mod.py::test_active[a]"]}},
        all_tests=["tests/test_mod.py::test_active[a]"],
    )
    selector = ImpactSelector(call_graph=cg, coverage_index=cov_idx)

    from diffguard.models.diff import ChangedSymbol, ChangeType, FileDiff

    diffs = [
        FileDiff(
            file_path="src/mod.py",
            change_type=ChangeType.MODIFIED,
            added_lines=[2],
            changed_symbols=[
                ChangedSymbol(
                    file_path="src/mod.py",
                    symbol_name="calc",
                    symbol_type="function",
                    start_line=1,
                    end_line=2,
                    changed_lines=[2],
                    change_type=ChangeType.MODIFIED,
                )
            ],
        )
    ]
    res = selector.select(tmp_path, diffs)
    assert res.selected_tests == ["tests/test_mod.py::test_active[a]"]
    assert "tests/test_mod.py::test_deselected" not in res.selected_tests


def test_clean_context_test_id_preserves_pipe_in_parametrize_id() -> None:
    """Regression test from pallets/click `[TEXT|INTEGER]|run` dynamic context."""
    from diffguard.impact.coverage_map import _clean_context_test_id

    raw = "tests/test_options.py::test_choice[choices4-[TEXT|INTEGER]]|run"
    assert (
        _clean_context_test_id(raw) == "tests/test_options.py::test_choice[choices4-[TEXT|INTEGER]]"
    )


def test_import_scoped_call_graph_disambiguates_homonyms_and_filters_dict_get_noise(
    tmp_path: Path,
) -> None:
    (tmp_path / "src" / "auth").mkdir(parents=True)
    (tmp_path / "src" / "pay").mkdir(parents=True)
    (tmp_path / "tests").mkdir()

    (tmp_path / "src" / "auth" / "service.py").write_text(
        "def parse(token: str) -> str:\n    return token.strip()\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "pay" / "service.py").write_text(
        "def parse(payload: str) -> str:\n    return payload.upper()\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "cache.py").write_text(
        "class Cache:\n    def get(self, key: str) -> str:\n        return key\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "conftest.py").write_text(
        "import pytest\nfrom src.cache import Cache\n\n"
        "@pytest.fixture\ndef cache_client():\n    return Cache()\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_auth.py").write_text(
        "from src.auth.service import parse\n\n"
        "def test_auth_parse():\n"
        "    d = {'k': 'v'}\n"
        "    _ = d.get('k')\n"
        "    assert parse(' ok ') == 'ok'\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_cache_user.py").write_text(
        "def test_cache_via_conftest(cache_client):\n    assert cache_client.get('abc') == 'abc'\n",
        encoding="utf-8",
    )

    cg = CallGraphEngine()
    cg.build(tmp_path)

    # Modifying src/auth/service.py::parse must hit ONLY test_auth_parse (NOT test_pay)
    auth_hits = cg.reverse_bfs(["src/auth/service.py::parse"])
    assert "tests/test_auth.py::test_auth_parse" in auth_hits

    pay_hits = cg.reverse_bfs(["src/pay/service.py::parse"])
    assert "tests/test_auth.py::test_auth_parse" not in pay_hits

    # Dict `.get()` in test_auth must NOT link to unimported Cache.get;
    # meanwhile test_cache_user inherits Cache import via conftest.py!
    cache_hits = cg.reverse_bfs(["src/cache.py::Cache.get"])
    assert "tests/test_auth.py::test_auth_parse" not in cache_hits
    assert "tests/test_cache_user.py::test_cache_via_conftest" in cache_hits


def test_index_store_wal_three_tier_lookup_rename_and_test_change_guard(
    tmp_path: Path,
) -> None:
    import sqlite3

    from diffguard.config import DiffGuardConfig
    from diffguard.impact.index_store import IndexStore, sha256_bytes
    from diffguard.models.diff import ChangeType, FileDiff
    from diffguard.sandbox import LocalSandboxRunner

    def _git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    _git("init")
    _git("config", "user.email", "t@e.com")
    _git("config", "user.name", "T")
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    orig_src = "def f(x: int) -> int:\n    y = x + 1\n    return y * 2\n"
    (tmp_path / "src" / "mod.py").write_text(orig_src, encoding="utf-8")
    (tmp_path / "tests" / "test_mod.py").write_text(
        "from src.mod import f\ndef test_f():\n    assert f(2) == 6\n",
        encoding="utf-8",
    )
    _git("add", ".")
    _git("commit", "-m", "base")
    base_sha = sha256_bytes((tmp_path / "src" / "mod.py").read_bytes())

    store = IndexStore(tmp_path)
    conn = sqlite3.connect(str(store.db_path))
    try:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
    finally:
        conn.close()
    assert mode.lower() == "wal"
    assert {
        "file_coverage",
        "test_file_state",
        "dirty_snapshots",
        "test_metrics",
        "index_meta",
    } <= tables

    cfg = DiffGuardConfig(src_dir="src")
    with LocalSandboxRunner(tmp_path, cfg) as sb:
        base_out = sb.run_pytest(collect_coverage=True, cov_target="src")
        assert base_out.coverage_data_path is not None
        store.update_from_coverage_file(
            base_out.coverage_data_path,
            updated_test_files=["tests/test_mod.py"],
            is_clean_baseline=True,
            head_commit="HEAD_BASE_SHA",
        )
    assert store.get_meta("indexed_commit") == "HEAD_BASE_SHA"
    assert store.detect_changed_test_files(["tests/test_mod.py"]) == []

    # Edit 1 (dirty): record dirty snapshot without overwriting H_base or indexed_commit
    edit1_src = "def f(x: int) -> int:\n    y = x + 1\n    z = 0\n    return y * 2\n"
    (tmp_path / "src" / "mod.py").write_text(edit1_src, encoding="utf-8")
    with LocalSandboxRunner(tmp_path, cfg) as sb:
        dirty_out = sb.run_pytest(collect_coverage=True, cov_target="src")
        assert dirty_out.coverage_data_path is not None
        store.update_from_coverage_file(
            dirty_out.coverage_data_path,
            dirty_source_files=["src/mod.py"],
            is_clean_baseline=False,
        )
    assert store.get_meta("indexed_commit") == "HEAD_BASE_SHA"
    assert store._query_blob_coverage("src/mod.py", base_sha)

    # Also edit test file and update with is_clean_baseline=False -> H_base MUST remain intact!
    (tmp_path / "tests" / "test_mod.py").write_text(
        "from src.mod import f\ndef test_f():\n    assert f(3) == 8\n",
        encoding="utf-8",
    )
    assert store.detect_changed_test_files(["tests/test_mod.py"]) == ["tests/test_mod.py"]
    with LocalSandboxRunner(tmp_path, cfg) as sb:
        t_out = sb.run_pytest(tests=["tests/test_mod.py"], collect_coverage=True, cov_target="src")
        assert t_out.coverage_data_path is not None
        store.update_from_coverage_file(
            t_out.coverage_data_path,
            updated_test_files=["tests/test_mod.py"],
            dirty_source_files=["src/mod.py"],
            is_clean_baseline=False,
        )
    assert store._query_blob_coverage("src/mod.py", base_sha)

    # Edit 2 (sequential dirty edit): Tier-2 lookup via dirty_snapshots + difflib
    edit2_src = (
        "# banner comment inserted\n"
        "def f(x: int) -> int:\n"
        "    y = x + 1\n"
        "    z = 0\n"
        "    return y * 2\n"
    )
    (tmp_path / "src" / "mod.py").write_text(edit2_src, encoding="utf-8")
    mapped_t2 = store.lookup_file_coverage(
        FileDiff(file_path="src/mod.py", change_type=ChangeType.MODIFIED, added_lines=[1]),
        base_ref="HEAD",
    )
    assert 1 not in mapped_t2  # Pure inserted line must NOT be guessed
    assert 3 in mapped_t2 and "tests/test_mod.py::test_f" in mapped_t2[3]

    # Rename (Tier-3 lookup via old_path + H_base): clear dirty_snapshots to force Tier 3
    conn = sqlite3.connect(str(store.db_path))
    try:
        conn.execute("DELETE FROM dirty_snapshots")
        conn.commit()
    finally:
        conn.close()
    _git("mv", "src/mod.py", "src/renamed_mod.py")
    (tmp_path / "src" / "renamed_mod.py").write_text(orig_src, encoding="utf-8")
    mapped_t3 = store.lookup_file_coverage(
        FileDiff(
            file_path="src/renamed_mod.py",
            old_path="src/mod.py",
            change_type=ChangeType.MODIFIED,
        ),
        base_ref="HEAD",
    )
    assert 2 in mapped_t3 and "tests/test_mod.py::test_f" in mapped_t3[2]


def test_call_graph_uses_git_ls_files_sqlite_and_skips_unchanged_writes(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import diffguard.impact.call_graph as cg_mod

    def _git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    _git("init")
    _git("config", "user.email", "t@e.com")
    _git("config", "user.name", "T")
    (tmp_path / ".gitignore").write_text("benchmarks/repos/\nignored_dir/\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "benchmarks" / "repos" / "vendor").mkdir(parents=True)
    (tmp_path / "ignored_dir").mkdir()

    (tmp_path / "src" / "app.py").write_text("def run() -> int:\n    return 1\n", encoding="utf-8")
    (tmp_path / "tests" / "test_app.py").write_text(
        "from src.app import run\ndef test_run():\n    assert run() == 1\n", encoding="utf-8"
    )
    (tmp_path / "benchmarks" / "repos" / "vendor" / "noise.py").write_text(
        "def noise() -> int:\n    return 99\n", encoding="utf-8"
    )
    (tmp_path / "ignored_dir" / "skip.py").write_text(
        "def skip() -> int:\n    return 0\n", encoding="utf-8"
    )
    _git("add", ".")
    _git("commit", "-m", "base")

    cg = CallGraphEngine()
    cg.build(tmp_path)
    db_path = CallGraphEngine.default_cache_path(tmp_path)
    assert db_path.name == "index.db"
    assert db_path.is_file()
    assert not (tmp_path / ".diffguard" / "cache" / "graph.json").exists()
    assert cg.last_build_wrote_cache is True
    assert "src/app.py::run" in cg.symbols
    assert not any("noise.py" in k or "skip.py" in k for k in cg.symbols)

    # Second build with 0 changed files must skip SHA256 and skip disk write completely.
    sha_calls = 0
    orig_sha = cg_mod.sha256_bytes

    def _spy_sha(data: bytes) -> str:
        nonlocal sha_calls
        sha_calls += 1
        return orig_sha(data)

    monkeypatch.setattr(cg_mod, "sha256_bytes", _spy_sha)
    mtime_before = db_path.stat().st_mtime_ns
    cg2 = CallGraphEngine()
    cg2.build(tmp_path)
    assert sha_calls == 0
    assert cg2.last_build_wrote_cache is False
    assert db_path.stat().st_mtime_ns == mtime_before


def test_selector_static_only_reports_low_confidence(tmp_path: Path) -> None:
    from diffguard.models.diff import ChangeType, FileDiff

    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "calc.py").write_text("def add(x: int) -> int:\n    return x + 1\n")
    (tmp_path / "tests" / "test_calc.py").write_text(
        "from src.calc import add\ndef test_add():\n    assert add(1) == 2\n"
    )
    cg = CallGraphEngine()
    cg.build(tmp_path)
    sel = ImpactSelector(call_graph=cg, coverage_index=None)
    res = sel.select(
        tmp_path,
        [FileDiff(file_path="src/calc.py", change_type=ChangeType.MODIFIED, added_lines=[2])],
        static_only=True,
    )
    assert res.fallback_full_run is False
    assert res.recall_confidence == "LOW_STATIC_ONLY"
    assert res.selected_tests == ["tests/test_calc.py::test_add"]


def test_call_graph_load_or_build_reuses_memory_cache_for_same_source_hash(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    import pytest

    from diffguard.impact.call_graph import clear_call_graph_mem_cache

    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    clear_call_graph_mem_cache()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "m.py").write_text("def foo():\n    return 1\n", encoding="utf-8")

    build_calls = 0
    orig_build = CallGraphEngine.build

    def _spy_build(self, repo_path, cache_path=None):
        nonlocal build_calls
        build_calls += 1
        return orig_build(self, repo_path, cache_path=cache_path)

    monkeypatch.setattr(CallGraphEngine, "build", _spy_build)

    e1 = CallGraphEngine.load_or_build(tmp_path, source_diff_hash="hash_v1")
    assert build_calls == 1

    e2 = CallGraphEngine.load_or_build(tmp_path, source_diff_hash="hash_v1")
    assert build_calls == 1
    assert e2 is e1

    e3 = CallGraphEngine.load_or_build(tmp_path, source_diff_hash="hash_v2")
    assert build_calls == 2
    assert e3 is not e1


def test_index_store_update_filters_to_target_lines_only(tmp_path: Path) -> None:
    import sqlite3

    from coverage import CoverageData

    from diffguard.impact.index_store import IndexStore
    from diffguard.models.diff import ChangeType, FileDiff

    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    a_py = tmp_path / "src" / "a.py"
    b_py = tmp_path / "src" / "b.py"
    t_py = tmp_path / "tests" / "test_a.py"
    a_py.write_text("x = 1\ny = 2\nz = 3\n", encoding="utf-8")
    b_py.write_text("u = 1\nv = 2\n", encoding="utf-8")
    t_py.write_text("def test_a():\n    assert True\n", encoding="utf-8")

    cov_path = tmp_path / ".coverage"
    cd = CoverageData(basename=str(cov_path))
    cd.set_context("tests/test_a.py::test_a|run")
    cd.add_lines({str(a_py): [1, 2, 3], str(b_py): [1, 2]})
    cd.write()

    store = IndexStore(tmp_path)
    extracted = store.update_from_coverage_file(
        cov_path,
        updated_test_files=["tests/test_a.py"],
        dirty_source_files=["src/a.py"],
        target_lines_by_file={"src/a.py": {2}},
    )
    assert extracted == {"src/a.py": {2: ["tests/test_a.py::test_a"]}}

    conn = sqlite3.connect(str(store.db_path))
    try:
        rows = conn.execute("SELECT rel_path, lineno, test_nodeid FROM file_coverage").fetchall()
    finally:
        conn.close()
    assert rows == [("src/a.py", 2, "tests/test_a.py::test_a")]

    fd = FileDiff(file_path="src/a.py", change_type=ChangeType.MODIFIED, added_lines=[2])
    assert store.lookup_file_coverage(fd) == {2: ["tests/test_a.py::test_a"]}

    # Empty target_lines_by_file skips coverage scanning/writes while keeping test_file_state fresh.
    store2_db = tmp_path / ".diffguard" / "empty_filter.db"
    store2 = IndexStore(tmp_path, db_path=store2_db)
    ext2 = store2.update_from_coverage_file(
        cov_path,
        updated_test_files=["tests/test_a.py"],
        target_lines_by_file={},
    )
    assert ext2 == {}
    conn2 = sqlite3.connect(str(store2_db))
    try:
        cov_cnt = conn2.execute("SELECT COUNT(*) FROM file_coverage").fetchone()[0]
        tf_cnt = conn2.execute("SELECT COUNT(*) FROM test_file_state").fetchone()[0]
    finally:
        conn2.close()
    assert cov_cnt == 0
    assert tf_cnt == 1


def test_index_store_cov_context_false_preserves_existing_rows_and_junit_resolution(
    tmp_path: Path,
) -> None:
    """Updating from a contextless `.coverage` must never wipe valid `file_coverage` rows."""
    import sqlite3

    from coverage import CoverageData

    from diffguard.impact.index_store import (
        IndexStore,
        compute_test_cache_fingerprints,
        resolve_killing_test_location,
    )

    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    src_file = tmp_path / "src" / "a.py"
    test_file = tmp_path / "tests" / "test_a.py"
    src_file.write_text("def a(x):\n    return x + 1\n", encoding="utf-8")
    test_file.write_text(
        "class TestA:\n    def test_one(self):\n        assert True\n",
        encoding="utf-8",
    )

    # First write valid dynamic context rows.
    cov_ctx = tmp_path / ".coverage_with_ctx"
    cd1 = CoverageData(basename=str(cov_ctx))
    cd1.set_context("tests/test_a.py::TestA::test_one|run")
    cd1.add_lines({str(src_file): [2]})
    cd1.write()

    store = IndexStore(tmp_path)
    store.update_from_coverage_file(
        cov_ctx,
        updated_test_files=["tests/test_a.py"],
        target_lines_by_file={"src/a.py": {2}},
    )

    # Second write from a cov_context=False coverage file (empty context only).
    cov_no_ctx = tmp_path / ".coverage_no_ctx"
    cd2 = CoverageData(basename=str(cov_no_ctx))
    cd2.add_lines({str(src_file): [2]})
    cd2.write()
    store.update_from_coverage_file(
        cov_no_ctx,
        updated_test_files=["tests/test_a.py"],
        target_lines_by_file={"src/a.py": {2}},
    )

    conn = sqlite3.connect(str(store.db_path))
    try:
        rows = conn.execute("SELECT rel_path, lineno, test_nodeid FROM file_coverage").fetchall()
    finally:
        conn.close()
    assert rows == [("src/a.py", 2, "tests/test_a.py::TestA::test_one")]

    # JUnit XML dotted classname resolution + AST fingerprint computation
    assert resolve_killing_test_location(tmp_path, "tests.test_a.TestA::test_one[case0]") == (
        "tests/test_a.py",
        "TestA",
        "test_one",
    )
    fp = compute_test_cache_fingerprints(tmp_path, "tests.test_a.TestA::test_one[case0]")
    assert fp is not None
    assert fp[0] == "tests/test_a.py::TestA::test_one"
    assert fp[1] != fp[2]

    # File-level fallback uses whole-file hash conservatively.
    fp_file = compute_test_cache_fingerprints(tmp_path, "tests/test_a.py")
    assert fp_file is not None
    assert fp_file[0] == "tests/test_a.py"
    assert fp_file[1] == fp_file[2]

    # test_metrics prefix counting helper
    store.upsert_test_durations_ms(
        {
            "tests/test_a.py::TestA::test_one": 10,
            "tests/test_a.py::TestA::test_two": 15,
            "tests/test_other.py::test_x": 5,
        }
    )
    assert store.count_test_metrics_for_files(["tests/test_a.py"]) == 2
