"""API rate limiter (baseline fixed-count check)."""

from dataclasses import dataclass


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    remaining: int
    retry_after_sec: float = 0.0


def evaluate_request(
    timestamps: list[float],
    now: float,
    window_sec: float,
    limit: int,
) -> RateLimitDecision:
    """Allow request if total timestamps in history are below limit."""
    del window_sec, now
    if len(timestamps) < limit:
        return RateLimitDecision(allowed=True, remaining=limit - len(timestamps) - 1)
    return RateLimitDecision(allowed=False, remaining=0, retry_after_sec=1.0)
