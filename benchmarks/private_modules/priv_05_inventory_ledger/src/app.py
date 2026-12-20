"""Warehouse inventory reservation ledger with TTL expiry and partial release."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Reservation:
    reservation_id: str
    sku: str
    qty: int
    expires_at: float
    released_qty: int = 0
    released: bool = False


@dataclass(frozen=True)
class ReleaseResult:
    reservations: tuple[Reservation, ...]
    released_delta: int
    available_after: int


def available_stock(
    on_hand: int,
    reservations: list[Reservation],
    sku: str,
    now: float = 0.0,
) -> int:
    """Compute available stock; reservations expire when `now >= expires_at`."""
    if on_hand < 0:
        raise ValueError("on_hand must be non-negative")
    reserved = 0
    for r in reservations:
        if r.sku != sku or r.released:
            continue
        if now >= r.expires_at:
            continue
        reserved += max(0, r.qty - r.released_qty)
    return max(0, on_hand - reserved)


def release_reservation(
    on_hand: int,
    reservations: list[Reservation],
    reservation_id: str,
    release_qty: int | None = None,
    now: float = 0.0,
) -> ReleaseResult:
    """Idempotently release all or part of a reservation without double-releasing."""
    updated: list[Reservation] = []
    released_delta = 0
    target_sku = ""

    for r in reservations:
        if r.reservation_id != reservation_id:
            updated.append(r)
            continue
        target_sku = r.sku
        if r.released:
            updated.append(r)
            continue
        remaining = max(0, r.qty - r.released_qty)
        if remaining == 0:
            updated.append(
                Reservation(
                    reservation_id=r.reservation_id,
                    sku=r.sku,
                    qty=r.qty,
                    expires_at=r.expires_at,
                    released_qty=r.qty,
                    released=True,
                )
            )
            continue
        delta = remaining if release_qty is None else min(remaining, max(0, release_qty))
        new_released_qty = r.released_qty + delta
        is_fully_released = new_released_qty >= r.qty
        released_delta = delta
        updated.append(
            Reservation(
                reservation_id=r.reservation_id,
                sku=r.sku,
                qty=r.qty,
                expires_at=r.expires_at,
                released_qty=new_released_qty,
                released=is_fully_released,
            )
        )

    avail = available_stock(on_hand, updated, target_sku, now=now) if target_sku else on_hand
    return ReleaseResult(
        reservations=tuple(updated),
        released_delta=released_delta,
        available_after=avail,
    )
