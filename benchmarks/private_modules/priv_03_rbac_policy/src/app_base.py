"""Multi-tenant RBAC policy evaluator (baseline)."""

from dataclasses import dataclass


@dataclass(frozen=True)
class PolicyRule:
    effect: str  # "allow" or "deny"
    tenant_scope: str
    action: str


def is_allowed(rules: list[PolicyRule], tenant_id: str, action: str) -> bool:
    """Return True if any allow rule matches tenant and action."""
    for rule in rules:
        if rule.effect == "allow" and rule.tenant_scope == tenant_id and rule.action == action:
            return True
    return False
