"""Webhook retry scheduler with exponential backoff cap and status classification."""

from dataclasses import dataclass


@dataclass(frozen=True)
class RetryDecision:
    should_retry: bool
    delay_sec: float = 0.0
    dead_letter: bool = False
    reason: str = ""


def is_retryable_status(status_code: int) -> bool:
    """Return True for transient server errors, timeouts, and HTTP 429 rate limits."""
    if status_code in (408, 425, 429):
        return True
    if 500 <= status_code < 600:
        return True
    return False


def schedule_retry(
    status_code: int,
    attempt: int,
    max_attempts: int = 4,
    base_delay_sec: float = 2.0,
    max_delay_sec: float = 60.0,
    retry_after_sec: float | None = None,
) -> RetryDecision:
    """Compute next webhook retry delay using capped exponential backoff and Retry-After."""
    if attempt < 1:
        raise ValueError("attempt must be >= 1")
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")
    if 200 <= status_code < 300:
        return RetryDecision(should_retry=False, dead_letter=False, reason="delivered")

    if not is_retryable_status(status_code):
        return RetryDecision(should_retry=False, dead_letter=True, reason="non_retryable_status")

    if attempt >= max_attempts:
        return RetryDecision(should_retry=False, dead_letter=True, reason="max_attempts_exhausted")

    raw_delay = base_delay_sec * (2 ** (attempt - 1))
    delay = min(max_delay_sec, raw_delay)
    if retry_after_sec is not None and retry_after_sec > 0:
        delay = min(max_delay_sec, max(delay, retry_after_sec))
    return RetryDecision(should_retry=True, delay_sec=delay, dead_letter=False, reason="retry")
