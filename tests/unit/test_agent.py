"""Unit tests for Module 3: FailureClassifier, ModelRouter, and ControlledHealingAgent."""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from diffguard.agent import (
    BaseLLMClient,
    BudgetExceededError,
    ControlledHealingAgent,
    FailureClassifier,
    LLMResponse,
    ModelRouter,
    TaskComplexity,
)
from diffguard.config import DiffGuardConfig
from diffguard.context.slicer import ContextBundle
from diffguard.models.execution import FailureCategory, SandboxResult
from diffguard.models.mutation import Mutant, MutantStatus
from diffguard.sandbox import LocalSandboxRunner


class ScriptedLLMClient(BaseLLMClient):
    """Deterministic fake LLM client returning scripted JSON responses."""

    def __init__(self, responses: list[tuple[str, float]]) -> None:
        self.responses = list(responses)
        self.calls: list[str] = []

    async def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        model: str,
        temperature: float = 0.0,
    ) -> LLMResponse:
        self.calls.append(model)
        if not self.responses:
            raise RuntimeError("No scripted responses left")
        payload_json, cost = self.responses.pop(0)
        return LLMResponse(
            content=payload_json,
            model=model,
            prompt_tokens=100,
            completion_tokens=50,
            estimated_cost_usd=cost,
        )


def test_classifier_test_oracle_isolation_and_repairable_categories() -> None:
    clf = FailureClassifier()
    sb = SandboxResult(exit_code=1, duration_ms=10)

    # 1. ImportError -> repairable=True
    d1 = clf.classify(
        sb,
        "tests/test_gen.py",
        [{"test_name": "test_gen", "message": "ModuleNotFoundError", "traceback": "ImportError"}],
    )
    assert d1[0].category == FailureCategory.SYNTAX_OR_IMPORT
    assert d1[0].repairable is True

    # 2. FixtureLookupError -> repairable=True
    d2 = clf.classify(
        sb,
        "tests/test_gen.py",
        [
            {
                "test_name": "test_gen",
                "message": "fixture 'db_session' not found",
                "traceback": "FixtureLookupError",
            }
        ],
    )
    assert d2[0].category == FailureCategory.FIXTURE_OR_ENV
    assert d2[0].repairable is True

    # 3. AssertionError -> repairable=False (Test Oracle Lock!)
    d3 = clf.classify(
        sb,
        "tests/test_gen.py",
        [
            {
                "test_name": "test_gen::test_x",
                "message": "AssertionError: assert 20 == 80",
                "traceback": "E   assert 20 == 80",
            }
        ],
    )
    assert d3[0].category == FailureCategory.ASSERTION_MISMATCH
    assert d3[0].repairable is False
    assert d3[0].suspected_source_bug is True


@pytest.mark.asyncio
async def test_router_tier_selection_and_budget_fuse() -> None:
    cfg = DiffGuardConfig(tier1_model="m-mini", tier2_model="m-pro", max_cost_usd_per_pr=0.05)
    client = ScriptedLLMClient(
        [
            ('{"test_code": "def test_a(): assert True", "explanation": "ok"}', 0.06),
            ('{"test_code": "def test_b(): assert True", "explanation": "ok"}', 0.01),
        ]
    )
    router = ModelRouter(client, cfg)
    assert router.select_model(TaskComplexity.DRAFT_GENERATION) == "m-mini"
    assert router.select_model(TaskComplexity.MUTATION_BOUNDARY) == "m-pro"

    await router.invoke(TaskComplexity.DRAFT_GENERATION, "sys", "usr")
    with pytest.raises(BudgetExceededError):
        await router.invoke(TaskComplexity.MUTATION_BOUNDARY, "sys", "usr")


@pytest.mark.asyncio
async def test_agent_repairs_import_error_then_passes(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )

    bad_draft = json.dumps(
        {
            "test_code": (
                "from src.nonexistent import add\ndef test_add():\n    assert add(1, 2) == 3\n"
            ),
            "explanation": "draft with wrong import",
        }
    )
    fixed_test = json.dumps(
        {
            "test_code": "from src.calc import add\ndef test_add():\n    assert add(1, 2) == 3\n",
            "explanation": "fixed import path",
        }
    )
    cfg = DiffGuardConfig(
        sandbox_mode="local", max_repair_rounds=3, tier1_model="mini", tier2_model="pro"
    )
    client = ScriptedLLMClient([(bad_draft, 0.01), (fixed_test, 0.01)])
    agent = ControlledHealingAgent(router=ModelRouter(client, cfg), config=cfg)

    ctx = ContextBundle(
        file_path="src/calc.py",
        p0_diff_and_targets="def add(a, b): return a + b",
        p1_callee_signatures="",
        p2_style_examples="",
        prompt_text="def add(a, b): return a + b",
    )
    with LocalSandboxRunner(tmp_path, cfg) as sandbox:
        outcome = await agent.generate_and_heal(ctx, "tests/test_diffguard_calc.py", sandbox)

    assert outcome.accepted is True
    assert client.calls == ["mini", "mini"]
    assert any(t.state == "REPAIR" for t in outcome.traces)


@pytest.mark.asyncio
async def test_agent_halts_immediately_on_assertion_error(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    # Buggy source: returns 20 instead of 80
    (tmp_path / "src" / "discount.py").write_text(
        "def apply_discount(price: int) -> int:\n    return int(price * 0.2)\n",
        encoding="utf-8",
    )

    test_payload = json.dumps(
        {
            "test_code": (
                "from src.discount import apply_discount\n"
                "def test_discount():\n    assert apply_discount(100) == 80\n"
            ),
            "explanation": "expects 20% off = 80",
        }
    )
    oracle_review = json.dumps(
        {
            "likely_source_bug": True,
            "confidence": 0.92,
            "analysis": "Source multiplied by 0.2 instead of 0.8.",
        }
    )

    cfg = DiffGuardConfig(
        sandbox_mode="local", max_repair_rounds=3, tier1_model="mini", tier2_model="pro"
    )
    client = ScriptedLLMClient([(test_payload, 0.01), (oracle_review, 0.02)])
    agent = ControlledHealingAgent(router=ModelRouter(client, cfg), config=cfg)

    ctx = ContextBundle(
        file_path="src/discount.py",
        p0_diff_and_targets="",
        p1_callee_signatures="",
        p2_style_examples="",
        prompt_text="apply_discount",
    )
    with LocalSandboxRunner(tmp_path, cfg) as sandbox:
        outcome = await agent.generate_and_heal(ctx, "tests/test_diffguard_discount.py", sandbox)

    assert outcome.accepted is False
    assert len(outcome.suspected_bugs) == 1
    assert outcome.suspected_bugs[0].category == FailureCategory.ASSERTION_MISMATCH
    assert not any(t.state == "REPAIR" for t in outcome.traces)
    # Tier-2 called ONLY for oracle review, never to rewrite assert
    assert client.calls == ["mini", "pro"]


@pytest.mark.asyncio
async def test_differential_oracle_confirms_real_regression_and_dismisses_preexisting_behavior(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "math_ops.py").write_text(
        "def fee(x: int) -> int:\n    return x * 10  # head changed from x * 2\n",
        encoding="utf-8",
    )

    test_payload = json.dumps(
        {
            "test_code": "from src.math_ops import fee\ndef test_fee():\n    assert fee(5) == 10\n",
            "explanation": "expects x * 2",
        }
    )
    cfg = DiffGuardConfig(
        sandbox_mode="local", max_repair_rounds=3, tier1_model="mini", tier2_model="pro"
    )
    ctx = ContextBundle(
        file_path="src/math_ops.py",
        p0_diff_and_targets="",
        p1_callee_signatures="",
        p2_style_examples="",
        prompt_text="fee",
    )

    # Case A: test PASSED on base (`x * 2`) and FAILED on head (`x * 10`) -> confirmed regression!
    c1 = ScriptedLLMClient([(test_payload, 0.01)])
    agent1 = ControlledHealingAgent(router=ModelRouter(c1, cfg), config=cfg)
    with LocalSandboxRunner(tmp_path, cfg) as sandbox:
        out_reg = await agent1.generate_and_heal(
            ctx,
            "tests/test_diffguard_math_ops.py",
            sandbox,
            base_file_overrides={"src/math_ops.py": "def fee(x: int) -> int:\n    return x * 2\n"},
        )
    assert out_reg.accepted is False
    assert len(out_reg.suspected_bugs) == 1
    assert out_reg.suspected_bugs[0].differential_verified is True
    assert out_reg.suspected_bugs[0].oracle_confidence == 1.0
    # Differential proof alone skips Tier-2 ORACLE_REVIEW call!
    assert c1.calls == ["mini"]

    # Case B: test ALSO fails identically on base (`x * 10` in both) & Tier-2 says not a bug
    # -> AI misunderstood contract -> dismissed cleanly (`ORACLE_DISMISSED`, suspected_bugs=[])!
    dismiss_review = json.dumps(
        {
            "likely_source_bug": False,
            "confidence": 0.25,
            "analysis": "AI misunderstood internal 10x scaling unit.",
        }
    )
    cfg_no_regen = cfg.model_copy(update={"max_regen_after_dismiss": 0})
    c2 = ScriptedLLMClient([(test_payload, 0.01), (dismiss_review, 0.01)])
    agent2 = ControlledHealingAgent(router=ModelRouter(c2, cfg_no_regen), config=cfg_no_regen)
    with LocalSandboxRunner(tmp_path, cfg_no_regen) as sandbox:
        out_dismiss = await agent2.generate_and_heal(
            ctx,
            "tests/test_diffguard_math_ops.py",
            sandbox,
            base_file_overrides={"src/math_ops.py": "def fee(x: int) -> int:\n    return x * 10\n"},
        )
    assert out_dismiss.accepted is False
    assert out_dismiss.suspected_bugs == []
    assert any(t.state == "ORACLE_DISMISSED" for t in out_dismiss.traces)


@pytest.mark.asyncio
async def test_regenerate_after_oracle_dismissed_recovers_and_caps_at_one(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "math_ops.py").write_text(
        "def fee(x: int) -> int:\n    return x * 10\n",
        encoding="utf-8",
    )
    ctx = ContextBundle(
        file_path="src/math_ops.py",
        p0_diff_and_targets="",
        p1_callee_signatures="",
        p2_style_examples="",
        prompt_text="fee",
    )
    bad_draft = json.dumps(
        {
            "test_code": "from src.math_ops import fee\ndef test_fee():\n    assert fee(5) == 10\n",
            "explanation": "misunderstood scaling",
        }
    )
    dismiss_review = json.dumps(
        {
            "likely_source_bug": False,
            "confidence": 0.20,
            "analysis": "fee multiplies by 10, not 2.",
        }
    )
    good_regen = json.dumps(
        {
            "test_code": "from src.math_ops import fee\ndef test_fee():\n    assert fee(5) == 50\n",
            "explanation": "fresh test matching 10x contract",
        }
    )

    cfg = DiffGuardConfig(
        sandbox_mode="local",
        max_repair_rounds=2,
        max_regen_after_dismiss=1,
        tier1_model="mini",
        tier2_model="pro",
    )

    # 1. Dismissed once -> REGENERATE_AFTER_DISMISS -> ACCEPTED
    c_recover = ScriptedLLMClient([(bad_draft, 0.01), (dismiss_review, 0.01), (good_regen, 0.01)])
    agent_recover = ControlledHealingAgent(router=ModelRouter(c_recover, cfg), config=cfg)
    with LocalSandboxRunner(tmp_path, cfg) as sandbox:
        out_ok = await agent_recover.generate_and_heal(
            ctx,
            "tests/test_diffguard_math_ops.py",
            sandbox,
            base_file_overrides={"src/math_ops.py": "def fee(x: int) -> int:\n    return x * 10\n"},
        )
    assert out_ok.accepted is True
    assert any(t.state == "ORACLE_DISMISSED" for t in out_ok.traces)
    assert any(t.state == "REGENERATE_AFTER_DISMISS" for t in out_ok.traces)
    assert c_recover.calls == ["mini", "pro", "mini"]

    # 2. Dismissed twice -> stops cleanly after max 1 regeneration
    c_cap = ScriptedLLMClient(
        [
            (bad_draft, 0.01),
            (dismiss_review, 0.01),
            (bad_draft, 0.01),
            (dismiss_review, 0.01),
        ]
    )
    agent_cap = ControlledHealingAgent(router=ModelRouter(c_cap, cfg), config=cfg)
    with LocalSandboxRunner(tmp_path, cfg) as sandbox:
        out_cap = await agent_cap.generate_and_heal(
            ctx,
            "tests/test_diffguard_math_ops.py",
            sandbox,
            base_file_overrides={"src/math_ops.py": "def fee(x: int) -> int:\n    return x * 10\n"},
        )
    assert out_cap.accepted is False
    assert sum(1 for t in out_cap.traces if t.state == "REGENERATE_AFTER_DISMISS") == 1
    assert c_cap.calls == ["mini", "pro", "mini", "pro"]

    # 3. Confirmed regression (differential_verified=True) NEVER regenerates
    c_reg = ScriptedLLMClient([(bad_draft, 0.01), (good_regen, 0.01)])
    agent_reg = ControlledHealingAgent(router=ModelRouter(c_reg, cfg), config=cfg)
    with LocalSandboxRunner(tmp_path, cfg) as sandbox:
        out_reg = await agent_reg.generate_and_heal(
            ctx,
            "tests/test_diffguard_math_ops.py",
            sandbox,
            base_file_overrides={"src/math_ops.py": "def fee(x: int) -> int:\n    return x * 2\n"},
        )
    assert out_reg.accepted is False
    assert len(out_reg.suspected_bugs) == 1
    assert out_reg.suspected_bugs[0].differential_verified is True
    assert not any(t.state == "REGENERATE_AFTER_DISMISS" for t in out_reg.traces)
    assert c_reg.calls == ["mini"]


def test_classifier_async_runner_and_offline_network_errors() -> None:
    clf = FailureClassifier()
    sb = SandboxResult(exit_code=1, duration_ms=10)

    # Async plugin missing -> FIXTURE_OR_ENV (repairable)
    d_async = clf.classify(
        sb,
        "tests/test_async.py",
        [
            {
                "test_name": "test_fetch",
                "message": "Failed: async def functions are not natively supported.",
                "traceback": "You need to install a suitable plugin for your async framework.",
            }
        ],
    )
    assert d_async[0].category == FailureCategory.FIXTURE_OR_ENV
    assert d_async[0].repairable is True

    # Unawaited coroutine -> FIXTURE_OR_ENV (repairable)
    d_coro = clf.classify(
        sb,
        "tests/test_async.py",
        [
            {
                "test_name": "test_fetch",
                "message": "RuntimeWarning: coroutine 'fetch' was never awaited",
                "traceback": "TypeError: 'coroutine' object is not subscriptable",
            }
        ],
    )
    assert d_coro[0].category == FailureCategory.FIXTURE_OR_ENV
    assert d_coro[0].repairable is True

    # Offline sandbox network/socket errors -> MOCK_ERROR (repairable)
    for err_msg in (
        "socket.gaierror: [Errno -3] Temporary failure in name resolution",
        "httpx.ConnectError: [Errno 101] Network is unreachable",
    ):
        d_net = clf.classify(
            sb,
            "tests/test_http.py",
            [{"test_name": "test_call", "message": err_msg, "traceback": err_msg}],
        )
        assert d_net[0].category == FailureCategory.MOCK_ERROR
        assert d_net[0].repairable is True

    # pytest.raises(ConnectError) DID NOT RAISE -> still Test Oracle ASSERTION_MISMATCH!
    d_oracle = clf.classify(
        sb,
        "tests/test_http.py",
        [
            {
                "test_name": "test_raises",
                "message": "Failed: DID NOT RAISE <class 'httpx.ConnectError'>",
                "traceback": "E   Failed: DID NOT RAISE <class 'httpx.ConnectError'>",
            }
        ],
    )
    assert d_oracle[0].category == FailureCategory.ASSERTION_MISMATCH
    assert d_oracle[0].repairable is False
    assert d_oracle[0].suspected_source_bug is True


@pytest.mark.asyncio
async def test_reinforce_for_mutants_equivalent_claims_early_return_and_filtering() -> None:
    ctx = ContextBundle(
        file_path="src/a.py",
        p0_diff_and_targets="",
        p1_callee_signatures="",
        p2_style_examples="",
        prompt_text="clamp",
    )
    mutant = Mutant(
        mutant_id="m1",
        file_path="src/a.py",
        line_no=2,
        operator_name="BoundaryCompareSwap_LtEToLt",
        original_code="x <= 0",
        mutated_code="x < 0",
        status=MutantStatus.SURVIVED,
    )
    current_code = "def test_ok():\n    assert True\n"
    cfg = DiffGuardConfig(sandbox_mode="local", tier1_model="mini", tier2_model="pro")

    # Sub-case A: empty candidate test_code + mixed valid/blank equivalent claims
    payload_empty = json.dumps(
        {
            "test_code": "   ",
            "explanation": "equivalent boundary",
            "equivalent_mutants": [
                {"mutant_id": " m1 ", "reason": " Both return 0 at x=0 "},
                {"mutant_id": "   ", "reason": "no id"},
                {"mutant_id": "m2", "reason": "   "},
            ],
        }
    )
    fake_sandbox_a = MagicMock()
    agent_a = ControlledHealingAgent(
        router=ModelRouter(ScriptedLLMClient([(payload_empty, 0.01)]), cfg),
        config=cfg,
    )
    out_empty = await agent_a.reinforce_for_mutants(
        ctx, current_code, "tests/test_a.py", [mutant], fake_sandbox_a
    )
    fake_sandbox_a.run_pytest.assert_not_called()
    assert out_empty is not None
    assert out_empty.accepted is False
    assert out_empty.test_code == current_code
    assert out_empty.equivalent_claims == {"m1": "Both return 0 at x=0"}
    assert len(out_empty.traces) == 1
    assert out_empty.traces[0].step_index == 1
    assert out_empty.traces[0].state == "MUTATION_GUIDED_GEN"
    assert out_empty.traces[0].sandbox_exit_code is None

    # Sub-case B: unchanged non-empty candidate test_code + valid claim
    payload_same = json.dumps(
        {
            "test_code": current_code,
            "explanation": "equivalent boundary",
            "equivalent_mutants": [
                {"mutant_id": "m1", "reason": "Equivalent at boundary"},
            ],
        }
    )
    fake_sandbox_b = MagicMock()
    agent_b = ControlledHealingAgent(
        router=ModelRouter(ScriptedLLMClient([(payload_same, 0.01)]), cfg),
        config=cfg,
    )
    out_same = await agent_b.reinforce_for_mutants(
        ctx, current_code, "tests/test_a.py", [mutant], fake_sandbox_b
    )
    fake_sandbox_b.run_pytest.assert_not_called()
    assert out_same.accepted is False
    assert out_same.test_code == current_code
    assert out_same.equivalent_claims == {"m1": "Equivalent at boundary"}
    assert out_same.traces[0].step_index == 1
