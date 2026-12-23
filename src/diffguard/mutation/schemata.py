"""Safe function-body Mutant Schemata compiler with exact baseline line mapping."""

from __future__ import annotations

import ast
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from diffguard.mutation.generator import GeneratedMutant
from diffguard.utils import normalize_repo_path

_SOURCE_SENSITIVE_RE = re.compile(
    r"\b("
    r"inspect\.(?:getsource|getsourcelines|findsource|currentframe)"
    r"|linecache\.getline"
    r"|tb_lineno"
    r"|co_firstlineno"
    r")\b"
)

_DISABLE_VALUES = frozenset({"1", "true", "yes"})


@dataclass
class SchemataMutantEntry:
    """Single mutant compiled into a file's conditional Schemata source."""

    index: int
    generated: GeneratedMutant
    target_abs: str
    line_span: list[int]


@dataclass
class SchemataPlan:
    """Compiled Schemata overrides, baseline line maps, and fallback mutants."""

    file_overrides: dict[str, str] = field(default_factory=dict)
    line_maps_by_abs: dict[str, dict[int, int]] = field(default_factory=dict)
    entries: list[SchemataMutantEntry] = field(default_factory=list)
    fallback_mutants: list[GeneratedMutant] = field(default_factory=list)
    fallback_reasons: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class _FunctionScope:
    local_names: frozenset[str]
    global_names: frozenset[str]
    nonlocal_names: frozenset[str]
    has_yield: bool
    is_async: bool


def schemata_disabled() -> bool:
    """Return True when Mutant Schemata is disabled via `DIFFGUARD_DISABLE_SCHEMATA`."""
    return os.environ.get("DIFFGUARD_DISABLE_SCHEMATA", "").strip().lower() in _DISABLE_VALUES


def _has_source_sensitive_access(text: str) -> bool:
    return bool(_SOURCE_SENSITIVE_RE.search(text))


def _collect_target_names(node: ast.AST, out: set[str]) -> None:
    if isinstance(node, ast.Name):
        out.add(node.id)
    elif isinstance(node, (ast.Tuple, ast.List)):
        for elt in node.elts:
            _collect_target_names(elt, out)
    elif isinstance(node, ast.Starred):
        _collect_target_names(node.value, out)


def _analyze_function_scope(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> _FunctionScope:
    """Summarize binding scope and generator/async traits without entering nested defs."""
    locals_set: set[str] = set()
    globals_set: set[str] = set()
    nonlocals_set: set[str] = set()
    has_yield = False

    for arg in (
        *fn.args.posonlyargs,
        *fn.args.args,
        *fn.args.kwonlyargs,
    ):
        locals_set.add(arg.arg)
    if fn.args.vararg is not None:
        locals_set.add(fn.args.vararg.arg)
    if fn.args.kwarg is not None:
        locals_set.add(fn.args.kwarg.arg)

    def _walk_body(node: ast.AST) -> None:
        nonlocal has_yield
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            locals_set.add(node.name)
            for dec in node.decorator_list:
                _walk_body(dec)
            for dflt in node.args.defaults:
                _walk_body(dflt)
            for kw_dflt in node.args.kw_defaults:
                if kw_dflt is not None:
                    _walk_body(kw_dflt)
            return
        if isinstance(node, ast.ClassDef):
            locals_set.add(node.name)
            for dec in node.decorator_list:
                _walk_body(dec)
            for base in node.bases:
                _walk_body(base)
            for kw in node.keywords:
                _walk_body(kw)
            return
        if isinstance(node, ast.Lambda):
            for dflt in node.args.defaults:
                _walk_body(dflt)
            for kw_dflt in node.args.kw_defaults:
                if kw_dflt is not None:
                    _walk_body(kw_dflt)
            return
        if isinstance(node, (ast.Yield, ast.YieldFrom)):
            has_yield = True
        elif isinstance(node, ast.Global):
            globals_set.update(node.names)
        elif isinstance(node, ast.Nonlocal):
            nonlocals_set.update(node.names)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            locals_set.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            locals_set.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    locals_set.add("*")
                else:
                    locals_set.add(alias.asname or alias.name.split(".", 1)[0])
        elif isinstance(node, ast.NamedExpr):
            _collect_target_names(node.target, locals_set)
        for child in ast.iter_child_nodes(node):
            _walk_body(child)

    for stmt in fn.body:
        _walk_body(stmt)

    return _FunctionScope(
        local_names=frozenset(locals_set),
        global_names=frozenset(globals_set),
        nonlocal_names=frozenset(nonlocals_set),
        has_yield=has_yield,
        is_async=isinstance(fn, ast.AsyncFunctionDef),
    )


def _iter_eligible_functions(
    tree: ast.Module,
) -> list[tuple[tuple[str | None, str, int], ast.FunctionDef | ast.AsyncFunctionDef]]:
    """Collect top-level functions and direct class methods (skip nested functions)."""
    found: list[tuple[tuple[str | None, str, int], ast.FunctionDef | ast.AsyncFunctionDef]] = []
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found.append(((None, stmt.name, stmt.lineno), stmt))
        elif isinstance(stmt, ast.ClassDef):
            for sub in stmt.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    found.append(((stmt.name, sub.name, sub.lineno), sub))
    return found


def _find_enclosing_function(
    funcs: list[tuple[tuple[str | None, str, int], ast.FunctionDef | ast.AsyncFunctionDef]],
    start_line: int,
    end_line: int,
) -> tuple[tuple[str | None, str, int], ast.FunctionDef | ast.AsyncFunctionDef] | None:
    for key, fn in funcs:
        body_start = fn.body[0].lineno if fn.body else fn.lineno
        fn_end = fn.end_lineno or fn.lineno
        if body_start <= start_line and end_line <= fn_end:
            return key, fn
    return None


def _is_docstring_stmt(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def _extract_body_lines(
    source_text: str,
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    skip_docstring: bool,
    lines: list[str] | None = None,
) -> tuple[int, int, str, list[str]]:
    """Return `(start_0idx, end_0idx_excl, body_indent, body_lines)` for a function body."""
    src_lines = lines if lines is not None else source_text.splitlines(keepends=True)
    first_stmt = fn.body[1] if (skip_docstring and len(fn.body) > 1) else fn.body[0]
    start_idx = first_stmt.lineno - 1
    end_idx = int(fn.end_lineno or first_stmt.lineno)
    body_indent = ""
    for ln in src_lines[start_idx:end_idx]:
        if ln.strip():
            body_indent = ln[: len(ln) - len(ln.lstrip(" "))]
            break
    body_lines = list(src_lines[start_idx:end_idx])
    if body_lines and not body_lines[-1].endswith("\n"):
        body_lines[-1] += "\n"
    return start_idx, end_idx, body_indent, body_lines


def _extract_mutated_fn_via_slice(
    orig_fn: ast.FunctionDef | ast.AsyncFunctionDef,
    orig_len: int,
    mut_lines: list[str],
    *,
    keep_doc: bool,
) -> tuple[ast.FunctionDef | ast.AsyncFunctionDef, list[str]] | None:
    """Fast path: parse only the enclosing function slice instead of the whole file."""
    delta = len(mut_lines) - orig_len
    s_start = orig_fn.lineno - 1
    s_end = int(orig_fn.end_lineno or orig_fn.lineno) + delta
    if not (0 <= s_start < s_end <= len(mut_lines)):
        return None
    slice_lines = mut_lines[s_start:s_end]
    header_offset = 1 if orig_fn.col_offset > 0 else 0
    wrapped = ("class _DG:\n" if header_offset else "") + "".join(slice_lines)
    try:
        slice_tree = ast.parse(wrapped)
    except SyntaxError:
        return None
    container: list[ast.stmt] = slice_tree.body
    if header_offset:
        if not container or not isinstance(container[0], ast.ClassDef):
            return None
        container = container[0].body
    if len(container) != 1 or not isinstance(container[0], (ast.FunctionDef, ast.AsyncFunctionDef)):
        return None
    mut_fn = container[0]
    if mut_fn.name != orig_fn.name or not mut_fn.body:
        return None
    if keep_doc and (len(mut_fn.body) <= 1 or not _is_docstring_stmt(mut_fn.body[0])):
        return mut_fn, []
    first_stmt = mut_fn.body[1] if (keep_doc and len(mut_fn.body) > 1) else mut_fn.body[0]
    b_start = first_stmt.lineno - 1 - header_offset
    b_end = int(mut_fn.end_lineno or first_stmt.lineno) - header_offset
    mut_body_lines = list(slice_lines[b_start:b_end])
    if mut_body_lines and not mut_body_lines[-1].endswith("\n"):
        mut_body_lines[-1] += "\n"
    return mut_fn, mut_body_lines


def _indent_lines(lines: list[str], prefix: str = "    ") -> list[str]:
    out: list[str] = []
    for ln in lines:
        out.append(f"{prefix}{ln}" if ln.strip() else ln)
    return out


def _compile_file_schemata(
    orig_source: str,
    file_mutants: list[GeneratedMutant],
    next_index: int,
) -> tuple[str | None, dict[int, int], list[tuple[int, GeneratedMutant]], dict[str, str]]:
    """Compile safe mutants for one source file into a single Schemata module."""
    try:
        orig_tree = ast.parse(orig_source)
    except SyntaxError:
        return None, {}, [], {gm.mutant.mutant_id: "syntax_error" for gm in file_mutants}

    orig_funcs = _iter_eligible_functions(orig_tree)
    grouped: dict[
        tuple[str | None, str, int],
        tuple[ast.FunctionDef | ast.AsyncFunctionDef, list[tuple[GeneratedMutant, list[str]]]],
    ] = {}
    rejected: dict[str, str] = {}

    orig_lines = orig_source.splitlines(keepends=True)
    if orig_lines and not orig_lines[-1].endswith("\n"):
        orig_lines[-1] += "\n"
    orig_len = len(orig_lines)

    for gm in file_mutants:
        m = gm.mutant
        end_ln = m.end_line if m.end_line and m.end_line >= m.line_no else m.line_no
        if gm.is_import_time:
            rejected[m.mutant_id] = "import_time"
            continue
        if gm.unsafe_side_effects:
            rejected[m.mutant_id] = "unsafe_side_effects"
            continue

        match = _find_enclosing_function(orig_funcs, m.line_no, end_ln)
        if match is None:
            rejected[m.mutant_id] = "no_eligible_enclosing_function"
            continue
        key, orig_fn = match
        if not orig_fn.body:
            rejected[m.mutant_id] = "empty_function_body"
            continue

        keep_doc = _is_docstring_stmt(orig_fn.body[0]) and len(orig_fn.body) > 1
        mut_lines = gm.mutated_source.splitlines(keepends=True)
        if mut_lines and not mut_lines[-1].endswith("\n"):
            mut_lines[-1] += "\n"
        sliced = _extract_mutated_fn_via_slice(orig_fn, orig_len, mut_lines, keep_doc=keep_doc)
        if sliced is not None:
            mut_fn, mut_body_lines = sliced
        else:
            try:
                mut_tree = ast.parse(gm.mutated_source)
            except SyntaxError:
                rejected[m.mutant_id] = "syntax_error"
                continue
            mut_funcs = _iter_eligible_functions(mut_tree)
            mut_fn_opt: ast.FunctionDef | ast.AsyncFunctionDef | None = None
            for m_key, m_node in mut_funcs:
                if m_key[0] == key[0] and m_key[1] == key[1] and m_key[2] == key[2]:
                    mut_fn_opt = m_node
                    break
            if mut_fn_opt is None:
                rejected[m.mutant_id] = "mutated_function_not_found"
                continue
            mut_fn = mut_fn_opt
            mut_body_lines = []

        if _analyze_function_scope(orig_fn) != _analyze_function_scope(mut_fn):
            rejected[m.mutant_id] = "scope_or_generator_change"
            continue

        if keep_doc and (len(mut_fn.body) <= 1 or not _is_docstring_stmt(mut_fn.body[0])):
            rejected[m.mutant_id] = "docstring_changed"
            continue

        if not mut_body_lines:
            _, _, _, mut_body_lines = _extract_body_lines(
                gm.mutated_source, mut_fn, skip_docstring=keep_doc, lines=mut_lines
            )
        if key not in grouped:
            grouped[key] = (orig_fn, [])
        grouped[key][1].append((gm, mut_body_lines))

    if not grouped:
        return None, {}, [], rejected

    ordered_keys = sorted(grouped.keys(), key=lambda k: k[2])
    out_lines: list[str] = []
    line_map: dict[int, int] = {}
    accepted: list[tuple[int, GeneratedMutant]] = []
    cursor = 0
    idx = next_index

    for key in ordered_keys:
        orig_fn, mut_items = grouped[key]
        keep_doc = _is_docstring_stmt(orig_fn.body[0]) and len(orig_fn.body) > 1
        start_idx, end_idx, body_indent, orig_body = _extract_body_lines(
            orig_source, orig_fn, skip_docstring=keep_doc, lines=orig_lines
        )
        if start_idx < cursor:
            for gm, _ in mut_items:
                rejected[gm.mutant.mutant_id] = "overlapping_function_span"
            continue

        for src_idx in range(cursor, start_idx):
            out_lines.append(orig_lines[src_idx])
            line_map[len(out_lines)] = src_idx + 1

        out_lines.append(f"{body_indent}import _dg_mut_state\n")
        out_lines.append(f"{body_indent}if _dg_mut_state.current == 0:\n")
        for offset, body_ln in enumerate(_indent_lines(orig_body)):
            out_lines.append(body_ln)
            line_map[len(out_lines)] = start_idx + offset + 1

        for gm, mut_body in mut_items:
            out_lines.append(f"{body_indent}elif _dg_mut_state.current == {idx}:\n")
            out_lines.extend(_indent_lines(mut_body))
            accepted.append((idx, gm))
            idx += 1

        out_lines.append(f"{body_indent}else:\n")
        out_lines.append(f"{body_indent}    raise RuntimeError('Invalid _dg_mut_state.current')\n")
        cursor = end_idx

    for src_idx in range(cursor, len(orig_lines)):
        out_lines.append(orig_lines[src_idx])
        line_map[len(out_lines)] = src_idx + 1

    schemata_src = "".join(out_lines)
    try:
        ast.parse(schemata_src)
    except SyntaxError:
        for _, gm in accepted:
            rejected[gm.mutant.mutant_id] = "schemata_compile_error"
        return None, {}, [], rejected

    return schemata_src, line_map, accepted, rejected


def build_schemata_plan(
    repo_path: Path,
    mutants: list[GeneratedMutant],
    *,
    test_files: list[str] | None = None,
) -> SchemataPlan:
    """Build a safe Mutant Schemata compilation plan for `mutants`."""
    plan = SchemataPlan()
    if not mutants:
        return plan

    if schemata_disabled():
        plan.fallback_mutants = list(mutants)
        for gm in mutants:
            plan.fallback_reasons[gm.mutant.mutant_id] = "disabled_by_env"
        return plan

    resolved_root = repo_path.resolve()
    for tf in test_files or ():
        test_abs = resolved_root / normalize_repo_path(tf)
        if test_abs.is_file():
            text = test_abs.read_text(encoding="utf-8", errors="replace")
            if _has_source_sensitive_access(text):
                plan.fallback_mutants = list(mutants)
                for gm in mutants:
                    plan.fallback_reasons[gm.mutant.mutant_id] = "source_sensitive_test"
                return plan

    by_file: dict[str, list[GeneratedMutant]] = {}
    for gm in mutants:
        rel = normalize_repo_path(gm.mutant.file_path)
        by_file.setdefault(rel, []).append(gm)

    next_idx = 1
    accepted_by_id: dict[str, SchemataMutantEntry] = {}
    for rel, file_mutants in by_file.items():
        abs_path = (resolved_root / rel).resolve()
        if not abs_path.is_file():
            for gm in file_mutants:
                plan.fallback_reasons[gm.mutant.mutant_id] = "missing_source_file"
            continue
        orig_source = abs_path.read_text(encoding="utf-8", errors="replace")
        if _has_source_sensitive_access(orig_source):
            for gm in file_mutants:
                plan.fallback_reasons[gm.mutant.mutant_id] = "source_sensitive_access"
            continue
        schemata_src, line_map, accepted, rejected = _compile_file_schemata(
            orig_source, file_mutants, next_idx
        )
        plan.fallback_reasons.update(rejected)
        if schemata_src is None or not accepted:
            continue
        abs_str = str(abs_path)
        plan.file_overrides[abs_str] = schemata_src
        plan.line_maps_by_abs[abs_str] = line_map
        for m_idx, gm in accepted:
            end_ln = (
                gm.mutant.end_line
                if gm.mutant.end_line and gm.mutant.end_line >= gm.mutant.line_no
                else gm.mutant.line_no
            )
            accepted_by_id[gm.mutant.mutant_id] = SchemataMutantEntry(
                index=m_idx,
                generated=gm,
                target_abs=abs_str,
                line_span=list(range(gm.mutant.line_no, end_ln + 1)),
            )
            next_idx = max(next_idx, m_idx + 1)

    for gm in mutants:
        entry = accepted_by_id.get(gm.mutant.mutant_id)
        if entry is not None:
            plan.entries.append(entry)
        else:
            plan.fallback_mutants.append(gm)

    return plan
