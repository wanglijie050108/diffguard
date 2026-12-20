"""Multi-tenant RBAC policy evaluator with scoped prefixes and explicit deny precedence."""

from dataclasses import dataclass


@dataclass(frozen=True)
class PolicyRule:
    effect: str  # "allow" or "deny"
    tenant_scope: str
    action: str
    resource: str = "*"


def _tenant_matches(scope: str, tenant_id: str) -> bool:
    if scope == "*":
        return True
    if scope.endswith("/*"):
        prefix = scope[:-2]
        return tenant_id == prefix or tenant_id.startswith(prefix + "/")
    return scope == tenant_id


def _action_matches(pattern: str, action: str) -> bool:
    if pattern == "*":
        return True
    if pattern.endswith(":*"):
        return action.startswith(pattern[:-1])
    return pattern == action


def _resource_matches(pattern: str, resource: str) -> bool:
    if pattern == "*":
        return True
    if pattern.endswith("/*"):
        prefix = pattern[:-2]
        return resource == prefix or resource.startswith(prefix + "/")
    return pattern == resource


def is_allowed(
    rules: list[PolicyRule],
    tenant_id: str,
    action: str,
    resource: str = "*",
) -> bool:
    """Evaluate RBAC rules: explicit deny overrides allow; tenant prefixes are segment-safe."""
    if not tenant_id or not action:
        return False

    matched_allow = False
    for rule in rules:
        if rule.effect not in ("allow", "deny"):
            raise ValueError(f"Unsupported effect: {rule.effect}")
        if not (
            _tenant_matches(rule.tenant_scope, tenant_id)
            and _action_matches(rule.action, action)
            and _resource_matches(rule.resource, resource)
        ):
            continue
        if rule.effect == "deny":
            return False
        matched_allow = True
    return matched_allow
