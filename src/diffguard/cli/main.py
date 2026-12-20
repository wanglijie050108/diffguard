"""Fast, lazy-loading Typer CLI for DiffGuard (check, fix, init, select, index, mcp, run)."""

import asyncio
import json
from pathlib import Path
from typing import Literal

import typer

app = typer.Typer(
    name="diffguard",
    help="DiffGuard: Fast Diff-Aware Precision Testing, AST Mutation Verifier & Coding-Agent MCP",
    no_args_is_help=True,
)


def _fmt_pct(val: float | None) -> str:
    return f"{val:.1%}" if val is not None else "N/A"


def _format_agent_brief(verdict: object, target_files: dict[str, str]) -> str:
    """Render a compact, token-efficient diagnostic briefing for Coding Agents & scripts."""
    from diffguard.models.pipeline import GateVerdict

    assert isinstance(verdict, GateVerdict)
    ms = verdict.mutation_summary
    lines = [
        f"DIFFGUARD_STATUS: {verdict.status.value}",
        (
            f"RTS_SELECTED: {len(verdict.impact.selected_tests)}/"
            f"{verdict.impact.total_tests_in_repo} "
            f"(reduction={verdict.impact.reduction_ratio:.1%}, "
            f"fallback={verdict.impact.fallback_full_run})"
        ),
        (
            f"INCREMENTAL_COVERAGE: line={_fmt_pct(verdict.incremental_line_coverage)}, "
            f"branch={_fmt_pct(verdict.incremental_branch_coverage)}"
        ),
    ]
    if ms is not None:
        cov_mut_str = _fmt_pct(ms.covered_mutation_score)
        lines.append(
            f"MUTATION_SCORE: {_fmt_pct(ms.mutation_score)} "
            f"(covered_only={cov_mut_str}, killed={ms.killed}, "
            f"survived={ms.survived}, no_coverage={ms.no_coverage}, "
            f"no_tests={ms.no_tests}, invalid={ms.invalid}, "
            f"unsafe_local={ms.unsafe_local}, unsafe_skipped={ms.unsafe_skipped}, "
            f"hook_missed={ms.hook_missed}, timeout={ms.timeout_count}, "
            f"hook_fallbacks={verdict.hook_fallback_count}, "
            f"evaluated={ms.total_generated}/{ms.total_candidates})"
        )
    if verdict.untracked_non_py_files:
        lines.append("UNTRACKED_NON_PY_CHANGES:")
        for nfp in verdict.untracked_non_py_files:
            lines.append(f"- {nfp}")
    if ms is not None and ms.unsafe_warnings:
        lines.append("UNSAFE_LOCAL_WARNINGS:")
        for warn in ms.unsafe_warnings:
            lines.append(f"- {warn}")
    if verdict.suspected_bugs:
        lines.append("BASELINE_OR_ORACLE_FAILURES:")
        for b in verdict.suspected_bugs:
            lines.append(f"- {b.failed_test_name} [{b.category.value}]: {b.error_summary}")
    if verdict.uncovered_lines_by_file:
        lines.append("UNCOVERED_CHANGED_LINES:")
        for fp, ln_list in sorted(verdict.uncovered_lines_by_file.items()):
            tgt = target_files.get(fp, "")
            tgt_hint = f" -> add tests in `{tgt}`" if tgt else ""
            lines.append(f"- {fp}: {', '.join(str(x) for x in ln_list)}{tgt_hint}")
    if ms is not None and ms.no_coverage_mutants:
        lines.append("NO_COVERAGE_MUTANTS:")
        for m in ms.no_coverage_mutants:
            tgt = target_files.get(m.file_path, "")
            tgt_part = f" (edit `{tgt}`)" if tgt else ""
            lines.append(
                f"- {m.file_path}:{m.line_no} [{m.operator_name}]{tgt_part}: "
                f"`{m.original_code}` -> `{m.mutated_code}`"
            )
            if m.kill_hint:
                lines.append(f"  KILL_HINT: {m.kill_hint}")
    if ms is not None and ms.survived_mutants:
        lines.append("SURVIVED_MUTANTS:")
        for m in ms.survived_mutants:
            tgt = target_files.get(m.file_path, "")
            tgt_part = f" (edit `{tgt}`)" if tgt else ""
            lines.append(
                f"- {m.file_path}:{m.line_no} [{m.operator_name}]{tgt_part}: "
                f"`{m.original_code}` -> `{m.mutated_code}`"
            )
            if m.kill_hint:
                lines.append(f"  KILL_HINT: {m.kill_hint}")
    return "\n".join(lines)


@app.command()
def init(
    repo: Path = typer.Option(Path("."), "--repo", help="Path to target Git repository"),
    claude: bool = typer.Option(
        True,
        "--claude/--no-claude",
        help="Configure `.mcp.json` for Claude Code",
    ),
    cursor: bool = typer.Option(
        True,
        "--cursor/--no-cursor",
        help="Configure `.cursor/mcp.json` and `.cursor/rules/diffguard.mdc` for Cursor",
    ),
    antigravity: bool = typer.Option(
        True,
        "--antigravity/--no-antigravity",
        help="Configure `.agents/rules/diffguard.md` for Antigravity self-review",
    ),
    pre_push: bool = typer.Option(
        False,
        "--pre-push/--no-pre-push",
        help="Install fast local `.git/hooks/pre-push` check (skippable via DIFFGUARD_SKIP=1)",
    ),
) -> None:
    """One-command setup for Claude Code, Cursor, Antigravity, and Git hooks."""
    from rich.console import Console
    from rich.panel import Panel

    from diffguard.cli.init_setup import initialize_repository

    resolved = repo.resolve()
    configured = initialize_repository(
        resolved,
        enable_claude_mcp=claude,
        enable_cursor=cursor,
        enable_antigravity=antigravity,
        enable_pre_push=pre_push,
    )
    console = Console()
    items = "\n".join(f"• {item}" for item in configured) or "• Already up to date"
    console.print(
        Panel.fit(
            f"[bold green]DiffGuard initialized in:[/bold green] {resolved}\n{items}\n\n"
            "Try your first zero-LLM local verification:\n"
            "  [cyan]diffguard check[/cyan]",
            title="DiffGuard Init",
            border_style="green",
        )
    )


@app.command()
def check(
    repo: Path = typer.Option(Path("."), "--repo", help="Path to target Git repository"),
    base: str = typer.Option("HEAD", "--base", help="Base ref to compare against (HEAD, main)"),
    head: str = typer.Option("HEAD", "--head", help="Head ref when --committed is used"),
    working_tree: bool = typer.Option(
        True,
        "--working-tree/--committed",
        help="Verify live uncommitted working-tree changes (default) or committed base..head",
    ),
    staged: bool = typer.Option(
        False,
        "--staged",
        help="Verify staged index changes (`git diff --cached`)",
    ),
    fast: bool = typer.Option(
        False,
        "--fast",
        help="Instant static RTS check when no coverage cache exists yet (skips full-suite warmup)",
    ),
    src_dir: str = typer.Option(
        "", "--src-dir", help="Override source dir (auto-detected if empty)"
    ),
    max_mutants: int = typer.Option(20, "--max-mutants", help="Max stratified mutants (0 = all)"),
    skip_unsafe_local: bool = typer.Option(
        True,
        "--skip-unsafe-local/--no-skip-unsafe-local",
        help="Skip mutating functions with high-risk destructive calls (`rmtree`/`os.system`/SQL)",
    ),
    target_python: str = typer.Option("", "--target-python", help="Target repo Python executable"),
    output_format: Literal["rich", "agent", "json", "markdown"] = typer.Option(
        "rich",
        "--format",
        "-f",
        help="Output format: rich (terminal UI), agent (compact prompt), json, or markdown",
    ),
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Shorthand for `--format json`",
    ),
    fail_on_warn: bool = typer.Option(False, "--fail-on-warn", help="Exit 1 on WARN as well"),
) -> None:
    """Fast zero-LLM deterministic check (RTS + incremental coverage + line-routed AST mutation)."""
    from diffguard.config import DiffGuardConfig
    from diffguard.diff_engine.git_parser import parse_diff_text, run_git_diff
    from diffguard.models.diff import ChangeType
    from diffguard.models.pipeline import GateStatus, RunConfig
    from diffguard.pipeline.orchestrator import PipelineOrchestrator
    from diffguard.reporters.markdown import render_markdown_report
    from diffguard.utils import detect_repo_src_dir, resolve_target_test_path

    resolved = repo.resolve()
    base_cfg = DiffGuardConfig()
    eff_src = src_dir.strip() or detect_repo_src_dir(resolved, base_cfg.src_dir)
    updates: dict[str, object] = {
        "src_dir": eff_src,
        "max_mutants_per_run": max(0, max_mutants),
        "skip_unsafe_local": skip_unsafe_local,
        "sandbox_mode": "local" if base_cfg.sandbox_mode == "auto" else base_cfg.sandbox_mode,
    }
    if target_python.strip():
        updates["target_python"] = target_python.strip()
    cfg = base_cfg.model_copy(update=updates)

    eff_working_tree = False if staged else working_tree
    eff_base = (
        "HEAD~1"
        if (not eff_working_tree and not staged and base == "HEAD" and head == "HEAD")
        else base
    )

    run_cfg = RunConfig(
        repo_path=resolved,
        base_ref=eff_base,
        head_ref=head,
        working_tree=eff_working_tree,
        staged=staged,
        fast_static_only=fast,
        no_ai=True,
    )
    verdict = asyncio.run(PipelineOrchestrator(config=cfg).run(run_cfg))
    fmt = "json" if as_json else output_format

    if fmt == "json":
        typer.echo(json.dumps(verdict.model_dump(mode="json"), indent=2, ensure_ascii=False))
    elif fmt == "markdown":
        typer.echo(render_markdown_report(verdict))
    elif fmt == "agent":
        raw_diff = run_git_diff(
            resolved,
            base=eff_base,
            head=head,
            working_tree=eff_working_tree,
            staged=staged,
        )
        target_files = {
            fd.file_path: resolve_target_test_path(
                resolved,
                fd.file_path,
                eff_src,
                selected_tests=verdict.impact.selected_tests,
            )
            for fd in parse_diff_text(raw_diff)
            if not fd.is_test_file
            and fd.change_type != ChangeType.DELETED
            and fd.file_path.endswith(".py")
        }
        typer.echo(_format_agent_brief(verdict, target_files))
    else:
        from rich.console import Console
        from rich.panel import Panel
        from rich.table import Table

        console = Console()
        color = {
            GateStatus.PASS: "green",
            GateStatus.WARN: "yellow",
            GateStatus.FAIL: "red",
        }[verdict.status]
        ms = verdict.mutation_summary
        if ms is not None and ms.mutation_score is not None:
            killed_total = ms.killed
            valid_total = killed_total + ms.survived + ms.no_coverage
            mut_str = (
                f"{ms.mutation_score:.1%} ({killed_total}/{valid_total}, "
                f"covered-only={_fmt_pct(ms.covered_mutation_score)})"
            )
        else:
            mut_str = "N/A"
        sel_cnt = len(verdict.impact.selected_tests)
        tot_cnt = verdict.impact.total_tests_in_repo
        extra_notes: list[str] = []
        if verdict.untracked_non_py_files:
            extra_notes.append(
                "[yellow]UNTRACKED_NON_PY_CHANGES:[/yellow] "
                + ", ".join(verdict.untracked_non_py_files)
            )
        if verdict.hook_fallback_count:
            extra_notes.append(f"[yellow]Hook Fallbacks:[/yellow] {verdict.hook_fallback_count}")
        if ms is not None and ms.unsafe_skipped:
            extra_notes.append(f"[yellow]Unsafe Mutants Skipped:[/yellow] {ms.unsafe_skipped}")
        if ms is not None and (
            ms.invalid or ms.unsafe_local or ms.hook_missed or ms.no_tests or ms.timeout_count
        ):
            extra_notes.append(
                f"[yellow]Excluded:[/yellow] invalid={ms.invalid}, unsafe_local={ms.unsafe_local}, "
                f"hook_missed={ms.hook_missed}, no_tests={ms.no_tests}, timeout={ms.timeout_count}"
            )
        extra_block = ("\n" + "\n".join(extra_notes)) if extra_notes else ""
        console.print(
            Panel.fit(
                f"[bold {color}]Gate Status: {verdict.status.value}[/bold {color}]\n"
                f"RTS Selected: {sel_cnt}/{tot_cnt} "
                f"(Reduction {verdict.impact.reduction_ratio:.1%})\n"
                f"Incremental Line Cov: {_fmt_pct(verdict.incremental_line_coverage)} | "
                f"Branch Cov: {_fmt_pct(verdict.incremental_branch_coverage)}\n"
                f"Mutation Score: {mut_str}{extra_block}",
                title="DiffGuard Check (Zero-LLM)",
                border_style=color,
            )
        )
        if ms is not None and ms.unsafe_warnings:
            for warn_line in ms.unsafe_warnings:
                console.print(f"[yellow]WARNING:[/yellow] {warn_line}")

        if verdict.uncovered_lines_by_file:
            cov_table = Table(title="Uncovered Changed Lines")
            cov_table.add_column("File", style="cyan")
            cov_table.add_column("Uncovered Lines", style="yellow")
            for fp, ln_list in sorted(verdict.uncovered_lines_by_file.items()):
                cov_table.add_row(fp, ", ".join(str(x) for x in ln_list))
            console.print(cov_table)

        if ms is not None and ms.no_coverage_mutants:
            nc_table = Table(title="No-Coverage Mutants (Add Reaching Test First)")
            nc_table.add_column("Location", style="cyan")
            nc_table.add_column("Mutation", style="yellow")
            nc_table.add_column("Action", style="white")
            for m in ms.no_coverage_mutants:
                nc_table.add_row(
                    f"{m.file_path}:{m.line_no}",
                    f"{m.original_code} -> {m.mutated_code}",
                    m.kill_hint or m.operator_name,
                )
            console.print(nc_table)

        if ms is not None and ms.survived_mutants:
            mut_table = Table(title="Survived Mutants (Actionable Blind Spots)")
            mut_table.add_column("Location", style="cyan")
            mut_table.add_column("Mutation", style="red")
            mut_table.add_column("How to Kill", style="white")
            for m in ms.survived_mutants:
                mut_table.add_row(
                    f"{m.file_path}:{m.line_no}",
                    f"{m.original_code} -> {m.mutated_code}",
                    m.kill_hint or m.operator_name,
                )
            console.print(mut_table)

    if verdict.status == GateStatus.FAIL or (fail_on_warn and verdict.status == GateStatus.WARN):
        raise typer.Exit(code=1)


@app.command()
def fix(
    repo: Path = typer.Option(Path("."), "--repo", help="Path to target Git repository"),
    base: str = typer.Option("HEAD", "--base", help="Base ref to compare against (HEAD, main)"),
    head: str = typer.Option("HEAD", "--head", help="Head ref when --committed is used"),
    working_tree: bool = typer.Option(
        True,
        "--working-tree/--committed",
        help="Complete missing tests for live working-tree changes (default) or committed range",
    ),
    staged: bool = typer.Option(
        False, "--staged", help="Target staged index (`git diff --cached`)"
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Preview unified diff without writing accepted tests to disk",
    ),
    budget_usd: float = typer.Option(0.30, "--budget-usd", help="Max LLM spend in USD"),
    export_patch: Path | None = typer.Option(None, "--export-patch", help="Optional .patch file"),
    skip_unsafe_local: bool = typer.Option(
        True,
        "--skip-unsafe-local/--no-skip-unsafe-local",
        help="Skip mutating functions with high-risk destructive calls (`rmtree`/`os.system`/SQL)",
    ),
    target_python: str = typer.Option("", "--target-python", help="Target repo Python executable"),
) -> None:
    """Generate & heal missing boundary tests in-place into existing `tests/test_*.py` modules."""
    from rich.console import Console
    from rich.panel import Panel

    from diffguard.config import DiffGuardConfig
    from diffguard.models.pipeline import GateStatus, RunConfig
    from diffguard.pipeline.orchestrator import PipelineOrchestrator
    from diffguard.utils import detect_repo_src_dir

    resolved = repo.resolve()
    base_cfg = DiffGuardConfig()
    updates: dict[str, object] = {
        "src_dir": detect_repo_src_dir(resolved, base_cfg.src_dir),
        "skip_unsafe_local": skip_unsafe_local,
    }
    if target_python.strip():
        updates["target_python"] = target_python.strip()
    cfg = base_cfg.model_copy(update=updates)

    eff_working_tree = False if staged else working_tree
    eff_base = (
        "HEAD~1"
        if (not eff_working_tree and not staged and base == "HEAD" and head == "HEAD")
        else base
    )
    run_cfg = RunConfig(
        repo_path=resolved,
        base_ref=eff_base,
        head_ref=head,
        working_tree=eff_working_tree,
        staged=staged,
        apply_changes=not dry_run,
        budget_usd=budget_usd,
        no_ai=False,
        export_patch_path=export_patch,
    )
    verdict = asyncio.run(PipelineOrchestrator(config=cfg).run(run_cfg))

    console = Console()
    color = {
        GateStatus.PASS: "green",
        GateStatus.WARN: "yellow",
        GateStatus.FAIL: "red",
    }[verdict.status]
    mut_str = _fmt_pct(
        verdict.mutation_summary.mutation_score if verdict.mutation_summary is not None else None
    )
    if dry_run and verdict.generated_patch_content:
        typer.echo(verdict.generated_patch_content)
    applied_line = (
        f"\nUpdated Test Files: {', '.join(verdict.applied_test_files)}"
        if verdict.applied_test_files
        else ""
    )
    console.print(
        Panel.fit(
            f"[bold {color}]Gate Status: {verdict.status.value}[/bold {color}]\n"
            f"Incremental Line Cov: {_fmt_pct(verdict.incremental_line_coverage)} | "
            f"Mutation Score: {mut_str}\n"
            f"LLM Cost: ${verdict.total_cost_usd:.4f} ({verdict.total_tokens} tokens)"
            f"{applied_line}",
            title="DiffGuard Fix (AST Non-Destructive Merge)",
            border_style=color,
        )
    )
    if verdict.status == GateStatus.FAIL:
        raise typer.Exit(code=1)


@app.command()
def select(
    repo: Path = typer.Option(Path("."), "--repo", help="Path to target Git repository"),
    base: str = typer.Option("HEAD~1", "--base", help="Base commit/branch"),
    head: str = typer.Option("HEAD", "--head", help="Head commit/branch"),
    working_tree: bool = typer.Option(
        False,
        "--working-tree",
        help="Select tests for live uncommitted working-tree changes (+ untracked .py files)",
    ),
    staged: bool = typer.Option(
        False,
        "--staged",
        help="Select tests for staged index (`git diff --cached`)",
    ),
    fast: bool = typer.Option(
        False,
        "--fast",
        help="Use static call-graph + filename convention when coverage index is missing",
    ),
    raw: bool = typer.Option(
        False,
        "--raw",
        help="Print selected pytest node IDs one per line for direct piping to `pytest`",
    ),
    output: Path | None = typer.Option(None, "--output", help="Optional JSON output file"),
) -> None:
    """Run hybrid Dynamic+Static Regression Test Selection (RTS) on a Git diff."""
    from diffguard.config import DiffGuardConfig
    from diffguard.diff_engine.git_parser import parse_diff_text, run_git_diff
    from diffguard.diff_engine.symbol_locator import enrich_file_diffs
    from diffguard.impact.call_graph import CallGraphEngine
    from diffguard.impact.coverage_map import CoverageMapIndex
    from diffguard.impact.selector import ImpactSelector

    resolved = repo.resolve()
    cfg = DiffGuardConfig()
    eff_base = "HEAD" if ((working_tree or staged) and base == "HEAD~1") else base

    diff_text = run_git_diff(
        resolved,
        base=eff_base,
        head=head,
        working_tree=working_tree,
        staged=staged,
    )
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
    result = selector.select(
        resolved,
        file_diffs,
        head_ref=head,
        working_tree=working_tree,
        staged=staged,
        allow_static_cold_start=fast,
    )

    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(result.model_dump_json(indent=2), encoding="utf-8")

    if raw:
        for tid in result.selected_tests:
            typer.echo(tid)
        return

    from rich.console import Console
    from rich.table import Table

    console = Console()
    if output is not None:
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
def index(
    repo: Path = typer.Option(Path("."), "--repo", help="Path to target Git repository"),
    test_cmd: str = typer.Option("pytest", "--test-cmd", help="Test command for coverage map"),
    src_dir: str = typer.Option("", "--src-dir", help="Source directory (auto-detected if empty)"),
    target_python: str = typer.Option(
        "",
        "--target-python",
        help="Optional Python interpreter for target repository (.venv auto-detected if empty)",
    ),
) -> None:
    """Build static call graph and dynamic coverage-to-test index for the repository."""
    from rich.console import Console

    from diffguard.config import DiffGuardConfig
    from diffguard.impact.call_graph import CallGraphEngine
    from diffguard.impact.coverage_map import CoverageMapIndex
    from diffguard.utils import detect_repo_src_dir

    console = Console()
    resolved = repo.resolve()
    cfg = DiffGuardConfig()
    eff_src = src_dir.strip() or detect_repo_src_dir(resolved, cfg.src_dir)
    eff_python = target_python or cfg.target_python
    console.print(f"[cyan]Indexing repository:[/cyan] {resolved} (src_dir={eff_src})")

    cg = CallGraphEngine()
    cg.build(resolved)
    console.print(
        f"[green]Static Call Graph built:[/green] {cg.graph.number_of_nodes()} nodes, "
        f"{cg.graph.number_of_edges()} edges"
    )

    cov_idx = CoverageMapIndex.run_and_build(
        repo_root=resolved,
        src_dir=eff_src,
        test_cmd=test_cmd,
        python_exe=eff_python,
    )
    console.print(
        f"[green]Dynamic Coverage Map built:[/green] {len(cov_idx.all_tests)} tests, "
        f"{len(cov_idx.line_to_tests)} measured files"
    )


@app.command()
def run(
    repo: Path = typer.Option(Path("."), "--repo", help="Path to target Git repository"),
    base: str = typer.Option("HEAD~1", "--base", help="Base commit/branch"),
    head: str = typer.Option("HEAD", "--head", help="Head commit/branch"),
    working_tree: bool = typer.Option(
        False,
        "--working-tree",
        help="Run pipeline against live uncommitted working-tree edits (+ untracked .py files)",
    ),
    staged: bool = typer.Option(
        False,
        "--staged",
        help="Run pipeline against staged index (`git diff --cached`)",
    ),
    fast: bool = typer.Option(
        False,
        "--fast",
        help="Skip full-suite cold fallback when coverage cache is missing",
    ),
    apply: bool = typer.Option(
        False,
        "--apply",
        help="Write accepted & anti-flaky-verified tests directly into repository test files",
    ),
    budget_usd: float = typer.Option(0.50, "--budget-usd", help="Max LLM spend in USD"),
    export_patch: Path | None = typer.Option(
        None, "--export-patch", help="Output path for git .patch file"
    ),
    report_out: Path | None = typer.Option(
        None, "--report-out", help="Output path for Markdown report"
    ),
    no_ai: bool = typer.Option(False, "--no-ai", help="Run RTS + mutation gate without LLM calls"),
    skip_unsafe_local: bool = typer.Option(
        True,
        "--skip-unsafe-local/--no-skip-unsafe-local",
        help="Skip mutating functions with high-risk destructive calls (`rmtree`/`os.system`/SQL)",
    ),
    target_python: str = typer.Option("", "--target-python", help="Target repo Python executable"),
    json_out: Path | None = typer.Option(None, "--json-out", help="Optional GateVerdict JSON path"),
) -> None:
    """Execute CI / PR quality gate pipeline (compatible with reusable GitHub Actions workflow)."""
    from rich.console import Console
    from rich.panel import Panel

    from diffguard.config import DiffGuardConfig
    from diffguard.models.pipeline import GateStatus, RunConfig
    from diffguard.pipeline.orchestrator import PipelineOrchestrator

    console = Console()
    cfg = DiffGuardConfig()
    cfg_updates: dict[str, object] = {"skip_unsafe_local": skip_unsafe_local}
    if target_python.strip():
        cfg_updates["target_python"] = target_python.strip()
    cfg = cfg.model_copy(update=cfg_updates)
    eff_base = "HEAD" if ((working_tree or staged) and base == "HEAD~1") else base
    run_cfg = RunConfig(
        repo_path=repo.resolve(),
        base_ref=eff_base,
        head_ref=head,
        working_tree=working_tree,
        staged=staged,
        fast_static_only=fast,
        apply_changes=apply,
        budget_usd=budget_usd,
        no_ai=no_ai,
        export_patch_path=export_patch,
        report_out_path=report_out,
    )
    verdict = asyncio.run(PipelineOrchestrator(config=cfg).run(run_cfg))

    if json_out is not None:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(json.dumps(verdict.model_dump(mode="json"), indent=2), encoding="utf-8")

    color = {
        GateStatus.PASS: "green",
        GateStatus.WARN: "yellow",
        GateStatus.FAIL: "red",
    }[verdict.status]
    mut_str = _fmt_pct(
        verdict.mutation_summary.mutation_score if verdict.mutation_summary is not None else None
    )
    applied_note = (
        f"\nApplied In-Place: {', '.join(verdict.applied_test_files)}"
        if verdict.applied_test_files
        else ""
    )
    console.print(
        Panel.fit(
            f"[bold {color}]Gate Status: {verdict.status.value}[/bold {color}]\n"
            f"Run ID: {verdict.run_id}\n"
            f"RTS Selected: {len(verdict.impact.selected_tests)}"
            f"/{verdict.impact.total_tests_in_repo} "
            f"(Reduction {verdict.impact.reduction_ratio:.1%})\n"
            f"Incremental Line Cov: {_fmt_pct(verdict.incremental_line_coverage)} | "
            f"Branch Cov: {_fmt_pct(verdict.incremental_branch_coverage)}\n"
            f"Mutation Score: {mut_str} | Flaky Rejected: {verdict.flaky_rejected_count}\n"
            f"LLM Cost: ${verdict.total_cost_usd:.4f} ({verdict.total_tokens} tokens)"
            f"{applied_note}",
            title="DiffGuard Result",
            border_style=color,
        )
    )

    if verdict.status == GateStatus.FAIL:
        raise typer.Exit(code=1)


@app.command()
def mcp(
    repo: Path = typer.Option(Path("."), "--repo", help="Default Git repo path for MCP tools"),
    src_dir: str = typer.Option("", "--src-dir", help="Optional default source directory"),
    target_python: str = typer.Option("", "--target-python", help="Optional target Python path"),
) -> None:
    """Start DiffGuard MCP Server over stdio for Claude Code, Cursor, and Antigravity."""
    from diffguard.config import DiffGuardConfig
    from diffguard.mcp.server import run_mcp_stdio_server

    cfg = DiffGuardConfig()
    updates: dict[str, object] = {}
    if src_dir.strip():
        updates["src_dir"] = src_dir.strip()
    if target_python.strip():
        updates["target_python"] = target_python.strip()
    if updates:
        cfg = cfg.model_copy(update=updates)
    run_mcp_stdio_server(repo_path=repo.resolve(), config=cfg)


if __name__ == "__main__":
    app()
