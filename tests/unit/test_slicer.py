"""Unit tests for cross-platform static AST micro-slicer (Guardrail 3)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from diffguard.slicer import (
    build_micro_slice,
    find_site_packages_dir,
    static_site_packages_1hop_lookup,
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def test_find_site_packages_cross_platform_layouts(tmp_path: Path) -> None:
    # 1. Windows layout: .venv/Scripts/python.exe -> .venv/Lib/site-packages
    win_root = tmp_path / "win_venv"
    win_sp = win_root / "Lib" / "site-packages"
    win_py = win_root / "Scripts" / "python.exe"
    win_sp.mkdir(parents=True)
    win_py.parent.mkdir(parents=True)
    win_py.write_text("", encoding="utf-8")
    assert find_site_packages_dir(win_py) == win_sp

    # 2. Linux / macOS layout: .venv/bin/python -> .venv/lib/python3.12/site-packages
    nix_root = tmp_path / "nix_venv"
    nix_sp = nix_root / "lib" / "python3.12" / "site-packages"
    nix_py = nix_root / "bin" / "python"
    nix_sp.mkdir(parents=True)
    nix_py.parent.mkdir(parents=True)
    nix_py.write_text("", encoding="utf-8")
    assert find_site_packages_dir(nix_py) == nix_sp

    # 3. 64-bit Linux layout: .venv/bin/python -> .venv/lib64/python3.13/site-packages
    l64_root = tmp_path / "l64_venv"
    l64_sp = l64_root / "lib64" / "python3.13" / "site-packages"
    l64_py = l64_root / "bin" / "python"
    l64_sp.mkdir(parents=True)
    l64_py.parent.mkdir(parents=True)
    l64_py.write_text("", encoding="utf-8")
    assert find_site_packages_dir(l64_py) == l64_sp


def test_static_site_packages_1hop_zero_import(tmp_path: Path) -> None:
    sp = tmp_path / "site-packages"
    pkg = sp / "fakeext"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "types.py").write_text(
        "class ParamType:\n"
        "    def split_envvar_value(self, rv: str) -> list[str]:\n"
        '        """Split an envvar string into values."""\n'
        "        return rv.split(':')\n",
        encoding="utf-8",
    )
    before = set(sys.modules.keys())
    sigs = static_site_packages_1hop_lookup(sp, ["split_envvar_value"], package_hints=("fakeext",))
    after = set(sys.modules.keys())
    assert any("ParamType.split_envvar_value" in s for s in sigs)
    assert "fakeext" not in (after - before)


def test_build_micro_slice_headers_helpers_and_ext_lookup(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pkg" / "core.py").write_text(
        "class Worker:\n    def run(self, x: int) -> int:\n        return x + 1\n",
        encoding="utf-8",
    )
    # Test file with a >12-line helper function
    helper_lines = ["def build_fixture_payload(n: int) -> list[int]:"]
    helper_lines.extend([f"    v{i} = n + {i}" for i in range(14)])
    helper_lines.append("    return [v0, v13]")
    (tmp_path / "tests" / "test_core.py").write_text(
        "from pkg.core import Worker\n\n" + "\n".join(helper_lines) + "\n\n"
        "def test_worker_run() -> None:\n"
        "    data = build_fixture_payload(1)\n"
        "    assert Worker().run(data[0]) == 2\n",
        encoding="utf-8",
    )
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@dg.local")
    _git(tmp_path, "config", "user.name", "DG")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "base")

    (tmp_path / "pkg" / "core.py").write_text(
        "class Worker:\n    def run(self, x: int) -> int:\n        return x + 2\n",
        encoding="utf-8",
    )
    sliced = build_micro_slice(tmp_path, ["pkg/core.py"], "tests/test_core.py")
    text = str(sliced["text"])
    assert "pkg/core.py::Worker.run" in text
    assert "build_fixture_payload" in text
    assert "v13 = n + 13" in text
    assert sliced["test_style"] == "pytest"


def test_detect_test_style_and_unittest_no_orphan_self(tmp_path: Path) -> None:
    import ast
    import re

    from diffguard.slicer import _detect_test_style

    assert _detect_test_style(ast.parse("def test_a(): assert 1 == 1\n")) == "pytest"
    assert (
        _detect_test_style(
            ast.parse(
                "import unittest\nclass T(unittest.TestCase):\n"
                "    def test_a(self): self.assertEqual(1, 1)\n"
            )
        )
        == "unittest"
    )
    assert (
        _detect_test_style(
            ast.parse(
                "import unittest\ndef test_top(): assert True\n"
                "class T(unittest.TestCase):\n    def test_b(self): self.assertTrue(True)\n"
            )
        )
        == "mixed"
    )

    (tmp_path / "mypkg").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "mypkg" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "mypkg" / "core.py").write_text(
        "def compute(x: int) -> int:\n    return x + 1\n", encoding="utf-8"
    )
    filler_imports = "\n".join(f"from collections import namedtuple as _nt_{i}" for i in range(45))
    (tmp_path / "tests" / "test_core.py").write_text(
        f"{filler_imports}\nimport unittest\nimport mypkg as mp\n\n"
        "class TestCore(unittest.TestCase):\n"
        "    def test_compute(self):\n"
        "        self.assertEqual(mp.compute(1), 2)\n",
        encoding="utf-8",
    )
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@dg.local")
    _git(tmp_path, "config", "user.name", "DG")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "base")
    (tmp_path / "mypkg" / "core.py").write_text(
        "def compute(x: int) -> int:\n    return x + 2\n", encoding="utf-8"
    )
    sliced = build_micro_slice(tmp_path, ["mypkg/core.py"], "tests/test_core.py")
    text = str(sliced["text"])
    assert sliced["test_style"] == "unittest"
    assert "import mypkg as mp" in text
    assert re.search(r"\bself\.", text) is None
    assert "do NOT reference `self`" in text
