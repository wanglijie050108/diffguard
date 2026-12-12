"""Unit tests for Module 2: AST context slicing and repository style mining."""

from pathlib import Path

from diffguard.context import ASTContextSlicer, StyleMiner, strip_function_body_to_signature
from diffguard.impact import CallGraphEngine
from diffguard.models.diff import ChangedSymbol, ChangeType, FileDiff


def test_strip_function_body_to_signature() -> None:
    source = """class Helper:
    def compute(self, x: int, y: int = 1) -> int:
        \"\"\"Compute weighted value.\"\"\"
        secret = x * 42
        return secret + y
"""
    stripped = strip_function_body_to_signature(source, "Helper.compute")
    assert stripped is not None
    assert "def compute(self, x: int, y: int=1) -> int:" in stripped
    assert "Compute weighted value." in stripped
    assert "secret = x * 42" not in stripped
    assert "..." in stripped


def test_style_miner_and_context_slicer_budget(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "helper.py").write_text(
        "def tax_rate(vip: bool) -> float:\n"
        '    """Return tax rate."""\n'
        "    internal_magic = 0.08\n"
        "    return 0.0 if vip else internal_magic\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "checkout.py").write_text(
        "from src.helper import tax_rate\n\n"
        "class InvalidCouponError(ValueError):\n"
        "    pass\n\n"
        "def final_price(amount: float, vip: bool) -> float:\n"
        "    if amount < 0:\n"
        "        raise InvalidCouponError('neg')\n"
        "    return amount * (1.0 + tax_rate(vip))\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "conftest.py").write_text(
        "import pytest\n\n@pytest.fixture\ndef sample_cart():\n    return {'amount': 100}\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_checkout.py").write_text(
        "def test_existing(mocker, sample_cart):\n    assert sample_cart['amount'] == 100\n",
        encoding="utf-8",
    )

    miner = StyleMiner()
    style = miner.mine(tmp_path, "src/checkout.py")
    assert "sample_cart()" in style.fixtures
    assert style.mock_style == "pytest-mock (mocker)"
    assert len(style.few_shot_examples) == 1

    cg = CallGraphEngine()
    cg.build(tmp_path)

    fd = FileDiff(
        file_path="src/checkout.py",
        change_type=ChangeType.MODIFIED,
        added_lines=[7, 8],
        changed_symbols=[
            ChangedSymbol(
                file_path="src/checkout.py",
                symbol_name="final_price",
                symbol_type="function",
                start_line=6,
                end_line=9,
                changed_lines=[7, 8],
                change_type=ChangeType.MODIFIED,
            )
        ],
    )
    slicer = ASTContextSlicer(call_graph=cg, style_miner=miner)
    bundle = slicer.build_context(
        repo_path=tmp_path,
        file_diff=fd,
        diff_text="+ if amount < 0:",
        token_budget=6000,
        uncovered_lines=[7, 8],
    )
    assert "final_price" in bundle.p0_diff_and_targets
    assert "def tax_rate(vip: bool) -> float:" in bundle.p1_callee_signatures
    assert "internal_magic" not in bundle.p1_callee_signatures
    assert "InvalidCouponError" in bundle.p1_callee_signatures
    assert "sample_cart()" in bundle.p2_style_examples
    assert bundle.estimated_tokens <= 6000
