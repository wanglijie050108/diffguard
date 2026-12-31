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


def test_git_spawn_counts_and_two_tier_cache_invalidation(
    tmp_path: Path, monkeypatch: object
) -> None:
    import pytest

    from diffguard import diff_ast

    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    diff_ast.clear_diff_caches()
    repo = _init_repo(tmp_path)
    for i in range(5):
        (repo / "pkg" / f"m{i}.py").write_text(
            f"def f{i}(x: int) -> int:\n    return x + {i}\n", encoding="utf-8"
        )
    (repo / "tests" / "helpers.py").write_text("VAL = 1\n", encoding="utf-8")
    (repo / "tests" / "conftest.py").write_text("import pytest\n", encoding="utf-8")
    (repo / "tests" / "test_m0.py").write_text(
        "from pkg.m0 import f0\n\ndef test_base() -> None:\n    assert f0(1) == 1\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    # Modify all 5 source files + leaf test
    for i in range(5):
        (repo / "pkg" / f"m{i}.py").write_text(
            f"def f{i}(x: int) -> int:\n    return x + {i + 1}\n", encoding="utf-8"
        )
    (repo / "tests" / "test_m0.py").write_text(
        "from pkg.m0 import f0\n\ndef test_base() -> None:\n    assert f0(1) == 2\n",
        encoding="utf-8",
    )

    real_run = subprocess.run
    calls: list[list[str]] = []

    def _spy_run(
        cmd: list[str], *args: object, **kwargs: object
    ) -> subprocess.CompletedProcess[object]:
        if cmd and cmd[0] == "git":
            calls.append(list(cmd))
        return real_run(cmd, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(diff_ast.subprocess, "run", _spy_run)

    # Cold path with 5 changed .py files -> <= 2 git spawns
    calls.clear()
    a1 = analyze_repo_diff(repo)
    assert len(calls) <= 2, f"Expected <=2 cold git spawns, got {len(calls)}: {calls}"
    assert len(a1.changed_src_files) == 5
    assert a1.added_test_nodeids == ["tests/test_m0.py::test_base"]
    assert len(diff_ast._SRC_DIFF_CACHE) == 1

    # Turn-2 leaf test edit -> EXACTLY 1 git spawn, _SRC_DIFF_CACHE hits, nodeids refresh
    calls.clear()
    (repo / "tests" / "test_m0.py").write_text(
        "from pkg.m0 import f0\n\n"
        "def test_base() -> None:\n    assert f0(1) == 2\n\n"
        "def test_second() -> None:\n    assert f0(2) == 3\n",
        encoding="utf-8",
    )
    a2 = analyze_repo_diff(repo)
    assert len(calls) == 1, f"Expected ==1 Turn-2 git spawn, got {len(calls)}: {calls}"
    assert "status" in calls[0] and "--porcelain=v2" in calls[0]
    assert set(a2.added_test_nodeids) == {
        "tests/test_m0.py::test_base",
        "tests/test_m0.py::test_second",
    }
    assert len(diff_ast._SRC_DIFF_CACHE) == 1

    # Same-byte-length fast edit on dirty src/ file -> must invalidate cache
    (repo / "pkg" / "m0.py").write_text(
        "def f0(x: int) -> int:\n    return x + 9\n", encoding="utf-8"
    )
    a3 = analyze_repo_diff(repo)
    assert a3.env_fingerprint != a2.env_fingerprint
    assert len(diff_ast._SRC_DIFF_CACHE) == 2

    # tests/conftest.py edit -> must invalidate cache
    (repo / "tests" / "conftest.py").write_text("import pytest\nX = 1\n", encoding="utf-8")
    a4 = analyze_repo_diff(repo)
    assert a4.env_fingerprint != a3.env_fingerprint

    # tests/helpers.py (non-test helper in tests/) edit -> must invalidate cache
    (repo / "tests" / "helpers.py").write_text("VAL = 2\n", encoding="utf-8")
    a5 = analyze_repo_diff(repo)
    assert a5.env_fingerprint != a4.env_fingerprint

    # git add under staged=True -> must rotate fingerprint
    fp_st0 = compute_env_fingerprint(repo, staged=True)
    _git(repo, "add", "pkg/m0.py")
    assert compute_env_fingerprint(repo, staged=True) != fp_st0

    # git commit -> must rotate fingerprint (stage all so repo returns clean)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "second")
    a6 = analyze_repo_diff(repo)
    assert a6.env_fingerprint != a5.env_fingerprint
    assert a6.tier == "NONE"


def test_parity_edge_cases_and_worktree(tmp_path: Path) -> None:
    from diffguard import diff_ast

    diff_ast.clear_diff_caches()
    (tmp_path / "main").mkdir()
    repo = _init_repo(tmp_path / "main")
    (repo / "pkg" / "keep.py").write_text("def k() -> int:\n    return 1\n", encoding="utf-8")
    (repo / "pkg" / "drop.py").write_text("def d() -> int:\n    return 2\n", encoding="utf-8")
    (repo / "pkg" / "noop.py").write_text("def n() -> int:\n    return 3\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "c1")

    (repo / "pkg" / "keep.py").write_text("def k() -> int:\n    return 10\n", encoding="utf-8")
    _git(repo, "add", "pkg/keep.py")
    _git(repo, "commit", "-q", "-m", "c2")

    # base_ref="HEAD~1"
    a_prev = analyze_repo_diff(repo, base_ref="HEAD~1")
    assert a_prev.changed_src_files == ["pkg/keep.py"]
    assert a_prev.diff_kind == "MODIFIED_ONLY"

    # Staged-then-reverted no-op file is dropped in unstaged analysis
    (repo / "pkg" / "noop.py").write_text("def n() -> int:\n    return 33\n", encoding="utf-8")
    _git(repo, "add", "pkg/noop.py")
    (repo / "pkg" / "noop.py").write_text("def n() -> int:\n    return 3\n", encoding="utf-8")
    assert analyze_repo_diff(repo, staged=False).tier == "NONE"
    assert analyze_repo_diff(repo, staged=True).changed_src_files == ["pkg/noop.py"]
    _git(repo, "reset", "-q", "HEAD", "--", "pkg/noop.py")

    # Deleted tracked file -> Tier C, MODIFIED_ONLY
    (repo / "pkg" / "drop.py").unlink()
    a_del = analyze_repo_diff(repo)
    assert a_del.tier == "C"
    assert a_del.diff_kind == "MODIFIED_ONLY"
    assert a_del.patches[0].old_exists is True
    assert a_del.patches[0].new_exists is False

    # Staged-deleted file works without reading disk
    _git(repo, "add", "-u")
    a_sdel = analyze_repo_diff(repo, staged=True)
    assert a_sdel.changed_src_files == ["pkg/drop.py"]
    assert a_sdel.diff_kind == "MODIFIED_ONLY"

    # git worktree add repo
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-d", str(wt), "HEAD")
    try:
        (wt / "pkg" / "keep.py").write_text("def k() -> int:\n    return 99\n", encoding="utf-8")
        (wt / "tests").mkdir(exist_ok=True)
        (wt / "tests" / "test_wt.py").write_text(
            "from pkg.keep import k\n\ndef test_wt() -> None:\n    assert k() == 99\n",
            encoding="utf-8",
        )
        a_wt = analyze_repo_diff(wt)
        assert a_wt.tier == "A"
        assert a_wt.changed_src_files == ["pkg/keep.py"]
        assert a_wt.added_test_nodeids == ["tests/test_wt.py::test_wt"]
    finally:
        _git(repo, "worktree", "remove", "--force", str(wt))


def test_diff_kind_classification(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "pkg" / "mod.py").write_text(
        '__all__ = ["orig"]\n\ndef orig(x: int) -> int:\n    return x\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    assert analyze_repo_diff(repo).diff_kind == "NONE"

    # Adding import + __all__ extension + new function -> PURELY_ADDITIVE
    (repo / "pkg" / "mod.py").write_text(
        "import os\n\n"
        '__all__ = ["orig", "new_helper"]\n\n'
        "def orig(x: int) -> int:\n    return x\n\n"
        "def new_helper(x: int) -> int:\n    return x + len(os.sep)\n",
        encoding="utf-8",
    )
    a_add = analyze_repo_diff(repo)
    assert a_add.diff_kind == "PURELY_ADDITIVE"

    # Modifying existing function + adding new function -> MIXED
    (repo / "pkg" / "mod.py").write_text(
        "import os\n\n"
        '__all__ = ["orig", "new_helper"]\n\n'
        "def orig(x: int) -> int:\n    return x + 1\n\n"
        "def new_helper(x: int) -> int:\n    return x + len(os.sep)\n",
        encoding="utf-8",
    )
    a_mix = analyze_repo_diff(repo)
    assert a_mix.diff_kind == "MIXED"

    # Modifying existing function only -> MODIFIED_ONLY
    (repo / "pkg" / "mod.py").write_text(
        '__all__ = ["orig"]\n\ndef orig(x: int) -> int:\n    return x + 2\n',
        encoding="utf-8",
    )
    assert analyze_repo_diff(repo).diff_kind == "MODIFIED_ONLY"


def test_property_setter_and_overload_classification(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    mod = repo / "pkg" / "desc.py"
    mod.write_text(
        "from typing import overload\n\n"
        "@overload\n"
        "def echo(x: int) -> int: ...\n"
        "@overload\n"
        "def echo(x: str) -> str: ...\n"
        "def echo(x: int | str) -> int | str:\n"
        "    return x\n\n"
        "class Box:\n"
        "    def __init__(self, v: int) -> None:\n"
        "        self._v = v\n"
        "    @property\n"
        "    def val(self) -> int:\n"
        "        return self._v\n"
        "    @val.setter\n"
        "    def val(self, n: int) -> None:\n"
        "        self._v = n\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    # Editing @property getter (with unchanged @val.setter) must be caught as Tier C
    mod.write_text(
        "from typing import overload\n\n"
        "@overload\n"
        "def echo(x: int) -> int: ...\n"
        "@overload\n"
        "def echo(x: str) -> str: ...\n"
        "def echo(x: int | str) -> int | str:\n"
        "    return x\n\n"
        "class Box:\n"
        "    def __init__(self, v: int) -> None:\n"
        "        self._v = v\n"
        "    @property\n"
        "    def val(self) -> int:\n"
        "        return self._v + 1\n"
        "    @val.setter\n"
        "    def val(self, n: int) -> None:\n"
        "        self._v = n\n",
        encoding="utf-8",
    )
    a_prop = analyze_repo_diff(repo)
    assert a_prop.tier == "C"
    assert a_prop.diff_kind == "MODIFIED_ONLY"
    assert any("DUPLICATE_OR_DESCRIPTOR_FN(Box.val)" in r for r in a_prop.reasons)
    assert a_prop.patches[0].changed_lines

    # Editing only the real implementation of an @overload function stays Tier A
    mod.write_text(
        "from typing import overload\n\n"
        "@overload\n"
        "def echo(x: int) -> int: ...\n"
        "@overload\n"
        "def echo(x: str) -> str: ...\n"
        "def echo(x: int | str) -> int | str:\n"
        "    return x if isinstance(x, str) else x + 1\n\n"
        "class Box:\n"
        "    def __init__(self, v: int) -> None:\n"
        "        self._v = v\n"
        "    @property\n"
        "    def val(self) -> int:\n"
        "        return self._v\n"
        "    @val.setter\n"
        "    def val(self, n: int) -> None:\n"
        "        self._v = n\n",
        encoding="utf-8",
    )
    a_ov = analyze_repo_diff(repo)
    assert a_ov.tier == "A"
    assert a_ov.patches[0].tier_a_funcs == [{"cls": None, "name": "echo"}]


def test_invalid_base_ref_and_non_git_dir_raise_value_error(
    tmp_path: Path, monkeypatch: object
) -> None:
    import pytest

    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    valid_dir = tmp_path / "valid_repo"
    valid_dir.mkdir()
    repo = _init_repo(valid_dir)
    (repo / "pkg" / "a.py").write_text("X = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    with pytest.raises(ValueError, match="Invalid base_ref"):
        analyze_repo_diff(repo, base_ref="nonexistent-ref-xyz")

    non_git = tmp_path / "plain_dir"
    non_git.mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    with pytest.raises(ValueError, match="Not a valid Git repository"):
        analyze_repo_diff(non_git)


def test_is_src_module_excludes_non_source_dirs_and_top_scripts() -> None:
    from diffguard.diff_ast import _is_src_module

    assert _is_src_module("pkg/core.py") is True
    assert _is_src_module("src/pkg/core.py") is True
    assert _is_src_module("app.py") is True

    for excluded in (
        "tests/helper.py",
        "test/helper.py",
        "testing/util.py",
        "benchmarks/run.py",
        "scripts/gen.py",
        "docs/conf.py",
        "examples/demo.py",
        "setup.py",
        "noxfile.py",
        "conftest.py",
        "pkg/conftest.py",
        "pkg/test_unit.py",
    ):
        assert _is_src_module(excluded) is False, f"Expected excluded: {excluded}"
