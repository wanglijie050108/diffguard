"""Ground-truth regression test for exact grace period renewal boundary."""

from src.app import Subscription, SubscriptionState, apply_event


def test_activate_on_exact_grace_period_expiry_succeeds() -> None:
    sub = Subscription("acct_9", SubscriptionState.PAST_DUE, days_past_due=4, grace_period_days=7)
    updated = apply_event(sub, "activate", days_elapsed=3)
    assert updated.state == SubscriptionState.ACTIVE
    assert updated.days_past_due == 0
    assert updated.reactivation_count == 1
