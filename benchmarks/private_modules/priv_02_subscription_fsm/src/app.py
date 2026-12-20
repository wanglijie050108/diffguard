"""Subscription lifecycle state machine with grace period and idempotency."""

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
    reactivation_count: int = 0


def apply_event(sub: Subscription, event: str, days_elapsed: int = 0) -> Subscription:
    """Apply a lifecycle event enforcing grace period expiry and idempotent cancels."""
    if days_elapsed < 0:
        raise ValueError("days_elapsed must be non-negative")

    if event == "cancel":
        if sub.state == SubscriptionState.CANCELED:
            return sub
        return Subscription(
            account_id=sub.account_id,
            state=SubscriptionState.CANCELED,
            days_past_due=0,
            grace_period_days=sub.grace_period_days,
            reactivation_count=sub.reactivation_count,
        )

    if sub.state == SubscriptionState.CANCELED:
        raise ValueError("Cannot transition from canceled subscription")

    if event == "activate":
        if sub.state == SubscriptionState.ACTIVE:
            return sub
        if sub.state == SubscriptionState.TRIAL:
            return Subscription(
                sub.account_id,
                SubscriptionState.ACTIVE,
                0,
                sub.grace_period_days,
                sub.reactivation_count,
            )
        if sub.state == SubscriptionState.PAST_DUE:
            total_past_due = sub.days_past_due + days_elapsed
            if total_past_due <= sub.grace_period_days:
                return Subscription(
                    sub.account_id,
                    SubscriptionState.ACTIVE,
                    0,
                    sub.grace_period_days,
                    sub.reactivation_count + 1,
                )
            return Subscription(
                sub.account_id,
                SubscriptionState.SUSPENDED,
                total_past_due,
                sub.grace_period_days,
                sub.reactivation_count,
            )
        raise ValueError(f"Invalid transition: {sub.state} -> {event}")

    if event == "payment_failed":
        if sub.state == SubscriptionState.ACTIVE:
            return Subscription(
                sub.account_id,
                SubscriptionState.PAST_DUE,
                max(1, days_elapsed),
                sub.grace_period_days,
                sub.reactivation_count,
            )
        if sub.state == SubscriptionState.PAST_DUE:
            total_past_due = sub.days_past_due + days_elapsed
            if total_past_due <= sub.grace_period_days:
                return Subscription(
                    sub.account_id,
                    SubscriptionState.PAST_DUE,
                    total_past_due,
                    sub.grace_period_days,
                    sub.reactivation_count,
                )
            return Subscription(
                sub.account_id,
                SubscriptionState.SUSPENDED,
                total_past_due,
                sub.grace_period_days,
                sub.reactivation_count,
            )

    if event == "reactivate" and sub.state == SubscriptionState.SUSPENDED:
        return Subscription(
            sub.account_id,
            SubscriptionState.ACTIVE,
            0,
            sub.grace_period_days,
            sub.reactivation_count + 1,
        )

    raise ValueError(f"Invalid transition: {sub.state} -> {event}")
