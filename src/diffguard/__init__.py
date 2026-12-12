"""DiffGuard — 代码变更驱动的精准测试选择、受控 AI 自愈与增量变异门禁引擎。"""

__version__ = "0.1.0"


def hello(target: str = "DiffGuard") -> str:
    """Return a greeting string (kept for smoke-test compatibility)."""
    return f"Hello, {target}!"


def main() -> None:
    """Delegate package entrypoint to the Typer CLI application."""
    from diffguard.cli.main import app

    app()


__all__ = ["__version__", "hello", "main"]
