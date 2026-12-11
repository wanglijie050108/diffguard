from rich.console import Console
from rich.panel import Panel

console = Console()


def hello(target: str = "DiffGuard") -> str:
    """返回纯文本问候语（方便单元测试直接断言返回值）。"""
    return f"Hello, {target}!"


def main() -> None:
    """CLI 入口：用 rich 渲染带边框的彩色状态面板。"""
    msg = hello()
    console.print(
        Panel.fit(
            f"[bold green]✓ {msg}[/bold green]\n[cyan]Stage 0 工程骨架已就绪！[/cyan]",
            title="[bold yellow]DiffGuard[/bold yellow]",
            border_style="green",
        )
    )