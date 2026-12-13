"""Token-budgeted AST context slicer (P0 target + P1 callee signatures + P2 style)."""

import ast
import copy
import re
from pathlib import Path

from pydantic import BaseModel, Field

from diffguard.context.style_miner import RepositoryStyle, StyleMiner
from diffguard.impact.call_graph import CallGraphEngine
from diffguard.models.diff import FileDiff
from diffguard.utils import normalize_repo_path

_BUILTIN_AND_TYPING_NAMES = frozenset(
    {
        "int",
        "str",
        "float",
        "bool",
        "bytes",
        "bytearray",
        "object",
        "dict",
        "list",
        "set",
        "frozenset",
        "tuple",
        "None",
        "Any",
        "Optional",
        "Union",
        "Sequence",
        "Iterable",
        "Iterator",
        "Mapping",
        "MutableMapping",
        "Callable",
        "Type",
        "Literal",
        "Final",
        "ClassVar",
        "Annotated",
        "Self",
        "Never",
        "Path",
        "PurePath",
    }
)


_EXTERNAL_IO_MODULES = frozenset(
    {
        "httpx",
        "httpcore",
        "requests",
        "aiohttp",
        "urllib",
        "urllib3",
        "socket",
        "ssl",
        "http",
        "ftplib",
        "smtplib",
        "sqlalchemy",
        "sqlite3",
        "psycopg",
        "psycopg2",
        "pymysql",
        "pymongo",
        "redis",
        "aioredis",
        "asyncpg",
        "aiosqlite",
        "grpc",
        "websockets",
        "boto3",
        "botocore",
    }
)


class ContextBundle(BaseModel):
    """分层裁剪后的 LLM 上下文包（严格受 Token 预算控制）。"""

    file_path: str
    p0_diff_and_targets: str
    p1_callee_signatures: str
    p2_style_examples: str
    estimated_tokens: int = 0
    prompt_text: str
    style: RepositoryStyle = Field(default_factory=RepositoryStyle)
    has_async_code: bool = False
    external_io_libs: list[str] = Field(default_factory=list)


def estimate_tokens(text: str) -> int:
    """Fast heuristic token estimator (~4 chars per token)."""
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def _truncate_to_tokens(text: str, token_budget: int) -> str:
    if token_budget <= 0 or not text:
        return ""
    max_chars = token_budget * 4
    if len(text) <= max_chars:
        return text
    return text[: max(0, max_chars - 24)].rstrip() + "\n# ... [truncated]"


def strip_function_body_to_signature(source: str, symbol_name: str) -> str | None:
    """Keep decorators, signature, type annotations, and docstring; replace body with `...`."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None

    parts = symbol_name.split(".")
    target_name = parts[-1]
    class_scope = parts[:-1]

    def _find_node(
        body: list[ast.stmt],
        remaining_classes: list[str],
    ) -> ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | None:
        if remaining_classes:
            cls_name = remaining_classes[0]
            for stmt in body:
                if isinstance(stmt, ast.ClassDef) and stmt.name == cls_name:
                    return _find_node(stmt.body, remaining_classes[1:])
            return None
        for stmt in body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if stmt.name == target_name:
                    return stmt
        return None

    node = _find_node(tree.body, class_scope)
    if node is None:
        return None

    cloned = copy.deepcopy(node)
    if isinstance(cloned, (ast.FunctionDef, ast.AsyncFunctionDef)):
        new_body: list[ast.stmt] = []
        if (
            cloned.body
            and isinstance(cloned.body[0], ast.Expr)
            and isinstance(cloned.body[0].value, ast.Constant)
            and isinstance(cloned.body[0].value.value, str)
        ):
            new_body.append(cloned.body[0])
        new_body.append(ast.Expr(value=ast.Constant(value=...)))
        cloned.body = new_body
    elif isinstance(cloned, ast.ClassDef):
        new_cls_body: list[ast.stmt] = []
        if (
            cloned.body
            and isinstance(cloned.body[0], ast.Expr)
            and isinstance(cloned.body[0].value, ast.Constant)
            and isinstance(cloned.body[0].value.value, str)
        ):
            new_cls_body.append(cloned.body[0])
        new_cls_body.append(ast.Expr(value=ast.Constant(value=...)))
        cloned.body = new_cls_body

    ast.fix_missing_locations(cloned)
    rendered = ast.unparse(cloned)
    if class_scope:
        return f"# In class {'.'.join(class_scope)}\n{rendered}"
    return rendered


def _extract_custom_exceptions(source: str) -> list[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    exceptions: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            base_names = [ast.unparse(b) for b in node.bases]
            if any("Error" in b or "Exception" in b for b in base_names):
                exceptions.append(ast.unparse(node))
    return exceptions


def extract_file_diff_section(full_diff_text: str, target_file_path: str) -> str:
    """Isolate the git diff hunk(s) belonging to `target_file_path`."""
    stripped = full_diff_text.strip()
    if not stripped or "diff --git " not in stripped:
        return stripped

    target = normalize_repo_path(target_file_path)
    blocks = re.split(r"(?m)(?=^diff --git )", stripped)
    matched: list[str] = []
    for block in blocks:
        header = block.splitlines()[0] if block else ""
        if f" b/{target}" in header or header.endswith(f" a/{target}"):
            matched.append(block.strip())
    return "\n\n".join(matched) if matched else stripped


def _find_class_node(body: list[ast.stmt], class_parts: list[str]) -> ast.ClassDef | None:
    if not class_parts:
        return None
    head, *tail = class_parts
    for stmt in body:
        if isinstance(stmt, ast.ClassDef) and stmt.name == head:
            if not tail:
                return stmt
            return _find_class_node(stmt.body, tail)
    return None


def _keep_class_contract_body(
    cls_node: ast.ClassDef,
    keep_init_body_lines: int = 25,
) -> ast.ClassDef:
    cloned = copy.deepcopy(cls_node)
    kept: list[ast.stmt] = []
    for stmt in cloned.body:
        if (
            not kept
            and isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            kept.append(stmt)
        elif isinstance(stmt, (ast.AnnAssign, ast.Assign)):
            kept.append(stmt)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name in (
            "__init__",
            "__post_init__",
        ):
            if keep_init_body_lines <= 0:
                init_body: list[ast.stmt] = []
                if (
                    stmt.body
                    and isinstance(stmt.body[0], ast.Expr)
                    and isinstance(stmt.body[0].value, ast.Constant)
                    and isinstance(stmt.body[0].value.value, str)
                ):
                    init_body.append(stmt.body[0])
                init_body.append(ast.Expr(value=ast.Constant(value=...)))
                stmt.body = init_body
            elif len(stmt.body) > keep_init_body_lines:
                stmt.body = [
                    *stmt.body[:keep_init_body_lines],
                    ast.Expr(value=ast.Constant(value=...)),
                ]
            kept.append(stmt)
    if not kept:
        kept.append(ast.Expr(value=ast.Constant(value=...)))
    cloned.body = kept
    ast.fix_missing_locations(cloned)
    return cloned


def extract_enclosing_class_skeleton(source: str, class_name: str) -> str | None:
    """Extract class bases, docstring, class attributes, and `__init__` for instantiating it."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None

    cls_node = _find_class_node(tree.body, class_name.split("."))
    if cls_node is None:
        return None

    contract = _keep_class_contract_body(cls_node, keep_init_body_lines=25)
    return f"# Enclosing class skeleton for {class_name}\n{ast.unparse(contract)}"


def _find_func_node(
    body: list[ast.stmt], qual_parts: list[str]
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    if not qual_parts:
        return None
    head, *tail = qual_parts
    for stmt in body:
        if tail and isinstance(stmt, ast.ClassDef) and stmt.name == head:
            return _find_func_node(stmt.body, tail)
        if (
            not tail
            and isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
            and stmt.name == head
        ):
            return stmt
    return None


def _collect_annotation_type_names(func: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    all_args = [
        *func.args.posonlyargs,
        *func.args.args,
        *func.args.kwonlyargs,
    ]
    if func.args.vararg is not None:
        all_args.append(func.args.vararg)
    if func.args.kwarg is not None:
        all_args.append(func.args.kwarg)

    exprs: list[ast.expr] = [a.annotation for a in all_args if a.annotation is not None]
    if func.returns is not None:
        exprs.append(func.returns)

    for expr in exprs:
        for node in ast.walk(expr):
            if isinstance(node, ast.Name):
                ident = node.id
                if ident not in _BUILTIN_AND_TYPING_NAMES and ident not in seen:
                    seen.add(ident)
                    names.append(ident)
    return names


def _resolve_module_file(repo_root: Path, dotted_module: str) -> Path | None:
    parts = [p for p in dotted_module.split(".") if p]
    if not parts:
        return None
    rel = Path(*parts)
    candidates = [
        repo_root / f"{rel.as_posix()}.py",
        repo_root / rel / "__init__.py",
    ]
    if parts[0] != "src":
        candidates.extend(
            [
                repo_root / "src" / f"{rel.as_posix()}.py",
                repo_root / "src" / rel / "__init__.py",
            ]
        )
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _extract_referenced_type_definitions(
    repo_root: Path,
    file_path: str,
    source: str,
    symbol_names: list[str],
    max_types: int = 5,
) -> list[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    pkg_parts = normalize_repo_path(file_path).split("/")[:-1]
    local_classes: dict[str, ast.ClassDef] = {
        stmt.name: stmt for stmt in tree.body if isinstance(stmt, ast.ClassDef)
    }
    imported_types: dict[str, tuple[str, str]] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom):
            if stmt.level > 0:
                trim = stmt.level - 1
                base = pkg_parts[: len(pkg_parts) - trim] if trim <= len(pkg_parts) else []
                mod_name = ".".join([*base, stmt.module] if stmt.module else base)
            else:
                mod_name = stmt.module or ""
            if not mod_name:
                continue
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                local_name = alias.asname or alias.name
                imported_types[local_name] = (mod_name, alias.name)

    target_funcs: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    for sym_name in symbol_names:
        fn = _find_func_node(tree.body, sym_name.split("."))
        if fn is not None:
            target_funcs.append(fn)
    if not target_funcs:
        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                target_funcs.append(stmt)

    type_names: list[str] = []
    seen_types: set[str] = set()
    for fn in target_funcs:
        for tname in _collect_annotation_type_names(fn):
            if tname not in seen_types:
                seen_types.add(tname)
                type_names.append(tname)

    rendered: list[str] = []
    parsed_cache: dict[Path, dict[str, ast.ClassDef]] = {}

    for tname in type_names:
        if len(rendered) >= max_types:
            break
        if tname in local_classes:
            cls_def = _keep_class_contract_body(local_classes[tname], keep_init_body_lines=0)
            rendered.append(ast.unparse(cls_def))
            continue
        if tname in imported_types:
            mod_name, orig_name = imported_types[tname]
            mod_file = _resolve_module_file(repo_root, mod_name)
            if mod_file is None:
                continue
            if mod_file not in parsed_cache:
                try:
                    mod_tree = ast.parse(mod_file.read_text(encoding="utf-8", errors="replace"))
                    parsed_cache[mod_file] = {
                        s.name: s for s in mod_tree.body if isinstance(s, ast.ClassDef)
                    }
                except (OSError, SyntaxError):
                    parsed_cache[mod_file] = {}
            ext_cls = parsed_cache[mod_file].get(orig_name)
            if ext_cls is not None:
                cls_def = _keep_class_contract_body(ext_cls, keep_init_body_lines=0)
                rel_mod = normalize_repo_path(mod_file, repo_root)
                rendered.append(f"# Type `{tname}` from {rel_mod}\n{ast.unparse(cls_def)}")

    return rendered


def _node_contains_async(node: ast.AST) -> bool:
    return any(
        isinstance(child, (ast.AsyncFunctionDef, ast.Await, ast.AsyncWith, ast.AsyncFor))
        for child in ast.walk(node)
    )


def _detect_async_and_external_io(
    source: str,
    symbol_names: list[str],
    file_path: str,
) -> tuple[bool, list[str]]:
    detected_io: set[str] = set()
    parts = [p for p in normalize_repo_path(file_path).split("/") if p]
    if parts and parts[0] == "src":
        parts = parts[1:]
    if parts:
        top_pkg = parts[0][:-3] if parts[0].endswith(".py") else parts[0]
        if top_pkg in _EXTERNAL_IO_MODULES:
            detected_io.add(top_pkg)

    if not source:
        return False, sorted(detected_io)

    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False, sorted(detected_io)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                if top in _EXTERNAL_IO_MODULES:
                    detected_io.add(top)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            top = node.module.split(".", 1)[0]
            if top in _EXTERNAL_IO_MODULES:
                detected_io.add(top)

    has_async = False
    if symbol_names:
        for sym_name in symbol_names:
            qual_parts = sym_name.split(".")
            target_node: ast.AST | None = _find_func_node(tree.body, qual_parts)
            if target_node is None:
                target_node = _find_class_node(tree.body, qual_parts)
            if target_node is not None and _node_contains_async(target_node):
                has_async = True
                break
    else:
        has_async = _node_contains_async(tree)

    return has_async, sorted(detected_io)


class ASTContextSlicer:
    """按 40% P0 / 35% P1 / 25% P2 预算分层裁剪 AST 上下文，消除大模型幻觉。"""

    def __init__(
        self,
        call_graph: CallGraphEngine | None = None,
        style_miner: StyleMiner | None = None,
    ) -> None:
        self.call_graph = call_graph
        self.style_miner = style_miner or StyleMiner()

    def build_context(
        self,
        repo_path: Path,
        file_diff: FileDiff,
        diff_text: str = "",
        token_budget: int = 6000,
        uncovered_lines: list[int] | None = None,
    ) -> ContextBundle:
        resolved_root = repo_path.resolve()
        target_path = resolved_root / file_diff.file_path
        source = (
            target_path.read_text(encoding="utf-8", errors="replace")
            if target_path.is_file()
            else ""
        )
        source_lines = source.splitlines()

        p0_budget = int(token_budget * 0.40)
        p1_budget = int(token_budget * 0.35)
        p2_budget = max(100, token_budget - p0_budget - p1_budget)

        # --- P0: Per-file PR Diff + enclosing class __init__/fields + changed functions ---
        p0_sections: list[str] = [f"### Target Module: `{file_diff.file_path}`"]
        if uncovered_lines:
            p0_sections.append(f"Uncovered changed lines: {uncovered_lines}")
        file_diff_snippet = extract_file_diff_section(diff_text, file_diff.file_path)
        if file_diff_snippet:
            p0_sections.append("#### Git Diff\n```diff\n" + file_diff_snippet + "\n```")

        if file_diff.changed_symbols and source_lines:
            seen_classes: set[str] = set()
            for sym in file_diff.changed_symbols:
                if "." in sym.symbol_name and sym.symbol_name.rsplit(".", 1)[-1] != "__init__":
                    cls_name = sym.symbol_name.rsplit(".", 1)[0]
                    if cls_name not in seen_classes:
                        seen_classes.add(cls_name)
                        skeleton = extract_enclosing_class_skeleton(source, cls_name)
                        if skeleton:
                            p0_sections.append(f"```python\n{skeleton}\n```")
                snippet = "\n".join(source_lines[max(0, sym.start_line - 1) : sym.end_line])
                p0_sections.append(
                    f"#### Changed Symbol `{sym.symbol_name}` "
                    f"(lines {sym.start_line}-{sym.end_line})\n```python\n{snippet}\n```"
                )
        elif source:
            p0_sections.append(f"#### Module Source\n```python\n{source}\n```")

        p0_text = _truncate_to_tokens("\n\n".join(p0_sections), p0_budget)

        # --- P1: Downstream callee signatures + referenced type contracts + exceptions ---
        p1_sections: list[str] = []
        if self.call_graph is not None and file_diff.changed_symbols:
            seen_callees: set[str] = set()
            for sym in file_diff.changed_symbols:
                node_id = f"{file_diff.file_path}::{sym.symbol_name}"
                for callee in self.call_graph.get_callees(node_id):
                    if callee.node_id in seen_callees:
                        continue
                    seen_callees.add(callee.node_id)
                    callee_path = resolved_root / callee.file_path
                    if not callee_path.is_file():
                        continue
                    callee_src = callee_path.read_text(encoding="utf-8", errors="replace")
                    sig = strip_function_body_to_signature(callee_src, callee.qualified_name)
                    if sig:
                        p1_sections.append(f"# From {callee.file_path}\n{sig}")

        if source:
            ref_types = _extract_referenced_type_definitions(
                repo_root=resolved_root,
                file_path=file_diff.file_path,
                source=source,
                symbol_names=[s.symbol_name for s in file_diff.changed_symbols],
            )
            if ref_types:
                p1_sections.append(
                    "# Referenced Type & Data Model Contracts\n" + "\n\n".join(ref_types)
                )

        custom_exceptions = _extract_custom_exceptions(source)
        if custom_exceptions:
            p1_sections.append("# Custom Exceptions\n" + "\n\n".join(custom_exceptions))

        p1_raw = (
            "### Downstream Signatures & Exceptions\n```python\n"
            + "\n\n".join(p1_sections)
            + "\n```"
            if p1_sections
            else "### Downstream Signatures & Exceptions\n(None)"
        )
        p1_text = _truncate_to_tokens(p1_raw, p1_budget)

        # --- P2: Repository fixtures, mock conventions & few-shot examples ---
        has_async, io_libs = _detect_async_and_external_io(
            source=source,
            symbol_names=[s.symbol_name for s in file_diff.changed_symbols],
            file_path=file_diff.file_path,
        )
        style = self.style_miner.mine(
            resolved_root,
            file_diff.file_path,
            prefer_async=has_async,
        )
        p2_sections: list[str] = [
            "### Repository Test Conventions",
            f"- Preferred Mock Style: `{style.mock_style}`",
            f"- Available Fixtures: {', '.join(style.fixtures) if style.fixtures else '(none)'}",
        ]
        if has_async or style.async_framework != "none":
            p2_sections.append(
                f"- Async Framework: `{style.async_framework}` "
                f"(marker: `{style.async_marker or 'none'}`)"
            )
        if io_libs:
            p2_sections.append(f"- Detected External I/O Libraries: {', '.join(io_libs)}")
        if style.io_mock_idioms:
            p2_sections.append(f"- Observed I/O & Mock Idioms: {', '.join(style.io_mock_idioms)}")
        if style.fixture_definitions:
            p2_sections.append(
                "#### Fixture Definitions\n```python\n"
                + "\n\n".join(style.fixture_definitions[:8])
                + "\n```"
            )
        if style.reference_test_files:
            p2_sections.append(f"- Reference Test Files: {', '.join(style.reference_test_files)}")
        if style.few_shot_examples:
            p2_sections.append("#### Few-Shot Existing Test Examples")
            for ex in style.few_shot_examples:
                p2_sections.append(f"```python\n{ex}\n```")

        p2_text = _truncate_to_tokens("\n\n".join(p2_sections), p2_budget)

        prompt_text = "\n\n".join([p0_text, p1_text, p2_text])
        return ContextBundle(
            file_path=file_diff.file_path,
            p0_diff_and_targets=p0_text,
            p1_callee_signatures=p1_text,
            p2_style_examples=p2_text,
            estimated_tokens=estimate_tokens(prompt_text),
            prompt_text=prompt_text,
            style=style,
            has_async_code=has_async,
            external_io_libs=io_libs,
        )
