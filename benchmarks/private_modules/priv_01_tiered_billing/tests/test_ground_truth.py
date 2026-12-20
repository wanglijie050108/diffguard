"""Ground-truth regression tests for exact discount threshold boundary."""

from src.app import PricingTier, calculate_invoice

TIERS = [
    PricingTier(up_to_units=100, unit_price_cents=10),
    PricingTier(up_to_units=None, unit_price_cents=5),
]


def test_discount_applies_at_exact_threshold() -> None:
    inv = calculate_invoice(
        100,
        TIERS,
        discount_threshold_cents=1000,
        discount_rate=0.10,
    )
    assert inv.subtotal_cents == 1000
    assert inv.discount_cents == 100
    assert inv.total_cents == 900
