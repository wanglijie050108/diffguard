"""Typer CLI entrypoint for DiffGuard (index, select, run, serve)."""

import asyncio
import json
from pathlib import Path

import typer
import uvicorn
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from diffguard.config import DiffGuardConfig
from diffguard.diff_engine.git_parser import parse_diff_text, run_git_diff
from diffguard.diff_engine.symbol_locator import enrich_file_diffs
from diffguard.impact.call_graph import CallGraphEngine
from diffguard.impact.coverage_map import CoverageMapIndex
from diffguard.impact.selector import ImpactSelector
from diffguard.models.pipeline import GateStatus, RunConfig
from diffguard.pipeline.orchestrator import PipelineOrchestrator
from diffguard.reporters.markdown import render_markdown_report
from diffguard.server.app import create_app, is_git_repo
from diffguard.server.db import RunStore

app = typer.Typer(
    name="diffguard",
    help="DiffGuard: Diff-Aware Precision Testing & Agentic Mutation-Gated CI Engine",
    no_args_is_help=True,
)
console = Console()


@app.command()
def index(
    repo: Path = typer.Option(Path("."), "--repo", help="Path to target Git repository"),
    test_cmd: str = typer.Option("pytest", "--test-cmd", help="Test command for coverage map"),
    src_dir: str = typer.Option("src", "--src-dir", help="Source directory for coverage"),
) -> None:
    """Build static call graph and dynamic coverage-to-test index for the repository."""
    resolved = repo.resolve()
    console.print(f"[cyan]Indexing repository:[/cyan] {resolved}")

    cg = CallGraphEngine()
    cg.build(resolved)
    console.print(
        f"[green]Static Call Graph built:[/green] {cg.graph.number_of_nodes()} nodes, "
        f"{cg.graph.number_of_edges()} edges"
    )

    cov_idx = CoverageMapIndex.run_and_build(
        repo_root=resolved,
        src_dir=src_dir,
        test_cmd=test_cmd,
    )
    console.print(
        f"[green]Dynamic Coverage Map built:[/green] {len(cov_idx.all_tests)} tests, "
        f"{len(cov_idx.line_to_tests)} measured files"
    )


@app.command()
def select(
    repo: Path = typer.Option(Path("."), "--repo", help="Path to target Git repository"),
    base: str = typer.Option("HEAD~1", "--base", help="Base commit/branch"),
    head: str = typer.Option("HEAD", "--head", help="Head commit/branch"),
    output: Path | None = typer.Option(None, "--output", help="Optional JSON output file"),
) -> None:
    """Run hybrid static+dynamic Regression Test Selection (RTS) on a Git diff."""
    resolved = repo.resolve()
    cfg = DiffGuardConfig()

    diff_text = run_git_diff(resolved, base=base, head=head)
    file_diffs = enrich_file_diffs(resolved, parse_diff_text(diff_text))

    cg = CallGraphEngine()
    cg.build(resolved)

    cov_cache = CoverageMapIndex.default_cache_path(resolved)
    cov_idx = CoverageMapIndex.load(cov_cache) if cov_cache.is_file() else None

    selector = ImpactSelector(
        call_graph=cg,
        coverage_index=cov_idx,
        max_bfs_depth=cfg.max_bfs_depth,
        max_index_commit_lag=cfg.max_index_commit_lag,
    )
    result = selector.select(resolved, file_diffs, head_ref=head)

    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(result.model_dump_json(indent=2), encoding="utf-8")
        console.print(f"[green]Saved selection result to[/green] {output}")

    table = Table(title="DiffGuard Precision Test Selection")
    table.add_column("Metric", style="bold")
    table.add_column("Value")
    table.add_row(
        "Selected / Total",
        f"{len(result.selected_tests)} / {result.total_tests_in_repo}",
    )
    table.add_row("Reduction Ratio", f"{result.reduction_ratio:.1%}")
    table.add_row("Fallback Full Run", str(result.fallback_full_run))
    if result.fallback_reason:
        table.add_row("Fallback Reason", result.fallback_reason)
    console.print(table)


@app.command()
def run(
    repo: Path = typer.Option(Path("."), "--repo", help="Path to target Git repository"),
    base: str = typer.Option("HEAD~1", "--base", help="Base commit/branch"),
    head: str = typer.Option("HEAD", "--head", help="Head commit/branch"),
    budget_usd: float = typer.Option(0.50, "--budget-usd", help="Max LLM spend in USD"),
    export_patch: Path | None = typer.Option(
        None, "--export-patch", help="Output path for git .patch file"
    ),
    report_out: Path | None = typer.Option(
        None, "--report-out", help="Output path for Markdown report"
    ),
    no_ai: bool = typer.Option(False, "--no-ai", help="Run RTS + mutation gate without LLM calls"),
    json_out: Path | None = typer.Option(None, "--json-out", help="Optional GateVerdict JSON path"),
    save_db: bool = typer.Option(
        True, "--save-db/--no-save-db", help="Persist run verdict to SQLite dashboard DB"
    ),
    db: Path | None = typer.Option(
        None, "--db", help="Optional SQLite DB path (defaults to <repo>/.diffguard/diffguard.db)"
    ),
) -> None:
    """Execute full DiffGuard PR quality gate pipeline."""
    cfg = DiffGuardConfig()
    run_cfg = RunConfig(
        repo_path=repo.resolve(),
        base_ref=base,
        head_ref=head,
        budget_usd=budget_usd,
        no_ai=no_ai,
        export_patch_path=export_patch,
        report_out_path=report_out,
    )
    orchestrator = PipelineOrchestrator(config=cfg)
    verdict = asyncio.run(orchestrator.run(run_cfg))

    if save_db:
        try:
            target_db = (
                db.resolve()
                if db is not None
                else run_cfg.repo_path / ".diffguard" / "diffguard.db"
            )
            RunStore(target_db).save_completed_verdict(
                verdict=verdict,
                repo_path=str(run_cfg.repo_path),
                base_ref=base,
                head_ref=head,
                report_markdown=render_markdown_report(verdict),
            )
        except Exception as exc:
            console.print(f"[yellow]Warning: failed to persist run to DB: {exc}[/yellow]")

    if json_out is not None:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(json.dumps(verdict.model_dump(mode="json"), indent=2), encoding="utf-8")

    color = {
        GateStatus.PASS: "green",
        GateStatus.WARN: "yellow",
        GateStatus.FAIL: "red",
    }[verdict.status]
    mut_str = (
        f"{verdict.mutation_summary.mutation_score:.1%}"
        if verdict.mutation_summary is not None
        else "N/A"
    )
    console.print(
        Panel.fit(
            f"[bold {color}]Gate Status: {verdict.status.value}[/bold {color}]\n"
            f"Run ID: {verdict.run_id}\n"
            f"RTS Selected: {len(verdict.impact.selected_tests)}"
            f"/{verdict.impact.total_tests_in_repo} "
            f"(Reduction {verdict.impact.reduction_ratio:.1%})\n"
            f"Incremental Line Cov: {verdict.incremental_line_coverage:.1%} | "
            f"Branch Cov: {verdict.incremental_branch_coverage:.1%}\n"
            f"Mutation Score: {mut_str} | Flaky Rejected: {verdict.flaky_rejected_count}\n"
            f"LLM Cost: ${verdict.total_cost_usd:.4f} ({verdict.total_tokens} tokens)",
            title="DiffGuard Result",
            border_style=color,
        )
    )

    if verdict.status == GateStatus.FAIL:
        raise typer.Exit(code=1)


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", "--host", help="Bind host"),
    port: int = typer.Option(8000, "--port", help="Bind port"),
    db: Path | None = typer.Option(
        None, "--db", help="SQLite DB path (defaults to DIFFGUARD_SERVER_DB_PATH)"
    ),
) -> None:
    """Start DiffGuard V2.0 FastAPI + SQLite dashboard and GitHub webhook server."""
    cfg = DiffGuardConfig()
    resolved_db = (db or Path(cfg.server_db_path)).resolve()
    cwd = Path.cwd().resolve()
    if not is_git_repo(cwd):
        console.print(
            "[yellow]Warning: current directory is not a Git repository "
            f"({cwd}). Triggered runs with repo_path='.' will be rejected.[/yellow]"
        )
    console.print(
        Panel.fit(
            f"[bold green]DiffGuard V2.0 Server Starting[/bold green]\n"
            f"Dashboard : http://{host}:{port}/\n"
            f"OpenAPI   : http://{host}:{port}/docs\n"
            f"SQLite DB : {resolved_db}",
            title="DiffGuard Serve (V2.0)",
            border_style="green",
        )
    )
    web_app = create_app(config=cfg, db_path=resolved_db)
    uvicorn.run(web_app, host=host, port=port)


if __name__ == "__main__":
    app()
