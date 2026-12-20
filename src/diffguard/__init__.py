"""DiffGuard — 轻量确定性 Diff 验证内核（CLI + MCP）。"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    __version__: str

_CACHED_VERSION: str | None = None


def get_diffguard_version() -> str:
    """Return the installed DiffGuard package version via lazy `importlib.metadata` lookup."""
    global _CACHED_VERSION
    if _CACHED_VERSION is None:
        from importlib.metadata import PackageNotFoundError, version

        try:
            _CACHED_VERSION = version("diffguard")
        except PackageNotFoundError:
            _CACHED_VERSION = "0.0.0-dev"
    return _CACHED_VERSION


def __getattr__(name: str) -> str:
    if name == "__version__":
        return get_diffguard_version()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def hello(target: str = "DiffGuard") -> str:
    """Return a greeting string (kept for smoke-test compatibility)."""
    return f"Hello, {target}!"


def main() -> None:
    """Delegate package entrypoint to the Typer CLI application."""
    from diffguard.cli.main import app

    app()


__all__ = ["__version__", "get_diffguard_version", "hello", "main"]
