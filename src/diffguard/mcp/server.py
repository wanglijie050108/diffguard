"""Async lazy-loaded MCP server built on the official `mcp` Python SDK.

CRITICAL: Do NOT import `mcp` or `starlette` at module top level so CLI cold start stays fast.
The SDK is imported exclusively inside `build_official_mcp_server()` and `run_mcp_stdio_server()`.
"""

import ast
import asyncio
import json
import logging
import sys
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from typing import Any

import diffguard
from diffguard import get_diffguard_version
from diffguard.config import DiffGuardConfig
from diffguard.diff_engine.context import DiffContext
from diffguard.diff_engine.deleted_logic import detect_deleted_logic_alerts
from diffguard.impact.call_graph import CallGraphEngine
from diffguard.impact.coverage_map import CoverageMapIndex
from diffguard.impact.index_store import IndexStore
from diffguard.impact.selector import ImpactSelector
from diffguard.models.diff import ChangeType
from diffguard.models.pipeline import RunConfig
from diffguard.mutation.generator import MutantGenerator, select_stratified_mutants
from diffguard.pipeline.gate import NO_APPLICABLE_MUTANTS_HINT
from diffguard.pipeline.orchestrator import PipelineOrchestrator
from diffguard.utils import (
    clean_coverage_context_test_id,
    detect_repo_src_dir,
    normalize_repo_path,
    resolve_target_test_path,
)

ProgressCallback = Callable[[int, int, str], Awaitable[None]]


def _get_package_path() -> str:
    return str(Path(diffguard.__file__).resolve()) if diffguard.__file__ else ""


def _tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "diffguard_mutation_hints",
            "description": (
                "Fast (<150ms, no pytest execution) static tree-sitter inspection of git changes. "
                "Returns changed symbols, optional suggested existing test file paths (advisory "
                "only, not a hard constraint), and Diff-level AST boundary mutation points with "
                "actionable `kill_hint` assertions."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo_path": {
                        "type": "string",
                        "description": "Path to target Git repository (defaults to server repo).",
                    },
                    "base_ref": {
                        "type": "string",
                        "default": "HEAD",
                        "description": "Base git ref to diff against (e.g. 'HEAD' or 'main').",
                    },
                    "head_ref": {
                        "type": "string",
                        "default": "HEAD",
                        "description": "Head git ref when working_tree and staged are false.",
                    },
                    "working_tree": {
                        "type": "boolean",
                        "default": True,
                        "description": "Inspect live uncommitted working tree + untracked files.",
                    },
                    "staged": {
                        "type": "boolean",
                        "default": False,
                        "description": "Inspect staged index (`git diff --cached`).",
                    },
                    "max_mutants": {
                        "type": "integer",
                        "default": 25,
                        "description": "Max stratified mutation hints to return (0 = all).",
                    },
                    "target_test_files": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Optional existing test file paths to prioritize when extracting "
                            "concise test_exemplars skeletons."
                        ),
                    },
                    "include_exemplars": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Opt-in to extract <=1,200-char test_exemplars skeletons in hints "
                            "(default false to minimize prompt tokens and avoid pre-diff "
                            "assertion anchoring)."
                        ),
                    },
                },
            },
        },
        {
            "name": "diffguard_select_tests",
            "description": (
                "Run Hybrid Dynamic + Static Regression Test Selection (RTS) on git changes "
                "using content-addressed coverage + SQLite call-graph reverse BFS."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo_path": {"type": "string"},
                    "base_ref": {"type": "string", "default": "HEAD"},
                    "head_ref": {"type": "string", "default": "HEAD"},
                    "working_tree": {"type": "boolean", "default": True},
                    "staged": {"type": "boolean", "default": False},
                    "static_only": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Skip full-suite fallback when coverage cache is missing "
                            "(returns recall_confidence='LOW_STATIC_ONLY')."
                        ),
                    },
                    "fast": {
                        "type": "boolean",
                        "default": False,
                        "description": "Deprecated alias for `static_only`.",
                    },
                },
            },
        },
        {
            "name": "diffguard_check_diff",
            "description": (
                "Deterministic zero-LLM verification gate for local Coding Agents: runs impacted "
                "pytest subset, computes incremental line/branch coverage, and executes stratified "
                "Diff-level AST mutation testing with `audit-ro` isolation and progress events."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo_path": {"type": "string"},
                    "base_ref": {"type": "string", "default": "HEAD"},
                    "head_ref": {"type": "string", "default": "HEAD"},
                    "working_tree": {"type": "boolean", "default": True},
                    "staged": {"type": "boolean", "default": False},
                    "static_only": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Skip full-suite fallback when coverage cache is missing "
                            "(returns verdict PARTIAL and recall_confidence='LOW_STATIC_ONLY')."
                        ),
                    },
                    "fast": {
                        "type": "boolean",
                        "default": False,
                        "description": "Deprecated alias for `static_only`.",
                    },
                    "max_mutants": {
                        "type": "integer",
                        "default": 12,
                        "description": "Max stratified mutants to evaluate (0 = unlimited).",
                    },
                    "time_budget_sec": {
                        "type": "number",
                        "default": 20,
                        "description": "Wall-clock budget in seconds before graceful truncation.",
                    },
                    "skip_unsafe_local": {
                        "type": "boolean",
                        "default": True,
                        "description": (
                            "Skip mutating functions containing high-risk destructive calls "
                            "in local sandbox mode."
                        ),
                    },
                    "allow_full_fallback": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Allow full-repo pytest --cov fallback when coverage cache is missing "
                            "(default false uses on-demand local coverage)."
                        ),
                    },
                    "mutation_workers": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 4,
                        "description": "Controlled parallel workers for mutant execution (1-4).",
                    },
                },
            },
        },
        {
            "name": "diffguard_index_repo",
            "description": (
                "Build or refresh `.diffguard/index.db` (SQLite call graph) and per-test "
                "dynamic coverage map via `pytest --cov-context=test`."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo_path": {"type": "string"},
                    "src_dir": {"type": "string", "default": "src"},
                    "test_cmd": {"type": "string", "default": "pytest"},
                },
            },
        },
    ]


def _extract_parametrize_names(decorators: list[ast.expr]) -> set[str]:
    names: set[str] = set()
    for dec in decorators:
        if not isinstance(dec, ast.Call):
            continue
        func_name = ""
        if isinstance(dec.func, ast.Attribute):
            func_name = dec.func.attr
        elif isinstance(dec.func, ast.Name):
            func_name = dec.func.id
        if func_name != "parametrize" or not dec.args:
            continue
        arg0 = dec.args[0]
        if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
            for part in arg0.value.split(","):
                clean = part.strip()
                if clean:
                    names.add(clean)
        elif isinstance(arg0, (ast.List, ast.Tuple)):
            for elt in arg0.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    names.add(elt.value.strip())
    return names


def _find_test_node_meta(
    tree: ast.Module,
    class_name: str | None,
    func_name: str,
) -> dict[str, Any] | None:
    nodes: list[ast.stmt] = tree.body
    if class_name is not None:
        target_cls: ast.ClassDef | None = None
        for stmt in tree.body:
            if isinstance(stmt, ast.ClassDef) and stmt.name == class_name:
                target_cls = stmt
                break
        if target_cls is None:
            return None
        nodes = target_cls.body

    for stmt in nodes:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name == func_name:
            param_names = _extract_parametrize_names(stmt.decorator_list)
            raw_args = [
                a.arg
                for a in (*stmt.args.posonlyargs, *stmt.args.args, *stmt.args.kwonlyargs)
                if a.arg not in ("self", "cls")
            ]
            fixtures = [a for a in raw_args if a not in param_names]
            return {
                "start_line": int(stmt.lineno),
                "end_line": int(stmt.end_lineno or stmt.lineno),
                "fixtures": fixtures,
                "is_async": isinstance(stmt, ast.AsyncFunctionDef),
            }
    return None


TEST_EXEMPLARS_NOTE = (
    "Fixture and API usage reference only; existing assertions may reflect pre-diff "
    "behavior—always assert the NEW diff behavior."
)
_EXEMPLAR_FIXTURE_HINTS = frozenset(
    {"runner", "monkeypatch", "tmp_path", "capsys", "capfd", "mocker", "cli"}
)


def _fold_long_parametrize_in_code(
    lines: list[str],
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    func_start_line: int,
    max_items: int = 6,
    keep_items: int = 2,
) -> str:
    """Fold `@pytest.mark.parametrize` literal sequences with >= `max_items` elements."""
    end_line = func_node.end_lineno or func_node.lineno
    raw_lines = lines[func_start_line - 1 : end_line]
    # Replace spans from bottom to top using byte/line offsets in func slice.
    replacements: list[tuple[int, int, int, int, str]] = []
    for dec in func_node.decorator_list:
        if not isinstance(dec, ast.Call):
            continue
        fname = ""
        if isinstance(dec.func, ast.Attribute):
            fname = dec.func.attr
        elif isinstance(dec.func, ast.Name):
            fname = dec.func.id
        if fname != "parametrize":
            continue
        argvals: ast.expr | None = None
        if len(dec.args) >= 2:
            argvals = dec.args[1]
        else:
            for kw in dec.keywords:
                if kw.arg == "argvalues":
                    argvals = kw.value
                    break
        if not isinstance(argvals, (ast.List, ast.Tuple)):
            continue
        if len(argvals.elts) < max_items or argvals.end_lineno is None:
            continue
        if argvals.end_col_offset is None:
            continue
        open_ch, close_ch = ("[", "]") if isinstance(argvals, ast.List) else ("(", ")")
        kept = ", ".join(ast.unparse(e) for e in argvals.elts[:keep_items])
        folded = f"{open_ch}{kept},  # ... truncated ({len(argvals.elts)} total)\n{close_ch}"
        replacements.append(
            (
                argvals.lineno - func_start_line,
                argvals.col_offset,
                argvals.end_lineno - func_start_line,
                argvals.end_col_offset,
                folded,
            )
        )
    if not replacements:
        return "\n".join(raw_lines)

    # Convert to flat text with newline offsets for safe span replacement.
    text = "\n".join(raw_lines)
    line_offsets = [0]
    for ln in raw_lines:
        line_offsets.append(line_offsets[-1] + len(ln) + 1)

    spans: list[tuple[int, int, str]] = []
    for s_ln, s_col, e_ln, e_col, rep in replacements:
        if 0 <= s_ln < len(raw_lines) and 0 <= e_ln < len(raw_lines):
            start_idx = line_offsets[s_ln] + s_col
            end_idx = line_offsets[e_ln] + e_col
            spans.append((start_idx, end_idx, rep))
    for start_idx, end_idx, rep in sorted(spans, key=lambda x: x[0], reverse=True):
        text = text[:start_idx] + rep + text[end_idx:]
    return text


def _truncate_at_line_boundary(code: str, max_chars: int) -> str:
    if len(code) <= max_chars:
        return code
    suffix = "\n    # ... (truncated)"
    budget = max(0, max_chars - len(suffix))
    kept_lines: list[str] = []
    used = 0
    for line in code.splitlines():
        extra = len(line) + (1 if kept_lines else 0)
        if used + extra > budget:
            break
        kept_lines.append(line)
        used += extra
    if not kept_lines:
        return code[:budget] + suffix if max_chars > len(suffix) else code[:max_chars]
    return "\n".join(kept_lines) + suffix


def _discover_static_test_files(
    repo_path: Path,
    source_file_paths: Iterable[str],
    changed_symbols: Iterable[str],
    *,
    max_scan_files: int = 80,
    max_results: int = 3,
) -> list[str]:
    """Generically discover relevant existing test files by module stem & symbol frequency."""
    resolved = repo_path.resolve()
    root_dir = resolved / "tests"
    if not root_dir.is_dir():
        root_dir = resolved / "test"
    if not root_dir.is_dir():
        return []

    skip_parts = {".git", ".venv", ".diffguard", "__pycache__"}
    test_files: list[tuple[str, Path]] = []
    for path in root_dir.rglob("test_*.py"):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(resolved).parts
        if any(part in skip_parts for part in rel_parts):
            continue
        test_files.append((normalize_repo_path("/".join(rel_parts)), path))
    test_files.sort(key=lambda item: item[0])

    source_stems: set[str] = set()
    for fp in source_file_paths:
        stem = Path(fp).stem
        for cand in (stem, stem.lstrip("_")):
            if len(cand) >= 3 and cand != "__init__":
                source_stems.add(cand)
    symbol_leaves = sorted(
        {
            leaf
            for raw in changed_symbols
            for leaf in (raw.split(".")[-1].strip(),)
            if len(leaf) >= 3 and leaf != "__init__"
        }
    )
    if not source_stems and not symbol_leaves:
        return []

    scored: list[tuple[int, str]] = []
    for rel_path, abs_path in test_files[:max_scan_files]:
        fname_stem = abs_path.stem
        score = 5 if any(st in fname_stem for st in source_stems) else 0
        try:
            text = abs_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for sym in symbol_leaves:
            cnt = text.count(sym)
            if cnt > 0:
                score += 4 + min(3, cnt)
        for st in source_stems:
            if st in text:
                score += 2
        if score > 0:
            scored.append((score, rel_path))

    scored.sort(key=lambda item: (-item[0], item[1]))
    return [rel_path for _, rel_path in scored[:max_results]]


def _rank_exemplar_candidate_files(
    repo_path: Path,
    selected_tests: Iterable[str],
    index_covering_files: Iterable[str],
    recommended_files: Iterable[str],
    *,
    explicit_target_test_files: Iterable[str] = (),
) -> list[str]:
    resolved = repo_path.resolve()
    sel_counts: Counter[str] = Counter()
    for tid in selected_tests:
        tf = normalize_repo_path(tid.split("::", 1)[0])
        if tf and (resolved / tf).is_file():
            sel_counts[tf] += 1
    ordered: list[str] = [
        tf for tf, _ in sorted(sel_counts.items(), key=lambda item: (-item[1], item[0]))
    ]
    seen = set(ordered)
    for pool in (index_covering_files, explicit_target_test_files, recommended_files):
        for raw in pool:
            tf = normalize_repo_path(raw)
            if tf and tf not in seen and (resolved / tf).is_file():
                seen.add(tf)
                ordered.append(tf)
    return ordered


def build_code_test_exemplars(
    repo_path: Path,
    candidate_test_files: Iterable[str],
    changed_symbols: Iterable[str],
    *,
    max_exemplars: int = 2,
    max_total_chars: int = 1200,
) -> list[dict[str, Any]]:
    """Extract 1–2 concise AST test skeletons (with parametrize folding) within <=1,200 chars."""
    resolved = repo_path.resolve()
    sym_leaves = sorted({s.split(".")[-1] for s in changed_symbols if s and s.strip()})
    candidates: list[dict[str, Any]] = []

    for rel_file in list(candidate_test_files)[:5]:
        norm_file = normalize_repo_path(rel_file)
        abs_file = resolved / norm_file
        if not abs_file.is_file():
            continue
        try:
            source = abs_file.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source, filename=norm_file)
        except (OSError, SyntaxError):
            continue
        lines = source.splitlines()

        test_nodes: list[tuple[str | None, ast.FunctionDef | ast.AsyncFunctionDef]] = []
        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name.startswith(
                "test_"
            ):
                test_nodes.append((None, stmt))
            elif isinstance(stmt, ast.ClassDef):
                for sub in stmt.body:
                    if isinstance(
                        sub, (ast.FunctionDef, ast.AsyncFunctionDef)
                    ) and sub.name.startswith("test_"):
                        test_nodes.append((stmt.name, sub))

        for cls_name, fn in test_nodes:
            start = min(d.lineno for d in fn.decorator_list) if fn.decorator_list else fn.lineno
            end = fn.end_lineno or fn.lineno
            raw_code = "\n".join(lines[start - 1 : end])
            folded_code = _fold_long_parametrize_in_code(lines, fn, start)
            param_names = _extract_parametrize_names(fn.decorator_list)
            raw_args = [
                a.arg
                for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)
                if a.arg not in ("self", "cls")
            ]
            fixtures = [a for a in raw_args if a not in param_names]

            score = 0
            for sym in sym_leaves:
                if sym in raw_code or sym in fn.name:
                    score += 6
                    break
            if any(fx in _EXEMPLAR_FIXTURE_HINTS for fx in fixtures):
                score += 2
            if "CliRunner" in raw_code or "runner.invoke" in raw_code:
                score += 2
            n_lines = end - start + 1
            if 3 <= n_lines <= 35:
                score += 1
            elif n_lines > 60:
                score -= 1

            nid = f"{norm_file}::{cls_name}::{fn.name}" if cls_name else f"{norm_file}::{fn.name}"
            candidates.append(
                {
                    "test_node_id": nid,
                    "file_path": norm_file,
                    "start_line": start,
                    "end_line": end,
                    "fixtures": fixtures,
                    "score": score,
                    "n_lines": n_lines,
                    "code": folded_code,
                }
            )
        if candidates:
            # Prefer exemplars from the highest-priority matched file that contains tests.
            break

    if not candidates:
        return []
    candidates.sort(key=lambda c: (-c["score"], c["n_lines"], c["start_line"]))

    selected: list[dict[str, Any]] = []
    remaining = max(0, max_total_chars)
    for cand in candidates[:max_exemplars]:
        if remaining <= 0:
            break
        code = cand["code"]
        if len(code) <= remaining:
            final_code = code
        elif not selected:
            final_code = _truncate_at_line_boundary(code, remaining)
        else:
            # Preserve complete-function boundary when a second exemplar doesn't fit.
            break
        selected.append(
            {
                "test_node_id": cand["test_node_id"],
                "file_path": cand["file_path"],
                "start_line": cand["start_line"],
                "end_line": cand["end_line"],
                "fixtures": cand["fixtures"],
                "code": final_code,
            }
        )
        remaining -= len(final_code)
    return selected


def extract_test_exemplars(
    repo_path: Path,
    raw_test_ids: Iterable[str],
    max_exemplars: int = 5,
) -> list[dict[str, Any]]:
    """Return normalized test exemplars (stripping `|run`/`|setup`/`|teardown` suffixes)."""
    resolved = repo_path.resolve()
    ast_cache: dict[str, ast.Module | None] = {}
    seen_ids: set[str] = set()
    exemplars: list[dict[str, Any]] = []

    for raw_id in raw_test_ids:
        if len(exemplars) >= max_exemplars:
            break
        cleaned = clean_coverage_context_test_id(raw_id)
        if cleaned is None:
            raw_strip = str(raw_id).strip()
            if "::" in raw_strip:
                cleaned = raw_strip
            else:
                continue
        if cleaned in seen_ids:
            continue
        seen_ids.add(cleaned)

        parts = cleaned.split("::")
        rel_file = normalize_repo_path(parts[0])
        qual_parts = [p.split("[", 1)[0] for p in parts[1:] if p]
        if not qual_parts:
            continue
        class_name = qual_parts[-2] if len(qual_parts) >= 2 else None
        func_name = qual_parts[-1]

        if rel_file not in ast_cache:
            abs_file = resolved / rel_file
            if abs_file.is_file():
                try:
                    ast_cache[rel_file] = ast.parse(
                        abs_file.read_text(encoding="utf-8", errors="replace"),
                        filename=rel_file,
                    )
                except (OSError, SyntaxError):
                    ast_cache[rel_file] = None
            else:
                ast_cache[rel_file] = None

        tree = ast_cache[rel_file]
        meta = _find_test_node_meta(tree, class_name, func_name) if tree is not None else None
        exemplars.append(
            {
                "test_node_id": cleaned,
                "file_path": rel_file,
                "start_line": meta["start_line"] if meta else None,
                "end_line": meta["end_line"] if meta else None,
                "fixtures": meta["fixtures"] if meta else [],
                "is_async": meta["is_async"] if meta else False,
            }
        )
    return exemplars


class DiffGuardMCPServer:
    """Async deterministic DiffGuard tool dispatcher shared by CLI & official MCP Server."""

    def __init__(
        self,
        default_repo_path: Path | None = None,
        config: DiffGuardConfig | None = None,
        *,
        warm_pool: Any | None = None,
    ) -> None:
        self.default_repo_path = (default_repo_path or Path.cwd()).resolve()
        self.config = config or DiffGuardConfig()
        self._warm_pool = warm_pool
        self._owns_warm_pool = warm_pool is not None

    def _get_warm_pool(self) -> Any:
        if self._warm_pool is None:
            from diffguard.sandbox.warm_worker import get_shared_warm_pool

            self._warm_pool = get_shared_warm_pool()
            self._owns_warm_pool = False
        return self._warm_pool

    def warm_up(self, repo_path: Path | None = None) -> None:
        """Asynchronously pre-warm one blank disposable pytest worker."""
        from diffguard.utils import resolve_target_python

        target_repo = (repo_path or self.default_repo_path).resolve()
        target_py = resolve_target_python(target_repo, configured_python=self.config.target_python)
        self._get_warm_pool().prewarm(target_py)

    def close(self) -> None:
        """Terminate any idle pre-warmed worker owned by this dispatcher."""
        if self._warm_pool is not None and self._owns_warm_pool:
            self._warm_pool.close()

    def __enter__(self) -> "DiffGuardMCPServer":
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()

    def _resolve_repo(self, args: dict[str, Any]) -> Path:
        raw = str(args.get("repo_path") or "").strip()
        return Path(raw).resolve() if raw else self.default_repo_path

    def _build_diff_context(self, args: dict[str, Any]) -> DiffContext:
        repo = self._resolve_repo(args)
        working_tree = bool(args.get("working_tree", True))
        staged = bool(args.get("staged", False))
        base_ref = str(args.get("base_ref") or ("HEAD" if (working_tree or staged) else "HEAD~1"))
        head_ref = str(args.get("head_ref") or "HEAD")
        return DiffContext.build(
            repo,
            base_ref=base_ref,
            head_ref=head_ref,
            working_tree=working_tree,
            staged=staged,
            configured_src_dir=self.config.src_dir,
            critical_file_globs=self.config.critical_file_globs,
        )

    async def call_tool_async(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        progress_callback: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        args = arguments or {}
        if name == "diffguard_mutation_hints":
            return await asyncio.to_thread(self._tool_mutation_hints, args)
        if name == "diffguard_select_tests":
            return await asyncio.to_thread(self._tool_select_tests, args)
        if name == "diffguard_check_diff":
            return await self._tool_check_diff_async(args, progress_callback=progress_callback)
        if name == "diffguard_index_repo":
            return await asyncio.to_thread(self._tool_index_repo, args)
        raise ValueError(f"Unknown MCP tool: {name}")

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Synchronous convenience wrapper for non-async tests/callers."""
        return asyncio.run(self.call_tool_async(name, arguments))

    def _tool_mutation_hints(self, args: dict[str, Any]) -> dict[str, Any]:
        ctx = self._build_diff_context(args)
        repo = ctx.repo_path
        self.warm_up(repo)
        max_mutants = int(args.get("max_mutants", 25))
        source_diffs = [
            fd
            for fd in ctx.file_diffs
            if not fd.is_test_file and fd.change_type != ChangeType.DELETED
        ]

        gen = MutantGenerator(include_v15=self.config.mutation_include_v15)
        all_mutants, skipped_eq = gen.generate_for_diffs(repo, ctx.file_diffs)
        sampled = select_stratified_mutants(all_mutants, max_mutants)

        target_test_files = {
            fd.file_path: resolve_target_test_path(repo, fd.file_path, ctx.src_dir)
            for fd in source_diffs
            if fd.file_path.endswith(".py")
        }

        has_py_source = any(fd.file_path.endswith(".py") for fd in source_diffs)
        if all_mutants:
            mutation_status = "HAS_MUTANTS"
            semantic_blind_spot_hint: str | None = None
        elif has_py_source:
            mutation_status = "NO_APPLICABLE_MUTANTS"
            semantic_blind_spot_hint = NO_APPLICABLE_MUTANTS_HINT
        else:
            mutation_status = "NO_SOURCE_DIFF"
            semantic_blind_spot_hint = None

        deleted_logic_alerts = detect_deleted_logic_alerts(repo, ctx)

        include_exemplars = bool(args.get("include_exemplars", False))
        raw_targets = args.get("target_test_files")
        explicit_targets: list[str] = (
            [str(t).strip() for t in raw_targets if isinstance(t, str) and str(t).strip()]
            if isinstance(raw_targets, (list, tuple))
            else []
        )
        changed_syms = [sym.symbol_name for fd in source_diffs for sym in fd.changed_symbols]
        has_pending_changes = bool(
            all_mutants
            or deleted_logic_alerts
            or any(fd.added_lines or fd.deleted_lines for fd in source_diffs)
        )
        test_exemplars: list[dict[str, Any]] = []
        if include_exemplars and has_pending_changes:
            index_covering_files: list[str] = []
            if (repo / ".diffguard" / "index.db").is_file():
                base_lookup_ref = (
                    "HEAD"
                    if (ctx.working_tree or ctx.staged) and ctx.base_ref in ("", "HEAD~1")
                    else (ctx.base_ref or "HEAD")
                )
                index_covering_files = IndexStore(repo).list_covering_test_files(
                    ctx.file_diffs,
                    base_lookup_ref,
                )
            candidate_files = _rank_exemplar_candidate_files(
                repo,
                (),
                index_covering_files,
                target_test_files.values(),
                explicit_target_test_files=explicit_targets,
            )
            if not candidate_files:
                candidate_files = _discover_static_test_files(
                    repo,
                    [fd.file_path for fd in source_diffs],
                    changed_syms,
                )
            test_exemplars = build_code_test_exemplars(
                repo,
                candidate_files,
                changed_syms,
                max_exemplars=2,
                max_total_chars=1200,
            )

        payload: dict[str, Any] = {
            "diffguard_version": get_diffguard_version(),
            "package_path": _get_package_path(),
            "repo_path": str(repo),
            "target_test_files_note": (
                "Optional suggested paths based on naming/history; follow the caller's or "
                "repository's chosen test file if already specified."
            ),
            "changed_source_files": [
                {
                    "file_path": fd.file_path,
                    "change_type": fd.change_type.value,
                    "added_lines": fd.added_lines,
                    "deleted_lines": fd.deleted_lines,
                    "changed_symbols": [s.symbol_name for s in fd.changed_symbols],
                    "recommended_test_file": target_test_files.get(fd.file_path),
                    "test_file_exists": (
                        (repo / target_test_files[fd.file_path]).is_file()
                        if fd.file_path in target_test_files
                        else False
                    ),
                }
                for fd in source_diffs
            ],
            "total_candidate_mutants": len(all_mutants),
            "skipped_equivalent_nodes": skipped_eq,
            "mutation_status": mutation_status,
            "semantic_blind_spot_hint": semantic_blind_spot_hint,
            "deleted_logic_alerts": deleted_logic_alerts,
            "mutation_checkpoints": [
                {
                    "mutant_id": gm.mutant.mutant_id,
                    "file_path": gm.mutant.file_path,
                    "line_no": gm.mutant.line_no,
                    "end_line": gm.mutant.end_line,
                    "operator": gm.mutant.operator_name,
                    "original_code": gm.mutant.original_code,
                    "mutated_code": gm.mutant.mutated_code,
                    "kill_hint": gm.mutant.kill_hint,
                }
                for gm in sampled
            ],
        }
        if include_exemplars:
            payload["test_exemplars"] = test_exemplars
            if test_exemplars:
                payload["test_exemplars_note"] = TEST_EXEMPLARS_NOTE
        return payload

    def _tool_select_tests(self, args: dict[str, Any]) -> dict[str, Any]:
        ctx = self._build_diff_context(args)
        repo = ctx.repo_path
        static_only = bool(args.get("static_only", False) or args.get("fast", False))

        cg = CallGraphEngine()
        cg.build(repo)
        cov_cache = CoverageMapIndex.default_cache_path(repo)
        cov_idx = CoverageMapIndex.load(cov_cache) if cov_cache.is_file() else None

        selector = ImpactSelector(
            call_graph=cg,
            coverage_index=cov_idx,
            max_bfs_depth=self.config.max_bfs_depth,
            max_index_commit_lag=self.config.max_index_commit_lag,
        )
        impact = selector.select(
            repo,
            ctx.file_diffs,
            head_ref=ctx.head_ref,
            working_tree=ctx.working_tree,
            staged=ctx.staged,
            allow_static_cold_start=static_only,
        )
        recommended_files = {
            fd.file_path: resolve_target_test_path(
                repo,
                fd.file_path,
                ctx.src_dir,
                selected_tests=impact.selected_tests,
            )
            for fd in ctx.file_diffs
            if not fd.is_test_file
            and fd.change_type != ChangeType.DELETED
            and fd.file_path.endswith(".py")
        }
        return {
            "selected_tests": impact.selected_tests,
            "total_tests_in_repo": impact.total_tests_in_repo,
            "reduction_ratio": impact.reduction_ratio,
            "fallback_full_run": impact.fallback_full_run,
            "fallback_reason": impact.fallback_reason,
            "recall_confidence": impact.recall_confidence,
            "recommended_test_files": recommended_files,
            "exemplars": extract_test_exemplars(repo, impact.selected_tests),
            "selection_reasons": [r.model_dump() for r in impact.selection_reasons[:50]],
        }

    async def _tool_check_diff_async(
        self,
        args: dict[str, Any],
        *,
        progress_callback: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        entry_ts = time.monotonic()
        raw_budget = args.get("time_budget_sec", self.config.mcp_time_budget_sec)
        time_budget_sec = float(raw_budget) if raw_budget is not None else None
        entry_deadline = (entry_ts + time_budget_sec) if time_budget_sec is not None else None

        ctx = await asyncio.to_thread(self._build_diff_context, args)
        repo = ctx.repo_path
        static_only = bool(args.get("static_only", False) or args.get("fast", False))
        allow_full_fallback = bool(args.get("allow_full_fallback", False))
        on_demand_coverage = (not static_only) and (not allow_full_fallback)
        max_mutants = int(args.get("max_mutants", 12))

        updates: dict[str, Any] = {
            "src_dir": ctx.src_dir,
            "max_mutants_per_run": max(0, max_mutants),
            "skip_unsafe_local": bool(args.get("skip_unsafe_local", True)),
        }
        if "mutation_workers" in args and args["mutation_workers"] is not None:
            updates["mutation_workers"] = max(1, min(4, int(args["mutation_workers"])))

        eff_cfg = self.config.model_copy(update=updates)
        run_cfg = RunConfig(
            repo_path=repo,
            base_ref=ctx.base_ref,
            head_ref=ctx.head_ref,
            working_tree=ctx.working_tree,
            staged=ctx.staged,
            static_only=static_only,
            on_demand_coverage=on_demand_coverage,
            time_budget_sec=time_budget_sec,
        )
        verdict = await PipelineOrchestrator(config=eff_cfg).run(
            run_cfg,
            diff_context=ctx,
            progress_callback=progress_callback,
            deadline=entry_deadline,
            warm_pool=self._get_warm_pool() if on_demand_coverage else None,
        )

        recommended_files = {
            fd.file_path: resolve_target_test_path(
                repo,
                fd.file_path,
                ctx.src_dir,
                selected_tests=verdict.impact.selected_tests,
            )
            for fd in ctx.file_diffs
            if not fd.is_test_file
            and fd.change_type != ChangeType.DELETED
            and fd.file_path.endswith(".py")
        }

        ms = verdict.mutation_summary
        has_py_source = any(
            not fd.is_test_file
            and fd.change_type != ChangeType.DELETED
            and fd.file_path.endswith(".py")
            for fd in ctx.file_diffs
        )
        if ms is not None:
            mutation_status = "EVALUATED"
            semantic_blind_spot_hint: str | None = None
        elif not verdict.baseline_passed:
            mutation_status = "SKIPPED_BASELINE_FAILED"
            semantic_blind_spot_hint = None
        elif verdict.truncated:
            mutation_status = "TRUNCATED"
            semantic_blind_spot_hint = None
        elif has_py_source:
            mutation_status = "NO_APPLICABLE_MUTANTS"
            semantic_blind_spot_hint = NO_APPLICABLE_MUTANTS_HINT
        else:
            mutation_status = "NO_SOURCE_DIFF"
            semantic_blind_spot_hint = None
        has_actionable_gaps = bool(
            (ms is not None and ms.survived_mutants)
            or verdict.uncovered_lines_by_file
            or verdict.deleted_logic_alerts
        )
        test_exemplars: list[dict[str, Any]] = []
        if has_actionable_gaps:
            base_lookup_ref = (
                "HEAD"
                if (ctx.working_tree or ctx.staged) and ctx.base_ref in ("", "HEAD~1")
                else (ctx.base_ref or "HEAD")
            )
            index_covering_files = await asyncio.to_thread(
                IndexStore(repo).list_covering_test_files,
                ctx.file_diffs,
                base_lookup_ref,
            )
            candidate_files = _rank_exemplar_candidate_files(
                repo,
                verdict.impact.selected_tests,
                index_covering_files,
                recommended_files.values(),
            )
            changed_syms = [
                sym.symbol_name
                for fd in ctx.file_diffs
                if not fd.is_test_file
                for sym in fd.changed_symbols
            ]
            if not candidate_files:
                candidate_files = await asyncio.to_thread(
                    _discover_static_test_files,
                    repo,
                    [fd.file_path for fd in ctx.file_diffs if not fd.is_test_file],
                    changed_syms,
                )
            test_exemplars = await asyncio.to_thread(
                build_code_test_exemplars,
                repo,
                candidate_files,
                changed_syms,
                max_exemplars=2,
                max_total_chars=1200,
            )

        payload: dict[str, Any] = {
            "diffguard_version": get_diffguard_version(),
            "package_path": _get_package_path(),
            "gate_status": verdict.status.value,
            "verdict": verdict.status.value,
            "baseline_passed": verdict.baseline_passed,
            "recall_confidence": verdict.recall_confidence,
            "execution_scope": verdict.execution_scope,
            "unrun_scope_note": verdict.unrun_scope_note,
            "truncated": verdict.truncated,
            "cov_context_used": verdict.cov_context_used,
            "cached_killed_total": verdict.cached_killed_total,
            "mutation_status": mutation_status,
            "semantic_blind_spot_hint": semantic_blind_spot_hint,
            "summary_reasons": verdict.summary_reasons,
            "incremental_line_coverage": verdict.incremental_line_coverage,
            "incremental_branch_coverage": verdict.incremental_branch_coverage,
            "uncovered_lines_by_file": verdict.uncovered_lines_by_file,
            "untracked_non_py_files": verdict.untracked_non_py_files,
            "deletion_audit_warnings": verdict.deletion_audit_warnings,
            "deleted_logic_alerts": verdict.deleted_logic_alerts,
            "hook_fallback_count": verdict.hook_fallback_count,
            "recommended_test_files": recommended_files,
            "exemplars": await asyncio.to_thread(
                extract_test_exemplars, repo, verdict.impact.selected_tests
            ),
            "test_exemplars": test_exemplars,
            "rts": {
                "selected_count": len(verdict.impact.selected_tests),
                "total_tests_in_repo": verdict.impact.total_tests_in_repo,
                "reduction_ratio": verdict.impact.reduction_ratio,
                "fallback_full_run": verdict.impact.fallback_full_run,
                "recall_confidence": verdict.impact.recall_confidence,
            },
            "mutation": (
                {
                    "mutation_score": ms.mutation_score,
                    "covered_mutation_score": ms.covered_mutation_score,
                    "evaluated": ms.total_generated,
                    "total_candidates": ms.total_candidates,
                    "sampled": ms.sampled,
                    "truncated": ms.truncated,
                    "killed": ms.killed,
                    "cached_killed_total": ms.cached_killed_total,
                    "timeout_killed": ms.timeout_killed,
                    "timeout_count": ms.timeout_count,
                    "survived": ms.survived,
                    "no_coverage": ms.no_coverage,
                    "no_tests": ms.no_tests,
                    "invalid": ms.invalid,
                    "unsafe_local": ms.unsafe_local,
                    "hook_missed": ms.hook_missed,
                    "unsafe_skipped": ms.unsafe_skipped,
                    "hook_fallback_count": ms.hook_fallback_count,
                    "unsafe_warnings": ms.unsafe_warnings,
                    "no_coverage_mutants": [
                        {
                            "mutant_id": m.mutant_id,
                            "file_path": m.file_path,
                            "line_no": m.line_no,
                            "end_line": m.end_line,
                            "operator": m.operator_name,
                            "original_code": m.original_code,
                            "mutated_code": m.mutated_code,
                            "kill_hint": m.kill_hint,
                        }
                        for m in ms.no_coverage_mutants
                    ],
                    "survived_mutants": [
                        {
                            "mutant_id": m.mutant_id,
                            "file_path": m.file_path,
                            "line_no": m.line_no,
                            "end_line": m.end_line,
                            "operator": m.operator_name,
                            "original_code": m.original_code,
                            "mutated_code": m.mutated_code,
                            "kill_hint": m.kill_hint,
                        }
                        for m in ms.survived_mutants
                    ],
                }
                if ms is not None
                else None
            ),
            "baseline_failures": [
                {
                    "test_name": b.failed_test_name,
                    "category": b.category.value,
                    "error_summary": b.error_summary,
                    "traceback_tail": b.traceback_tail,
                }
                for b in verdict.suspected_bugs
            ],
            "repair_context": verdict.repair_context,
        }
        if test_exemplars:
            payload["test_exemplars_note"] = TEST_EXEMPLARS_NOTE
        return payload

    def _tool_index_repo(self, args: dict[str, Any]) -> dict[str, Any]:
        repo = self._resolve_repo(args)
        src_dir = str(args.get("src_dir") or detect_repo_src_dir(repo, self.config.src_dir))
        test_cmd = str(args.get("test_cmd") or "pytest")

        cg = CallGraphEngine()
        cg.build(repo)
        cov_idx = CoverageMapIndex.run_and_build(
            repo_root=repo,
            src_dir=src_dir,
            test_cmd=test_cmd,
            python_exe=self.config.target_python,
        )
        return {
            "repo_path": str(repo),
            "indexed_commit": cov_idx.indexed_commit,
            "call_graph_nodes": cg.graph.number_of_nodes(),
            "call_graph_edges": cg.graph.number_of_edges(),
            "indexed_tests": len(cov_idx.all_tests),
            "measured_files": len(cov_idx.line_to_tests),
        }


def build_official_mcp_server(
    repo_path: Path | None = None,
    config: DiffGuardConfig | None = None,
) -> Any:
    """Create the official `mcp.server.lowlevel.Server` (lazy-imports `mcp` SDK)."""
    import mcp.types as types
    from mcp.server.lowlevel import Server

    dispatcher = DiffGuardMCPServer(default_repo_path=repo_path, config=config)

    async def _on_list_tools(
        ctx: Any,
        params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        tools = [
            types.Tool(
                name=defn["name"],
                description=defn["description"],
                input_schema=defn["inputSchema"],
            )
            for defn in _tool_definitions()
        ]
        return types.ListToolsResult(tools=tools)

    async def _on_call_tool(
        ctx: Any,
        params: types.CallToolRequestParams,
    ) -> types.CallToolResult:
        async def _send_progress(done: int, total: int, message: str) -> None:
            await ctx.session.report_progress(
                progress=float(done),
                total=float(total),
                message=message,
            )

        try:
            payload = await dispatcher.call_tool_async(
                params.name,
                params.arguments or {},
                progress_callback=_send_progress,
            )
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text=json.dumps(payload, indent=2, ensure_ascii=False),
                    )
                ],
                structured_content=payload,
                is_error=False,
            )
        except Exception as exc:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"DiffGuard tool error: {exc}")],
                is_error=True,
            )

    return Server(
        name="diffguard",
        version=get_diffguard_version(),
        on_list_tools=_on_list_tools,
        on_call_tool=_on_call_tool,
    )


async def _serve_stdio_async(
    repo_path: Path | None = None,
    config: DiffGuardConfig | None = None,
) -> None:
    from mcp.server.stdio import stdio_server

    server = build_official_mcp_server(repo_path=repo_path, config=config)
    try:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(
                read_stream,
                write_stream,
                server.create_initialization_options(),
            )
    finally:
        from diffguard.sandbox.warm_worker import close_shared_warm_pool

        close_shared_warm_pool()


def run_mcp_stdio_server(
    repo_path: Path | None = None,
    config: DiffGuardConfig | None = None,
) -> None:
    """Run the official async MCP server over `stdin`/`stdout`."""
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, force=True)
    asyncio.run(_serve_stdio_async(repo_path=repo_path, config=config))
