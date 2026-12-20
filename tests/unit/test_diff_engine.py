"""Unit tests for Git diff parsing and AST symbol location."""

import subprocess
from pathlib import Path

from diffguard.diff_engine import (
    enrich_file_diffs,
    is_critical_config_path,
    locate_symbols_in_source,
    parse_diff_text,
    parse_repo_diff,
)
from diffguard.models.diff import ChangeType


def test_is_critical_config_path() -> None:
    assert is_critical_config_path("tests/conftest.py") is True
    assert is_critical_config_path("pyproject.toml") is True
    assert is_critical_config_path("src/app/settings.py") is True
    assert is_critical_config_path("src/diffguard/__init__.py") is True
    assert is_critical_config_path("src/diffguard/subpkg/__init__.py") is False
    assert is_critical_config_path("src/diffguard/pricing.py") is False


def test_parse_diff_text_extracts_added_and_deleted_lines() -> None:
    diff_text = """diff --git a/src/calc.py b/src/calc.py
index 1111111..2222222 100644
--- a/src/calc.py
+++ b/src/calc.py
@@ -4,0 +5,2 @@ def add(a, b):
+    if a < 0:
+        return 0
diff --git a/tests/test_calc.py b/tests/test_calc.py
new file mode 100644
index 0000000..3333333
--- /dev/null
+++ b/tests/test_calc.py
@@ -0,0 +1,2 @@
+def test_add():
+    assert True
"""
    diffs = parse_diff_text(diff_text)
    assert len(diffs) == 2

    src_diff = diffs[0]
    assert src_diff.file_path == "src/calc.py"
    assert src_diff.change_type == ChangeType.MODIFIED
    assert src_diff.added_lines == [5, 6]
    assert src_diff.is_test_file is False

    test_diff = diffs[1]
    assert test_diff.file_path == "tests/test_calc.py"
    assert test_diff.change_type == ChangeType.ADDED
    assert test_diff.is_test_file is True


def test_locate_symbols_in_source_methods_decorators_and_module_level() -> None:
    source = """import math

GLOBAL_TAX = 0.2

class OrderService:
    @staticmethod
    async def calculate(amount: float) -> float:
        if amount > 100:
            return amount * 0.9
        return amount
"""
    # Line 8 inside OrderService.calculate
    syms, mod_changed = locate_symbols_in_source(source, "src/order.py", [8])
    assert mod_changed is False
    assert len(syms) == 1
    assert syms[0].symbol_name == "OrderService.calculate"
    assert syms[0].symbol_type == "method"
    assert syms[0].start_line == 6  # includes decorator

    # Line 3 is GLOBAL_TAX = 0.2 (module level)
    syms2, mod_changed2 = locate_symbols_in_source(source, "src/order.py", [3])
    assert syms2 == []
    assert mod_changed2 is True

    # Line 1 is pure `import math` -> should not trigger module-level fallback
    _, mod_changed3 = locate_symbols_in_source(source, "src/order.py", [1])
    assert mod_changed3 is False


def test_parse_repo_diff_end_to_end(tmp_path: Path) -> None:
    def _git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    _git("init")
    _git("config", "user.email", "test@example.com")
    _git("config", "user.name", "Tester")

    (tmp_path / "src").mkdir()
    mod = tmp_path / "src" / "math_ops.py"
    mod.write_text("def square(x: int) -> int:\n    return x * x\n", encoding="utf-8")
    _git("add", ".")
    _git("commit", "-m", "init")

    mod.write_text(
        "def square(x: int) -> int:\n    if x < 0:\n        x = -x\n    return x * x\n",
        encoding="utf-8",
    )
    _git("add", ".")
    _git("commit", "-m", "handle negative")

    diffs = enrich_file_diffs(tmp_path, parse_repo_diff(tmp_path, base="HEAD~1", head="HEAD"))
    assert len(diffs) == 1
    assert diffs[0].added_lines == [2, 3]
    assert diffs[0].changed_symbols[0].symbol_name == "square"


def test_parse_repo_diff_detects_rename_old_path(tmp_path: Path) -> None:
    def _git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    _git("init")
    _git("config", "user.email", "test@example.com")
    _git("config", "user.name", "Tester")

    (tmp_path / "src").mkdir()
    old_file = tmp_path / "src" / "old_mod.py"
    old_file.write_text(
        "def compute(x: int) -> int:\n    y = x + 1\n    z = y * 2\n    return z\n",
        encoding="utf-8",
    )
    _git("add", ".")
    _git("commit", "-m", "init")

    _git("mv", "src/old_mod.py", "src/new_mod.py")
    new_file = tmp_path / "src" / "new_mod.py"
    new_file.write_text(
        "def compute(x: int) -> int:\n    y = x + 1\n    z = y * 3\n    return z\n",
        encoding="utf-8",
    )
    _git("add", ".")
    _git("commit", "-m", "rename and modify")

    diffs = parse_repo_diff(tmp_path, base="HEAD~1", head="HEAD")
    assert len(diffs) == 1
    assert diffs[0].old_path == "src/old_mod.py"
    assert diffs[0].file_path == "src/new_mod.py"


def test_diff_context_identifies_pure_deletions(tmp_path: Path) -> None:
    from diffguard.diff_engine import DiffContext

    def _git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    _git("init")
    _git("config", "user.email", "t@e.com")
    _git("config", "user.name", "T")
    (tmp_path / "src").mkdir()
    mod = tmp_path / "src" / "rules.py"
    mod.write_text(
        "def check(x: int) -> bool:\n    if x < 0:\n        return False\n    return True\n",
        encoding="utf-8",
    )
    _git("add", ".")
    _git("commit", "-m", "base")

    # Pure deletion: remove lines 2-3 with zero added lines
    mod.write_text("def check(x: int) -> bool:\n    return True\n", encoding="utf-8")
    ctx = DiffContext.build(tmp_path, base_ref="HEAD", working_tree=True)
    assert ctx.src_dir == "src"
    assert len(ctx.pure_deletion_files) == 1
    assert ctx.pure_deletion_files[0].file_path == "src/rules.py"
    assert ctx.pure_deletion_files[0].deleted_lines == [2, 3]
    assert ctx.pure_deletion_files[0].added_lines == []
