"""Unit tests for DiffGuard v2.0 Pydantic v2 domain models and configuration."""

import pytest
from pydantic import ValidationError

from diffguard.config import DiffGuardConfig
from diffguard.models import (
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
    monkeypatch.setenv("DIFFGUARD_MAX_MUTANTS_PER_RUN", "15")
    monkeypatch.setenv("DIFFGUARD_SANDBOX_POLICY", "worktree")
    cfg = DiffGuardConfig()
    assert cfg.max_mutants_per_run == 15
    assert cfg.sandbox_policy == "worktree"
    assert cfg.fallback_worktree is False
    assert cfg.skip_unsafe_local is True
    assert cfg.mcp_time_budget_sec == 20
    assert cfg.flaky_rounds == 3
    assert not hasattr(cfg, "llm_api_key")
    assert not hasattr(cfg, "sandbox_mode")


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
        status=GateStatus.PARTIAL,
        recall_confidence="LOW_STATIC_ONLY",
        truncated=True,
        impact=ImpactResult(
            selected_tests=["tests/test_a.py::test_x"],
            selection_reasons=[
                SelectionReason(
                    test_node_id="tests/test_a.py::test_x",
                    source="static_call_graph",
                    matched_symbol="src/a.py",
                    hop_distance=1,
                )
            ],
            total_tests_in_repo=4,
            recall_confidence="LOW_STATIC_ONLY",
            reduction_ratio=0.75,
        ),
        incremental_line_coverage=0.95,
        incremental_branch_coverage=0.88,
        deletion_audit_warnings=["DeletionAudit: pure deletion in src/old.py"],
        mutation_summary=MutationSummary(
            total_generated=2,
            killed=2,
            survived=0,
            timeout_killed=0,
            skipped=0,
            truncated=True,
            mutation_score=1.0,
            covered_mutation_score=1.0,
        ),
    )
    dumped = verdict.model_dump_json()
    restored = GateVerdict.model_validate_json(dumped)
    assert restored.status == GateStatus.PARTIAL
    assert restored.recall_confidence == "LOW_STATIC_ONLY"
    assert restored.truncated is True
    assert restored.deletion_audit_warnings == ["DeletionAudit: pure deletion in src/old.py"]
    assert restored.impact.reduction_ratio == 0.75
    assert restored.impact.recall_confidence == "LOW_STATIC_ONLY"
    assert restored.mutation_summary is not None
    assert restored.mutation_summary.killed == 2
    assert restored.mutation_summary.truncated is True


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
        reason="Baseline failed",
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
