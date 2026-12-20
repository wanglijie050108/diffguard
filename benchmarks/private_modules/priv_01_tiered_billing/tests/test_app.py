"""Baseline tests for tiered billing calculator."""

import pytest
from src.app import PricingTier, calculate_invoice

TIERS = [
    PricingTier(up_to_units=100, unit_price_cents=10),
    PricingTier(up_to_units=None, unit_price_cents=5),
]


def test_basic_tiered_invoice() -> None:
    inv = calculate_invoice(150, TIERS, included_units=0, credit_cents=200)
    assert inv.billable_units == 150
    assert inv.subtotal_cents == 1250
    assert inv.credit_applied_cents == 200
    assert inv.total_cents == 1050


def test_included_units_zeroes_billable() -> None:
    inv = calculate_invoice(40, TIERS, included_units=50)
    assert inv.billable_units == 0
    assert inv.total_cents == 0


def test_negative_usage_rejected() -> None:
    with pytest.raises(ValueError):
        calculate_invoice(-1, TIERS)
