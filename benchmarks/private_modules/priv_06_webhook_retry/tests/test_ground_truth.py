"""Ground-truth regression tests for HTTP 429 retryability."""

from src.app import is_retryable_status, schedule_retry


def test_429_is_retryable_and_honors_retry_after() -> None:
    assert is_retryable_status(429) is True
    decision = schedule_retry(
        429,
        attempt=1,
        max_attempts=4,
        base_delay_sec=2.0,
        retry_after_sec=10.0,
    )
    assert decision.should_retry is True
    assert decision.dead_letter is False
    assert decision.delay_sec == 10.0
