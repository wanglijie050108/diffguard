"""Baseline tests for RBAC policy evaluator."""

from src.app import PolicyRule, is_allowed


def test_exact_allow_rule() -> None:
    rules = [PolicyRule(effect="allow", tenant_scope="org1", action="docs:read")]
    assert is_allowed(rules, "org1", "docs:read") is True


def test_unmatched_tenant_denied() -> None:
    rules = [PolicyRule(effect="allow", tenant_scope="org1", action="docs:read")]
    assert is_allowed(rules, "org2", "docs:read") is False


def test_unmatched_action_denied() -> None:
    rules = [PolicyRule(effect="allow", tenant_scope="org1", action="docs:read")]
    assert is_allowed(rules, "org1", "docs:write") is False
