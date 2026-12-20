"""SaaS usage billing calculator (baseline version)."""

from dataclasses import dataclass


@dataclass(frozen=True)
class PricingTier:
    up_to_units: int | None
    unit_price_cents: int


@dataclass(frozen=True)
class InvoiceSummary:
    billable_units: int
    subtotal_cents: int
    credit_applied_cents: int
    total_cents: int


def calculate_invoice(
    usage_units: int,
    tiers: list[PricingTier],
    included_units: int = 0,
    credit_cents: int = 0,
) -> InvoiceSummary:
    """Compute a simple tiered invoice for the given usage units."""
    if usage_units < 0:
        raise ValueError("usage_units must be non-negative")
    billable = max(0, usage_units - max(0, included_units))
    remaining = billable
    lower_bound = 0
    subtotal = 0

    for tier in tiers:
        if remaining <= 0:
            break
        if tier.up_to_units is None:
            band_units = remaining
        else:
            capacity = max(0, tier.up_to_units - lower_bound)
            band_units = min(remaining, capacity)
            lower_bound = tier.up_to_units
        subtotal += band_units * tier.unit_price_cents
        remaining -= band_units

    applied = min(subtotal, max(0, credit_cents))
    return InvoiceSummary(
        billable_units=billable,
        subtotal_cents=subtotal,
        credit_applied_cents=applied,
        total_cents=subtotal - applied,
    )
