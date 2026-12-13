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


def test_slicer_extracts_enclosing_class_init_referenced_models_and_fixture_defs(
    tmp_path: Path,
) -> None:
    from diffguard.utils import build_generated_test_path

    (tmp_path / "src" / "auth").mkdir(parents=True)
    (tmp_path / "src" / "pay").mkdir(parents=True)
    (tmp_path / "tests").mkdir()

    (tmp_path / "src" / "schemas.py").write_text(
        "from dataclasses import dataclass\n\n"
        "@dataclass\n"
        "class OrderRequest:\n"
        "    user_id: int\n"
        "    amount_cents: int\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "orders.py").write_text(
        "from src.schemas import OrderRequest\n\n"
        "class OrderReceipt:\n"
        "    approved: bool\n"
        "    total: int\n\n"
        "class OrderService:\n"
        "    currency: str = 'USD'\n"
        "    def __init__(self, fee_cents: int) -> None:\n"
        "        self.fee_cents = fee_cents\n"
        "    def pay(self, req: OrderRequest) -> OrderReceipt:\n"
        "        return OrderReceipt()\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "conftest.py").write_text(
        "import pytest\n\n"
        "@pytest.fixture\n"
        "def order_req():\n"
        "    return {'user_id': 1, 'amount_cents': 500}\n",
        encoding="utf-8",
    )

    cg = CallGraphEngine()
    cg.build(tmp_path)
    fd = FileDiff(
        file_path="src/orders.py",
        change_type=ChangeType.MODIFIED,
        added_lines=[12],
        changed_symbols=[
            ChangedSymbol(
                file_path="src/orders.py",
                symbol_name="OrderService.pay",
                symbol_type="method",
                start_line=11,
                end_line=12,
                changed_lines=[12],
                change_type=ChangeType.MODIFIED,
            )
        ],
    )
    multi_diff = (
        "diff --git a/src/other.py b/src/other.py\n+x = 1\n"
        "diff --git a/src/orders.py b/src/orders.py\n+        return OrderReceipt()\n"
    )
    bundle = ASTContextSlicer(call_graph=cg).build_context(
        repo_path=tmp_path,
        file_diff=fd,
        diff_text=multi_diff,
        token_budget=6000,
    )

    # P0 isolates orders.py diff and includes OrderService.__init__ + class attrs
    assert "a/src/other.py" not in bundle.p0_diff_and_targets
    assert "def __init__(self, fee_cents: int)" in bundle.p0_diff_and_targets
    assert "currency: str = 'USD'" in bundle.p0_diff_and_targets
    # P1 includes imported OrderRequest fields and local OrderReceipt contract
    assert "amount_cents: int" in bundle.p1_callee_signatures
    assert "OrderReceipt" in bundle.p1_callee_signatures
    # P2 includes rich fixture definition body
    assert "'amount_cents': 500" in bundle.p2_style_examples

    # Collision-free generated test paths for identically named files in different packages
    p_auth = build_generated_test_path("src/auth/utils.py", src_dir="src")
    p_pay = build_generated_test_path("src/pay/utils.py", src_dir="src")
    assert p_auth == "tests/test_diffguard_auth_utils.py"
    assert p_pay == "tests/test_diffguard_pay_utils.py"
    assert p_auth != p_pay


def test_async_and_external_io_detection_with_prompt_constraints(tmp_path: Path) -> None:
    from diffguard.agent.prompts import (
        build_generate_prompt,
        build_regenerate_after_dismiss_prompt,
    )

    (tmp_path / "app").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "app" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "app" / "client.py").write_text(
        "import httpx\n"
        "import sqlalchemy\n\n"
        "async def fetch_status(url: str) -> int:\n"
        "    async with httpx.AsyncClient() as client:\n"
        "        resp = await client.get(url)\n"
        "    return resp.status_code\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_client.py").write_text(
        "import httpx\n"
        "import pytest\n\n"
        "def test_sync_helper():\n"
        "    assert 1 + 1 == 2\n\n"
        "@pytest.mark.anyio\n"
        "async def test_fetch_with_mock_transport():\n"
        "    transport = httpx.MockTransport(lambda req: httpx.Response(200))\n"
        "    async with httpx.AsyncClient(transport=transport) as client:\n"
        "        r = await client.get('https://example.test')\n"
        "    assert r.status_code == 200\n",
        encoding="utf-8",
    )

    fd = FileDiff(
        file_path="app/client.py",
        change_type=ChangeType.MODIFIED,
        added_lines=[4, 5, 6],
        changed_symbols=[
            ChangedSymbol(
                file_path="app/client.py",
                symbol_name="fetch_status",
                symbol_type="function",
                start_line=4,
                end_line=7,
                changed_lines=[4, 5, 6],
                change_type=ChangeType.MODIFIED,
            )
        ],
    )
    bundle = ASTContextSlicer().build_context(
        repo_path=tmp_path,
        file_diff=fd,
        diff_text="diff --git a/app/client.py b/app/client.py\n+    return resp.status_code\n",
    )

    assert bundle.has_async_code is True
    assert bundle.external_io_libs == ["httpx", "sqlalchemy"]
    assert bundle.style.async_framework == "pytest-anyio"
    assert bundle.style.async_marker == "@pytest.mark.anyio"
    assert "httpx.MockTransport" in bundle.style.io_mock_idioms
    assert bundle.style.few_shot_examples[0].startswith("@pytest.mark.anyio")

    gen_prompt = build_generate_prompt(bundle)
    assert "network_disabled=True" in gen_prompt
    assert "@pytest.mark.anyio" in gen_prompt
    assert "httpx.MockTransport" in gen_prompt

    regen_prompt = build_regenerate_after_dismiss_prompt(
        bundle, "Misunderstood status_code fallback."
    )
    assert "Misunderstood status_code fallback." in regen_prompt
    assert "network_disabled=True" in regen_prompt


def test_style_miner_io_mock_word_boundary_no_aioresponses_collision(tmp_path: Path) -> None:
    aio_repo = tmp_path / "aio_repo"
    (aio_repo / "src").mkdir(parents=True)
    (aio_repo / "tests").mkdir()
    (aio_repo / "tests" / "test_client.py").write_text(
        "from aioresponses import aioresponses\n\n"
        "async def test_fetch():\n"
        "    with aioresponses() as mocked:\n"
        "        mocked.get('https://example.test', status=200)\n",
        encoding="utf-8",
    )
    aio_style = StyleMiner().mine(aio_repo, "src/client.py")
    assert "aioresponses" in aio_style.io_mock_idioms
    assert "responses" not in aio_style.io_mock_idioms

    resp_repo = tmp_path / "resp_repo"
    (resp_repo / "src").mkdir(parents=True)
    (resp_repo / "tests").mkdir()
    (resp_repo / "tests" / "test_client.py").write_text(
        "import responses\n\n"
        "@responses.activate\n"
        "def test_fetch():\n"
        "    responses.get('https://example.test', status=200)\n",
        encoding="utf-8",
    )
    resp_style = StyleMiner().mine(resp_repo, "src/client.py")
    assert "responses" in resp_style.io_mock_idioms
    assert "aioresponses" not in resp_style.io_mock_idioms

    patch_repo = tmp_path / "patch_repo"
    (patch_repo / "src").mkdir(parents=True)
    (patch_repo / "tests").mkdir()
    (patch_repo / "tests" / "test_client.py").write_text(
        "from unittest.mock import patch\n\n"
        "def my_mocker_helper():\n"
        "    return 1\n\n"
        "@patch('app.fetch')\n"
        "def test_fetch(mock_fetch):\n"
        "    assert my_mocker_helper() == 1\n",
        encoding="utf-8",
    )
    patch_style = StyleMiner().mine(patch_repo, "src/client.py")
    assert "unittest.mock" in patch_style.io_mock_idioms
    assert "pytest-mock (mocker)" not in patch_style.io_mock_idioms
    assert patch_style.mock_style == "unittest.mock"
