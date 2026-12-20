"""Ground-truth regression test for exact TTL expiry boundary."""

from src.app import Reservation, available_stock


def test_reservation_expired_at_exact_ttl_boundary() -> None:
    res = [Reservation("r1", "SKU-1", qty=4, expires_at=50.0)]
    assert available_stock(10, res, "SKU-1", now=50.0) == 10
