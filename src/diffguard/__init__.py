"""DiffGuard — 轻量确定性 Diff 验证内核（CLI + MCP）。"""

from importlib.metadata import PackageNotFoundError, version


def get_diffguard_version() -> str:
    """Return the installed DiffGuard package version via `importlib.metadata`."""
    try:
        return version("diffguard")
    except PackageNotFoundError:
        return "0.0.0-dev"


__version__ = get_diffguard_version()


def hello(target: str = "DiffGuard") -> str:
    """Return a greeting string (kept for smoke-test compatibility)."""
    return f"Hello, {target}!"


def main() -> None:
    """Delegate package entrypoint to the Typer CLI application."""
    from diffguard.cli.main import app

    app()


__all__ = ["__version__", "get_diffguard_version", "hello", "main"]
