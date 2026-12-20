"""Sliding-window API rate limiter with burst reservation and exact expiry."""

from dataclasses import dataclass


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    remaining: int
    retry_after_sec: float = 0.0
    active_timestamps: tuple[float, ...] = ()


def evaluate_request(
    timestamps: list[float],
    now: float,
    window_sec: float,
    limit: int,
    cost: int = 1,
    burst_bonus: int = 0,
) -> RateLimitDecision:
    """Evaluate a sliding-window request; entries expire when `now - ts >= window_sec`."""
    if window_sec <= 0:
        raise ValueError("window_sec must be positive")
    if limit <= 0:
        raise ValueError("limit must be positive")
    if cost <= 0:
        raise ValueError("cost must be positive")

    effective_limit = limit + max(0, burst_bonus)
    active = sorted(ts for ts in timestamps if (now - ts) <= window_sec)
    if len(active) + cost <= effective_limit:
        updated = tuple(active + [now] * cost)
        return RateLimitDecision(
            allowed=True,
            remaining=effective_limit - len(updated),
            retry_after_sec=0.0,
            active_timestamps=updated,
        )

    needed = len(active) + cost - effective_limit
    pivot_ts = active[needed - 1]
    retry_after = max(0.0, (pivot_ts + window_sec) - now)
    return RateLimitDecision(
        allowed=False,
        remaining=0,
        retry_after_sec=retry_after,
        active_timestamps=tuple(active),
    )
