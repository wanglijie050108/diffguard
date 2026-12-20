"""Webhook retry scheduler (baseline)."""

from dataclasses import dataclass


@dataclass(frozen=True)
class RetryDecision:
    should_retry: bool
    delay_sec: float = 0.0
    dead_letter: bool = False


def schedule_retry(
    status_code: int,
    attempt: int,
    max_attempts: int = 4,
    base_delay_sec: float = 2.0,
) -> RetryDecision:
    """Retry on 5xx responses up to max_attempts."""
    if 500 <= status_code < 600 and attempt < max_attempts:
        return RetryDecision(should_retry=True, delay_sec=base_delay_sec * attempt)
    return RetryDecision(should_retry=False, dead_letter=(status_code >= 500))
