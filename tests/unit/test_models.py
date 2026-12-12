"""Unit tests for DiffGuard Pydantic v2 domain models and configuration."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from diffguard.config import DiffGuardConfig
from diffguard.models import (
    AgentStepTrace,
    ChangedSymbol,
    ChangeType,
    FailureCategory,
    FailureDiagnosis,
    FileDiff,
    GateStatus,
    GateVerdict,
    ImpactResult,
    Mutant,
    MutantStatus,
    MutationSummary,
    SelectionReason,
)


def test_config_defaults_and_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DIFFGUARD_TIER1_MODEL", "custom-mini")
    monkeypatch.setenv("DIFFGUARD_MAX_COST_USD_PER_PR", "1.25")
    cfg = DiffGuardConfig()
    assert cfg.tier1_model == "custom-mini"
    assert cfg.max_cost_usd_per_pr == 1.25
    assert cfg.max_repair_rounds == 3
    assert cfg.max_mutation_rounds == 2
    assert cfg.flaky_rounds == 3


def test_impact_result_validation_bounds() -> None:
    with pytest.raises(ValidationError):
        ImpactResult(
            selected_tests=[],
            selection_reasons=[],
            total_tests_in_repo=5,
            reduction_ratio=1.5,
        )


def test_gate_verdict_json_roundtrip() -> None:
    verdict = GateVerdict(
        run_id="abc123",
        status=GateStatus.PASS,
        impact=ImpactResult(
            selected_tests=["tests/test_a.py::test_x"],
            selection_reasons=[
                SelectionReason(
                    test_node_id="tests/test_a.py::test_x",
                    source="dynamic_coverage",
                    matched_symbol="src/a.py",
                    hop_distance=0,
                )
            ],
            total_tests_in_repo=4,
            reduction_ratio=0.75,
        ),
        incremental_line_coverage=0.95,
        incremental_branch_coverage=0.88,
        mutation_summary=MutationSummary(
            total_generated=2,
            killed=2,
            survived=0,
            timeout_killed=0,
            skipped=0,
            mutation_score=1.0,
        ),
        accepted_test_patches=[Path("ai_tests.patch")],
        traces=[
            AgentStepTrace(
                step_index=1,
                state="GENERATE_DRAFT",
                model_used="gpt-4o-mini",
                prompt_tokens=100,
                completion_tokens=50,
                estimated_cost_usd=0.001,
            )
        ],
    )
    dumped = verdict.model_dump_json()
    restored = GateVerdict.model_validate_json(dumped)
    assert restored.status == GateStatus.PASS
    assert restored.impact.reduction_ratio == 0.75
    assert restored.mutation_summary is not None
    assert restored.mutation_summary.killed == 2


def test_diff_and_execution_models() -> None:
    sym = ChangedSymbol(
        file_path="src/order.py",
        symbol_name="Order.pay",
        symbol_type="method",
        start_line=10,
        end_line=20,
        changed_lines=[14, 15],
        change_type=ChangeType.MODIFIED,
    )
    fd = FileDiff(
        file_path="src/order.py",
        change_type=ChangeType.MODIFIED,
        added_lines=[14, 15],
        changed_symbols=[sym],
    )
    diag = FailureDiagnosis(
        category=FailureCategory.ASSERTION_MISMATCH,
        failed_test_name="test_pay",
        error_summary="assert 10 == 20",
        traceback_tail="AssertionError",
        repairable=False,
        suspected_source_bug=True,
        reason="Oracle lock",
    )
    mutant = Mutant(
        mutant_id="m1",
        file_path="src/order.py",
        line_no=14,
        operator_name="BoundaryCompareSwap_GtToGtE",
        original_code="a > b",
        mutated_code="a >= b",
        status=MutantStatus.KILLED,
        killing_test="test_pay",
    )
    assert fd.changed_symbols[0].symbol_name == "Order.pay"
    assert diag.repairable is False
    assert mutant.status == MutantStatus.KILLED
