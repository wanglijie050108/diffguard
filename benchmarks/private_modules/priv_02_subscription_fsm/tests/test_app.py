"""Baseline tests for subscription state machine."""

import pytest
from src.app import Subscription, SubscriptionState, apply_event


def test_trial_to_active() -> None:
    sub = Subscription("acct_1", SubscriptionState.TRIAL)
    updated = apply_event(sub, "activate")
    assert updated.state == SubscriptionState.ACTIVE


def test_active_payment_failed_to_past_due() -> None:
    sub = Subscription("acct_1", SubscriptionState.ACTIVE)
    updated = apply_event(sub, "payment_failed")
    assert updated.state == SubscriptionState.PAST_DUE


def test_cancel_is_terminal() -> None:
    sub = Subscription("acct_1", SubscriptionState.ACTIVE)
    canceled = apply_event(sub, "cancel")
    assert canceled.state == SubscriptionState.CANCELED
    with pytest.raises(ValueError):
        apply_event(canceled, "activate")
