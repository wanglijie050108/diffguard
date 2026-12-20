"""Subscription lifecycle state machine (baseline)."""

from dataclasses import dataclass
from enum import StrEnum


class SubscriptionState(StrEnum):
    TRIAL = "trial"
    ACTIVE = "active"
    PAST_DUE = "past_due"
    SUSPENDED = "suspended"
    CANCELED = "canceled"


@dataclass(frozen=True)
class Subscription:
    account_id: str
    state: SubscriptionState
    days_past_due: int = 0
    grace_period_days: int = 7


def apply_event(sub: Subscription, event: str) -> Subscription:
    """Apply a basic lifecycle event to a subscription."""
    if event == "activate" and sub.state in (SubscriptionState.TRIAL, SubscriptionState.PAST_DUE):
        return Subscription(sub.account_id, SubscriptionState.ACTIVE, 0, sub.grace_period_days)
    if event == "payment_failed" and sub.state == SubscriptionState.ACTIVE:
        return Subscription(sub.account_id, SubscriptionState.PAST_DUE, 1, sub.grace_period_days)
    if event == "cancel":
        return Subscription(sub.account_id, SubscriptionState.CANCELED, 0, sub.grace_period_days)
    raise ValueError(f"Invalid transition: {sub.state} -> {event}")
