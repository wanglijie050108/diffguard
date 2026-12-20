"""Warehouse inventory ledger (baseline)."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Reservation:
    reservation_id: str
    sku: str
    qty: int
    expires_at: float
    released: bool = False


def available_stock(
    on_hand: int,
    reservations: list[Reservation],
    sku: str,
) -> int:
    """Compute available stock by subtracting matching unreleased reservations."""
    reserved = sum(r.qty for r in reservations if r.sku == sku and not r.released)
    return max(0, on_hand - reserved)
