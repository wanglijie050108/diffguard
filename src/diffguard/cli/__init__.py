"""Lazy-loading Typer CLI package (avoids RuntimeWarning on `python -m diffguard.cli.main`)."""

from typing import Any


def __getattr__(name: str) -> Any:
    if name == "app":
        from diffguard.cli.main import app

        return app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["app"]
