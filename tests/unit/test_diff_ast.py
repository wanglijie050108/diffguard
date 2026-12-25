"""Unit tests for DiffGuard v3.0 AST diff classification and env fingerprinting."""

from __future__ import annotations

import subprocess
from pathlib import Path

from diffguard.diff_ast import analyze_repo_diff, compute_env_fingerprint


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _init_repo(tmp_path: Path) -> Path:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@dg.local")
    _git(tmp_path, "config", "user.name", "DG")
    return tmp_path


def test_tier_classification_and_env_fingerprint(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "pkg" / "m.py").write_text(
        "from functools import lru_cache\n\n"
        "def plain(x: int) -> int:\n"
        "    return x + 1\n\n"
        "@lru_cache(maxsize=8)\n"
        "def cached_inc(x: int) -> int:\n"
        "    return x + 1\n",
        encoding="utf-8",
    )
    (repo / "tests" / "conftest.py").write_text(
        "import pytest\n\n@pytest.fixture\ndef base_val() -> int:\n    return 1\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_m.py").write_text(
        "from pkg.m import cached_inc, plain\n\n"
        "def test_ok(base_val: int) -> None:\n"
        "    assert plain(base_val) == 2\n"
        "    assert cached_inc(base_val) == 2\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    fp0 = compute_env_fingerprint(repo)
    # Leaf test edit must NOT rotate env_fingerprint
    (repo / "tests" / "test_m.py").write_text(
        "from pkg.m import cached_inc, plain\n\n"
        "def test_ok(base_val: int) -> None:\n"
        "    assert plain(base_val) == 2\n\n"
        "def test_extra() -> None:\n"
        "    assert plain(2) == 3\n",
        encoding="utf-8",
    )
    assert compute_env_fingerprint(repo) == fp0

    # Body-only plain function change -> Tier A
    (repo / "pkg" / "m.py").write_text(
        "from functools import lru_cache\n\n"
        "def plain(x: int) -> int:\n"
        "    return x + 10\n\n"
        "@lru_cache(maxsize=8)\n"
        "def cached_inc(x: int) -> int:\n"
        "    return x + 1\n",
        encoding="utf-8",
    )
    a_tier = analyze_repo_diff(repo)
    assert a_tier.tier == "A"
    assert a_tier.env_fingerprint != fp0

    # Default parameter change -> Tier B
    (repo / "pkg" / "m.py").write_text(
        "from functools import lru_cache\n\n"
        "def plain(x: int, step: int = 10) -> int:\n"
        "    return x + step\n\n"
        "@lru_cache(maxsize=8)\n"
        "def cached_inc(x: int) -> int:\n"
        "    return x + 1\n",
        encoding="utf-8",
    )
    b_tier = analyze_repo_diff(repo)
    assert b_tier.tier == "B"
    assert "step" in b_tier.added_params

    # Decorated top-level function change -> Tier C
    (repo / "pkg" / "m.py").write_text(
        "from functools import lru_cache\n\n"
        "def plain(x: int) -> int:\n"
        "    return x + 1\n\n"
        "@lru_cache(maxsize=8)\n"
        "def cached_inc(x: int) -> int:\n"
        "    return x + 2\n",
        encoding="utf-8",
    )
    c_tier = analyze_repo_diff(repo)
    assert c_tier.tier == "C"

    # conftest.py edit must rotate env_fingerprint
    fp_src = compute_env_fingerprint(repo)
    (repo / "tests" / "conftest.py").write_text(
        "import pytest\n\n@pytest.fixture\ndef base_val() -> int:\n    return 99\n",
        encoding="utf-8",
    )
    assert compute_env_fingerprint(repo) != fp_src


def test_untracked_new_module_and_test_discovery(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "pkg" / "existing.py").write_text("X = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    (repo / "pkg" / "brand_new_mod.py").write_text(
        "def is_positive(n: int) -> bool:\n    if n > 0:\n        return True\n    return False\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_brand_new_mod.py").write_text(
        "from pkg.brand_new_mod import is_positive\n\n"
        "def test_pos() -> None:\n"
        "    assert is_positive(1) is True\n",
        encoding="utf-8",
    )
    analysis = analyze_repo_diff(repo)
    assert analysis.tier == "C"
    assert analysis.changed_src_files == ["pkg/brand_new_mod.py"]
    assert analysis.added_test_nodeids == ["tests/test_brand_new_mod.py::test_pos"]
    assert "is_positive" in analysis.added_symbols
    assert "brand_new_mod" in analysis.added_modules
    patch = analysis.patches[0]
    assert patch.old_exists is False
    assert patch.new_exists is True
    assert patch.changed_lines == [1, 2, 3, 4]
    assert patch.mutant_targets == [{"cls": None, "name": "is_positive"}]


def test_renamed_module_decomposes_without_renames(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "pkg" / "old_name.py").write_text("def f() -> int:\n    return 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    _git(repo, "mv", "pkg/old_name.py", "pkg/new_name.py")
    analysis = analyze_repo_diff(repo, staged=True)
    assert analysis.tier == "C"
    assert "pkg/old_name.py" in analysis.changed_src_files
    assert "pkg/new_name.py" in analysis.changed_src_files
    by_file = {p.src_file: p for p in analysis.patches}
    assert by_file["pkg/old_name.py"].old_exists is True
    assert by_file["pkg/old_name.py"].new_exists is False
    assert by_file["pkg/new_name.py"].old_exists is False
    assert by_file["pkg/new_name.py"].new_exists is True


def test_runtime_pyproject_change_rotates_fingerprint_and_triggers_tier_c(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\n\n[tool.ruff]\nline-length = 88\n',
        encoding="utf-8",
    )
    (repo / "pkg" / "a.py").write_text("def f() -> int:\n    return 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    fp0 = compute_env_fingerprint(repo)
    # Non-runtime ruff tweak should NOT rotate fingerprint or trigger Tier C
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\n\n[tool.ruff]\nline-length = 100\n',
        encoding="utf-8",
    )
    assert compute_env_fingerprint(repo) == fp0
    assert analyze_repo_diff(repo).tier == "NONE"

    # Runtime pytest config tweak MUST rotate fingerprint & trigger Tier C
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\n\n'
        '[tool.pytest.ini_options]\naddopts = "-q"\n',
        encoding="utf-8",
    )
    assert compute_env_fingerprint(repo) != fp0
    assert analyze_repo_diff(repo).tier == "C"
