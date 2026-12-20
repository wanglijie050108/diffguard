"""SaaS usage billing calculator with proration, volume discount, and credit cap."""

from dataclasses import dataclass


@dataclass(frozen=True)
class PricingTier:
    up_to_units: int | None
    unit_price_cents: int


@dataclass(frozen=True)
class InvoiceSummary:
    billable_units: int
    subtotal_cents: int
    discount_cents: int
    credit_applied_cents: int
    total_cents: int
    unused_credit_cents: int = 0


def calculate_invoice(
    usage_units: int,
    tiers: list[PricingTier],
    included_units: int = 0,
    credit_cents: int = 0,
    proration_ratio: float = 1.0,
    discount_threshold_cents: int | None = None,
    discount_rate: float = 0.0,
) -> InvoiceSummary:
    """Compute a tiered invoice with proration, threshold discount, and credit floor."""
    if usage_units < 0:
        raise ValueError("usage_units must be non-negative")
    if not (0.0 < proration_ratio <= 1.0):
        raise ValueError("proration_ratio must be in (0, 1]")
    if not (0.0 <= discount_rate <= 1.0):
        raise ValueError("discount_rate must be in [0, 1]")

    scaled_included = int(max(0, included_units) * proration_ratio)
    billable = max(0, usage_units - scaled_included)
    remaining = billable
    lower_bound = 0
    raw_subtotal = 0

    for tier in tiers:
        if remaining <= 0:
            break
        if tier.up_to_units is None:
            band_units = remaining
        else:
            scaled_cap = int(tier.up_to_units * proration_ratio)
            capacity = max(0, scaled_cap - lower_bound)
            band_units = min(remaining, capacity)
            lower_bound = scaled_cap
        raw_subtotal += band_units * tier.unit_price_cents
        remaining -= band_units

    discount_cents = 0
    if (
        discount_threshold_cents is not None
        and discount_rate > 0.0
        and raw_subtotal >= discount_threshold_cents
    ):
        discount_cents = int(round(raw_subtotal * discount_rate))

    after_discount = max(0, raw_subtotal - discount_cents)
    available_credit = max(0, credit_cents)
    applied = min(after_discount, available_credit)
    total = max(0, after_discount - applied)
    unused_credit = available_credit - applied

    return InvoiceSummary(
        billable_units=billable,
        subtotal_cents=raw_subtotal,
        discount_cents=discount_cents,
        credit_applied_cents=applied,
        total_cents=total,
        unused_credit_cents=unused_credit,
    )
