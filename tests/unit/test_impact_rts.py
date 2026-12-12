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
