"""Ground-truth regression tests for tenant prefix boundary safety."""

from src.app import PolicyRule, is_allowed


def test_tenant_prefix_does_not_leak_across_sibling_orgs() -> None:
    rules = [PolicyRule(effect="allow", tenant_scope="org1/*", action="docs:read")]
    assert is_allowed(rules, "org1", "docs:read") is True
    assert is_allowed(rules, "org1/team-a", "docs:read") is True
    assert is_allowed(rules, "org10", "docs:read") is False
    assert is_allowed(rules, "org10/team-a", "docs:read") is False
