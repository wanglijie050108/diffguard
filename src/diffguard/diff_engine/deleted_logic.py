"""Pure-static AST detector for deleted boolean clauses and removed guards in git diffs."""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path
from typing import Any

from unidiff import PatchSet

from diffguard.diff_engine.context import DiffContext
from diffguard.models.diff import ChangeType
from diffguard.utils import normalize_repo_path

_MAX_SNIPPET_CHARS = 120


def _truncate(text: str, limit: int = _MAX_SNIPPET_CHARS) -> str:
    clean = " ".join(text.strip().split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 3].rstrip() + "..."


def _git_show(repo_path: Path, ref: str, rel_path: str) -> str | None:
    if not (repo_path / ".git").exists():
        return None
    proc = subprocess.run(
        ["git", "show", f"{ref}:{rel_path}"],
        cwd=repo_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        return None
    return proc.stdout


def _flatten_boolop(node: ast.expr, op_type: type[ast.boolop]) -> list[str]:
    if isinstance(node, ast.BoolOp) and isinstance(node.op, op_type):
        parts: list[str] = []
        for val in node.values:
            parts.extend(_flatten_boolop(val, op_type))
        return parts
    return [ast.unparse(node)]


def _enclosing_func_map(tree: ast.Module) -> dict[ast.AST, str]:
    """Map AST nodes to their enclosing function/class qualified name."""
    mapping: dict[ast.AST, str] = {}

    def _walk(node: ast.AST, scope: str) -> None:
        mapping[node] = scope
        next_scope = scope
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            next_scope = f"{scope}.{node.name}" if scope else node.name
        for child in ast.iter_child_nodes(node):
            _walk(child, next_scope)

    _walk(tree, "")
    return mapping


def _extract_conditional_exprs(
    tree: ast.Module,
    target_lines: set[int],
    scope_map: dict[ast.AST, str],
) -> list[tuple[str, str, int, ast.expr]]:
    """Return `(scope, stmt_kind, lineno, expr)` for conditional expressions touching lines."""
    items: list[tuple[str, str, int, ast.expr]] = []

    def _overlaps(node: ast.AST) -> bool:
        start = getattr(node, "lineno", None)
        end = getattr(node, "end_lineno", start)
        if start is None or end is None:
            return False
        return any(start <= ln <= end for ln in target_lines)

    for node in ast.walk(tree):
        scope = scope_map.get(node, "")
        if isinstance(node, ast.If) and _overlaps(node.test):
            items.append((scope, "if", node.test.lineno, node.test))
        elif isinstance(node, ast.While) and _overlaps(node.test):
            items.append((scope, "while", node.test.lineno, node.test))
        elif isinstance(node, ast.Assert) and _overlaps(node.test):
            items.append((scope, "assert", node.test.lineno, node.test))
        elif isinstance(node, ast.Return) and node.value is not None and _overlaps(node.value):
            if isinstance(node.value, ast.BoolOp) or target_lines:
                items.append((scope, "return", node.value.lineno, node.value))
        elif isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            val = node.value
            if val is not None and _overlaps(val):
                items.append((scope, "assign", val.lineno, val))
    return items


def _check_removed_bool_clause(
    old_expr: ast.BoolOp,
    new_exprs: list[tuple[str, str, int, ast.expr]],
    scope: str,
    stmt_kind: str,
) -> tuple[str, str] | None:
    """Detect when a BoolOp drops >=1 operand while keeping all remaining operands unchanged."""
    op_type: type[ast.boolop] = type(old_expr.op)
    op_word = "and" if isinstance(old_expr.op, ast.And) else "or"
    old_ops = _flatten_boolop(old_expr, op_type)
    if len(old_ops) < 2:
        return None
    old_set = set(old_ops)

    for n_scope, n_kind, _n_ln, n_expr in new_exprs:
        if n_scope != scope or n_kind != stmt_kind:
            continue
        new_ops = _flatten_boolop(n_expr, op_type)
        if not new_ops or len(new_ops) >= len(old_ops):
            continue
        new_set = set(new_ops)
        if new_set.issubset(old_set):
            removed = [op for op in old_ops if op not in new_set]
            if removed:
                snippet = _truncate(f"{op_word} " + f" {op_word} ".join(removed))
                hint = (
                    f"A `{op_word}` sub-condition was removed from `{stmt_kind}`; "
                    "add a regression test covering inputs where the removed clause is critical."
                )
                return snippet, hint
    return None


def _source_header_line(lines: list[str], lineno: int) -> str:
    if 1 <= lineno <= len(lines):
        return lines[lineno - 1].strip()
    return ""


def _analyze_file_hunks(
    rel_path: str,
    old_source: str,
    new_source: str,
    hunks: list[tuple[set[int], set[int]]],
) -> list[dict[str, Any]]:
    try:
        old_tree = ast.parse(old_source, filename=rel_path)
        new_tree = ast.parse(new_source, filename=rel_path)
    except SyntaxError:
        return []

    old_lines = old_source.splitlines()
    old_scopes = _enclosing_func_map(old_tree)
    new_scopes = _enclosing_func_map(new_tree)

    alerts: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, int, str]] = set()

    for old_ln_set, new_ln_set in hunks:
        if not old_ln_set:
            continue

        matched_if_lines: set[int] = set()
        old_conds = _extract_conditional_exprs(old_tree, old_ln_set, old_scopes)
        new_conds = _extract_conditional_exprs(new_tree, new_ln_set, new_scopes)

        # Rule 1: Removed boolean clause (`and` / `or` operand strictly dropped)
        for scope, kind, ln, expr in old_conds:
            if not isinstance(expr, ast.BoolOp):
                continue
            hit = _check_removed_bool_clause(expr, new_conds, scope, kind)
            if hit is not None:
                snippet, hint = hit
                key = (rel_path, ln, "removed_bool_clause")
                if key not in seen_keys:
                    seen_keys.add(key)
                    alerts.append(
                        {
                            "file": rel_path,
                            "line": ln,
                            "kind": "removed_bool_clause",
                            "removed_snippet": snippet,
                            "hint": hint,
                        }
                    )
                if kind == "if":
                    matched_if_lines.add(ln)

        # Rule 2: Removed `if` guard or `except` handler without replacement in the same hunk
        new_if_starts = {
            n.lineno for n in ast.walk(new_tree) if isinstance(n, ast.If) and n.lineno in new_ln_set
        }
        new_except_starts = {
            n.lineno
            for n in ast.walk(new_tree)
            if isinstance(n, ast.ExceptHandler) and n.lineno in new_ln_set
        }

        for node in ast.walk(old_tree):
            if isinstance(node, ast.If) and node.lineno in old_ln_set:
                if node.lineno in matched_if_lines or new_if_starts:
                    continue
                header = _source_header_line(old_lines, node.lineno) or ast.unparse(node.test)
                snippet = _truncate(header)
                key = (rel_path, node.lineno, "removed_guard")
                if key not in seen_keys:
                    seen_keys.add(key)
                    alerts.append(
                        {
                            "file": rel_path,
                            "line": node.lineno,
                            "kind": "removed_guard",
                            "removed_snippet": snippet,
                            "hint": (
                                "An `if`/`elif` guard was removed without a replacement guard "
                                "in this hunk; add a boundary test exercising the unguarded path."
                            ),
                        }
                    )
            elif isinstance(node, ast.ExceptHandler) and node.lineno in old_ln_set:
                if new_except_starts:
                    continue
                header = _source_header_line(old_lines, node.lineno)
                if not header:
                    exc_t = ast.unparse(node.type) if node.type else ""
                    header = f"except {exc_t}:".strip()
                snippet = _truncate(header)
                key = (rel_path, node.lineno, "removed_guard")
                if key not in seen_keys:
                    seen_keys.add(key)
                    alerts.append(
                        {
                            "file": rel_path,
                            "line": node.lineno,
                            "kind": "removed_guard",
                            "removed_snippet": snippet,
                            "hint": (
                                "An `except` handler was removed without a replacement handler "
                                "in this hunk; verify error propagation with `pytest.raises(...)`."
                            ),
                        }
                    )

    alerts.sort(key=lambda a: (a["file"], a["line"], a["kind"]))
    return alerts


def detect_deleted_logic_alerts(
    repo_path: Path,
    ctx: DiffContext,
    max_alerts: int = 3,
) -> list[dict[str, Any]]:
    """Detect removed boolean clauses and removed `if`/`except` guards in source Python diffs."""
    if not ctx.raw_diff or max_alerts <= 0:
        return []

    base_lookup_ref = (
        "HEAD"
        if (ctx.working_tree or ctx.staged) and ctx.base_ref in ("", "HEAD~1")
        else (ctx.base_ref or "HEAD")
    )

    hunks_by_file: dict[str, list[tuple[set[int], set[int]]]] = {}
    try:
        patch_set = PatchSet(ctx.raw_diff)
    except Exception:
        return []

    for pf in patch_set:
        norm_path = normalize_repo_path(pf.path)
        file_hunks: list[tuple[set[int], set[int]]] = []
        for hunk in pf:
            old_set = {
                int(ln.source_line_no)
                for ln in hunk
                if ln.is_removed and ln.source_line_no is not None
            }
            new_set = {
                int(ln.target_line_no)
                for ln in hunk
                if ln.is_added and ln.target_line_no is not None
            }
            if old_set:
                file_hunks.append((old_set, new_set))
        if file_hunks:
            hunks_by_file[norm_path] = file_hunks

    alerts: list[dict[str, Any]] = []
    for fd in ctx.file_diffs:
        if (
            fd.is_test_file
            or fd.change_type == ChangeType.DELETED
            or fd.change_type == ChangeType.ADDED
            or not fd.file_path.endswith(".py")
            or not fd.deleted_lines
        ):
            continue
        rel_path = normalize_repo_path(fd.file_path)
        file_hunks = hunks_by_file.get(rel_path, [])
        if not file_hunks:
            continue

        old_rel = normalize_repo_path(fd.old_path or fd.file_path)
        old_source = _git_show(repo_path, base_lookup_ref, old_rel)
        if old_source is None:
            continue

        if ctx.working_tree:
            abs_new = repo_path / rel_path
            if not abs_new.is_file():
                continue
            new_source = abs_new.read_text(encoding="utf-8", errors="replace")
        else:
            fetched_new = _git_show(repo_path, ctx.head_ref, rel_path)
            if fetched_new is None:
                continue
            new_source = fetched_new

        alerts.extend(_analyze_file_hunks(rel_path, old_source, new_source, file_hunks))
        if len(alerts) >= max_alerts:
            return alerts[:max_alerts]

    return alerts[:max_alerts]
