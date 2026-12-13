"""Unit tests for shared path and duration utilities."""

from diffguard.utils import format_duration_ms


def test_format_duration_ms_basic() -> None:
    assert format_duration_ms(450) == "450ms"
    assert format_duration_ms(1250) == "1.25s"
