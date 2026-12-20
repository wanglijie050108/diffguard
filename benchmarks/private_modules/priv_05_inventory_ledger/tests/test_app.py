"""Baseline tests for warehouse inventory ledger."""

from src.app import Reservation, available_stock


def test_active_reservation_reduces_stock() -> None:
    res = [Reservation("r1", "SKU-1", qty=3, expires_at=100.0)]
    assert available_stock(10, res, "SKU-1") == 7


def test_released_reservation_ignored() -> None:
    res = [Reservation("r1", "SKU-1", qty=3, expires_at=100.0, released=True)]
    assert available_stock(10, res, "SKU-1") == 10


def test_other_sku_ignored() -> None:
    res = [Reservation("r1", "SKU-2", qty=5, expires_at=100.0)]
    assert available_stock(10, res, "SKU-1") == 10
