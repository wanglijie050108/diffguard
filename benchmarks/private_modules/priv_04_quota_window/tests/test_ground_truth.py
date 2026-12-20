"""Ground-truth regression tests for exact sliding-window expiry boundary."""

from src.app import evaluate_request


def test_entry_expires_at_exact_window_boundary() -> None:
    decision = evaluate_request([0.0, 2.0, 5.0], now=10.0, window_sec=10.0, limit=3)
    assert decision.allowed is True
    assert decision.remaining == 0
    assert decision.active_timestamps == (2.0, 5.0, 10.0)
