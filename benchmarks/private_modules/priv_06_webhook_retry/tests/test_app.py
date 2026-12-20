"""Baseline tests for webhook retry scheduler."""

from src.app import schedule_retry


def test_retries_on_503() -> None:
    decision = schedule_retry(503, attempt=1, max_attempts=4, base_delay_sec=2.0)
    assert decision.should_retry is True
    assert decision.delay_sec == 2.0


def test_stops_at_max_attempts() -> None:
    decision = schedule_retry(500, attempt=4, max_attempts=4)
    assert decision.should_retry is False
    assert decision.dead_letter is True


def test_404_not_retried() -> None:
    decision = schedule_retry(404, attempt=1, max_attempts=4)
    assert decision.should_retry is False
