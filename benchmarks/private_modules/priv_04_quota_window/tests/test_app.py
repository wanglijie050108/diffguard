"""Baseline tests for sliding-window API rate limiter."""

from src.app import evaluate_request


def test_allows_under_limit() -> None:
    decision = evaluate_request([1.0, 2.0], now=5.0, window_sec=10.0, limit=3)
    assert decision.allowed is True
    assert decision.remaining == 0


def test_blocks_when_limit_full() -> None:
    decision = evaluate_request([1.0, 2.0, 3.0], now=5.0, window_sec=10.0, limit=3)
    assert decision.allowed is False
    assert decision.remaining == 0
