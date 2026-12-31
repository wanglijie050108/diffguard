"""Minimal git diff + AST tier classifier + two-tier cache for DiffGuard v3.1."""

from __future__ import annotations

import ast
import difflib
import hashlib
import subprocess
import threading
import tomllib
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, NamedTuple

ReplacementTier = Literal["A", "B", "C", "NONE"]
DiffKind = Literal["PURELY_ADDITIVE", "MIXED", "MODIFIED_ONLY", "NONE"]

_ZERO_OID = "0" * 40
_ASYNC_GEN_CORO_MASK = 0x20 | 0x80 | 0x200
_ALLOWED_METHOD_DECORATORS = frozenset(
    {
        "property",
        "cached_property",
        "functools.cached_property",
        "classmethod",
        "staticmethod",
    }
)
_BLOB_CACHE_MAX_ENTRIES = 256
_BLOB_CACHE_MAX_BYTES = 16 * 1024 * 1024
_BLOB_SINGLE_MAX_BYTES = 4 * 1024 * 1024
_SRC_CACHE_MAX_ENTRIES = 16


@dataclass
class FilePatchPlan:
    src_file: str
    tier: Literal["A", "B", "C"]
    old_src: str
    new_src: str
    old_exists: bool = True
    new_exists: bool = True
    changed_lines: list[int] = field(default_factory=list)
    tier_a_funcs: list[dict[str, str | None]] = field(default_factory=list)
    tier_b_items: list[dict[str, str | None]] = field(default_factory=list)
    old_added_imports: list[str] = field(default_factory=list)
    mutant_targets: list[dict[str, str | None]] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    has_added_code: bool = False
    has_modified_existing: bool = False

    def to_payload(self) -> dict[str, Any]:
        return {
            "src_file": self.src_file,
            "tier": self.tier,
            "old_src": self.old_src,
            "new_src": self.new_src,
            "old_exists": self.old_exists,
            "new_exists": self.new_exists,
            "changed_lines": self.changed_lines,
            "funcs": self.tier_a_funcs,
            "tier_b_items": self.tier_b_items,
            "old_added_imports": self.old_added_imports,
            "mutant_targets": self.mutant_targets,
            "has_modified_existing": self.has_modified_existing,
        }


@dataclass
class RepoDiffAnalysis:
    repo_path: Path
    base_ref: str
    tier: ReplacementTier
    env_fingerprint: str
    diff_kind: DiffKind = "NONE"
    patches: list[FilePatchPlan] = field(default_factory=list)
    changed_src_files: list[str] = field(default_factory=list)
    changed_test_files: list[str] = field(default_factory=list)
    added_test_nodeids: list[str] = field(default_factory=list)
    added_symbols: list[str] = field(default_factory=list)
    added_params: list[str] = field(default_factory=list)
    added_modules: list[str] = field(default_factory=list)
    runtime_config_changed: bool = False
    reasons: list[str] = field(default_factory=list)


class _StatusEntry(NamedTuple):
    path: str
    xy: str
    head_oid: str
    index_oid: str


class _GitSnapshot(NamedTuple):
    head_sha: str
    base_sha: str
    dirty_entries: dict[str, _StatusEntry]
    changed_paths: set[str]
    absent_on_base: set[str]


class _CachedSrcDiff(NamedTuple):
    tier: ReplacementTier
    diff_kind: DiffKind
    patches: list[FilePatchPlan]
    changed_src_files: list[str]
    added_symbols: list[str]
    added_params: list[str]
    added_modules: list[str]
    runtime_config_changed: bool
    reasons: list[str]


_CACHE_LOCK = threading.Lock()
_BASE_BLOB_CACHE: OrderedDict[tuple[str, str, str], bytes | None] = OrderedDict()
_BASE_BLOB_CACHE_BYTES = 0
_SRC_DIFF_CACHE: OrderedDict[tuple[Any, ...], _CachedSrcDiff] = OrderedDict()


def clear_diff_caches() -> None:
    """Clear bounded in-process base-blob and source-diff caches."""
    global _BASE_BLOB_CACHE_BYTES
    with _CACHE_LOCK:
        _BASE_BLOB_CACHE.clear()
        _BASE_BLOB_CACHE_BYTES = 0
        _SRC_DIFF_CACHE.clear()


def _git(repo_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )


def _is_leaf_test_module(rel_path: str) -> bool:
    name = Path(rel_path.replace("\\", "/")).name
    return (
        name != "conftest.py"
        and name.endswith(".py")
        and (name.startswith("test_") or name.endswith("_test.py"))
    )


_NON_SRC_DIRS = frozenset({"tests", "test", "testing", "benchmarks", "scripts", "docs", "examples"})
_NON_SRC_TOP_FILES = frozenset({"setup.py", "noxfile.py", "conftest.py"})


def _is_src_module(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("./")
    if not norm.endswith(".py") or _is_leaf_test_module(norm):
        return False
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return False
    name = parts[-1]
    if name == "conftest.py":
        return False
    if len(parts) == 1 and name in _NON_SRC_TOP_FILES:
        return False
    return not any(p in _NON_SRC_DIRS for p in parts[:-1])


def _read_disk_bytes(repo_path: Path, rel_path: str) -> bytes | None:
    try:
        p = repo_path / rel_path
        return p.read_bytes() if p.is_file() else None
    except OSError:
        return None


def _runtime_pyproject_digest(text: str) -> str:
    try:
        data = tomllib.loads(text)
    except Exception:
        return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()
    tool = data.get("tool")
    rel = {
        "project": data.get("project"),
        "pytest": tool.get("pytest") if isinstance(tool, dict) else None,
    }
    return hashlib.sha256(repr(rel).encode("utf-8")).hexdigest()


def _collect_git_snapshot(repo_path: Path, base_ref: str, staged: bool) -> _GitSnapshot:
    proc = _git(repo_path, "status", "--porcelain=v2", "-z", "--branch", "--untracked-files=all")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or "not a git repository"
        raise ValueError(f"Not a valid Git repository ({repo_path}): {detail}")
    tokens, head_sha, i = proc.stdout.split("\x00"), "", 0
    dirty: dict[str, _StatusEntry] = {}
    changed: set[str] = set()
    absent: set[str] = set()

    def _nr(s: str) -> str:
        n = s.replace("\\", "/")
        return n[2:] if n.startswith("./") else n

    while i < len(tokens):
        tok, i = tokens[i], i + 1
        if not tok:
            continue
        if tok.startswith("# branch.oid "):
            oid = tok[13:].strip()
            head_sha = "" if oid == "(initial)" else oid
        elif tok.startswith("? "):
            rel = _nr(tok[2:])
            dirty[rel] = _StatusEntry(rel, "??", _ZERO_OID, _ZERO_OID)
            absent.add(rel)
            if not staged:
                changed.add(rel)
        elif tok[0] == "1":
            p = tok.split(" ", 8)
            if len(p) >= 9 and not p[2].startswith("S"):
                xy, h_oid, i_oid, rel = p[1], p[6], p[7], _nr(p[8])
                dirty[rel] = _StatusEntry(rel, xy, h_oid, i_oid)
                if h_oid == _ZERO_OID:
                    absent.add(rel)
                if (xy[0] != ".") if staged else (xy != ".."):
                    changed.add(rel)
        elif tok[0] == "2":
            p, orig_tok, i = tok.split(" ", 9), (tokens[i] if i < len(tokens) else ""), i + 1
            if len(p) >= 10 and not p[2].startswith("S"):
                xy, h_oid, i_oid, rel, orig = p[1], p[6], p[7], _nr(p[9]), _nr(orig_tok)
                dirty[rel] = _StatusEntry(rel, xy, _ZERO_OID, i_oid)
                absent.add(rel)
                if orig:
                    dirty.setdefault(orig, _StatusEntry(orig, xy, h_oid, _ZERO_OID))
                if not staged or xy[0] != ".":
                    changed.add(rel)
                    if orig and (not staged or xy[0] == "R"):
                        changed.add(orig)
        elif tok[0] == "u":
            p = tok.split(" ", 10)
            if len(p) >= 11 and not p[2].startswith("S"):
                rel = _nr(p[10])
                dirty[rel] = _StatusEntry(rel, p[1], p[7], _ZERO_OID)
                changed.add(rel)
    if base_ref == "HEAD":
        return _GitSnapshot(head_sha, head_sha, dirty, changed, absent)
    bp = _git(repo_path, "rev-parse", "--verify", "--quiet", base_ref)
    base_sha = bp.stdout.strip() if bp.returncode == 0 else ""
    if bp.returncode != 0 or not base_sha:
        raise ValueError(f"Invalid base_ref: {base_ref!r}")
    d_args = [
        "diff",
        "--no-renames",
        "--name-status",
        "-z",
        *(["--cached"] if staged else []),
        base_ref,
    ]
    d_tok = _git(repo_path, *d_args).stdout.split("\x00")
    pairs = [
        (d_tok[j], _nr(d_tok[j + 1]))
        for j in range(0, len(d_tok) - 1, 2)
        if d_tok[j] and d_tok[j + 1]
    ]
    nh_c = {pt for _, pt in pairs}
    nh_a = {pt for st, pt in pairs if st.startswith("A")}
    if not staged:
        untr = {r for r, e in dirty.items() if e.xy == "??"}
        nh_c |= untr
        nh_a |= untr
    return _GitSnapshot(head_sha, base_sha, dirty, nh_c, nh_a)


def _fetch_blobs_batch(
    repo_path: Path, base_sha: str, base_paths: list[str], staged_paths: list[str]
) -> tuple[dict[str, bytes | None], dict[str, bytes | None]]:
    global _BASE_BLOB_CACHE_BYTES
    repo_key = str(repo_path)
    base_out: dict[str, bytes | None] = {}
    staged_out: dict[str, bytes | None] = {}
    req_items: list[tuple[str, str, str]] = []
    for rel in dict.fromkeys(base_paths):
        if not base_sha:
            base_out[rel] = None
            continue
        bkey = (repo_key, base_sha, rel)
        with _CACHE_LOCK:
            hit = bkey in _BASE_BLOB_CACHE
            if hit:
                _BASE_BLOB_CACHE.move_to_end(bkey)
                base_out[rel] = _BASE_BLOB_CACHE[bkey]
        if not hit:
            req_items.append(("base", rel, f"{base_sha}:{rel}"))
    req_items.extend(("staged", rel, f":{rel}") for rel in dict.fromkeys(staged_paths))
    if not req_items:
        return base_out, staged_out
    payload = ("\n".join(s for _, _, s in req_items) + "\n").encode("utf-8")
    data = subprocess.run(
        ["git", "cat-file", "--batch"],
        input=payload,
        cwd=str(repo_path),
        capture_output=True,
        text=False,
        timeout=20,
    ).stdout
    pos = 0
    for kind, rel, _ in req_items:
        nl = data.find(b"\n", pos)
        blob: bytes | None = None
        if nl >= 0:
            header, pos = data[pos:nl], nl + 1
            if not header.endswith((b" missing", b" ambiguous")):
                parts = header.split()
                if len(parts) == 3 and parts[1] in (b"blob", b"tree", b"commit", b"tag"):
                    size = int(parts[2])
                    raw, pos = data[pos : pos + size], pos + size + 1
                    blob = raw if parts[1] == b"blob" else None
        if kind == "base":
            base_out[rel] = blob
            sz = len(blob) if blob is not None else 0
            if base_sha and sz <= _BLOB_SINGLE_MAX_BYTES:
                with _CACHE_LOCK:
                    old = _BASE_BLOB_CACHE.pop((repo_key, base_sha, rel), None)
                    _BASE_BLOB_CACHE_BYTES += sz - (len(old) if old is not None else 0)
                    _BASE_BLOB_CACHE[(repo_key, base_sha, rel)] = blob
                    while (
                        len(_BASE_BLOB_CACHE) > _BLOB_CACHE_MAX_ENTRIES
                        or _BASE_BLOB_CACHE_BYTES > _BLOB_CACHE_MAX_BYTES
                    ):
                        _, ev = _BASE_BLOB_CACHE.popitem(last=False)
                        _BASE_BLOB_CACHE_BYTES -= len(ev) if ev is not None else 0
        else:
            staged_out[rel] = blob
    return base_out, staged_out


def _compute_fingerprint(
    repo_path: Path,
    snap: _GitSnapshot,
    staged: bool,
    base_blobs: dict[str, bytes | None],
    staged_blobs: dict[str, bytes | None],
) -> str:
    h = hashlib.blake2b(digest_size=16)
    h.update(snap.head_sha.encode("utf-8"))
    h.update(b"\x00")
    h.update(snap.base_sha.encode("utf-8"))
    h.update(b"\x00")
    h.update(b"1" if staged else b"0")
    h.update(b"\x00")

    for norm in sorted(snap.dirty_entries):
        if _is_leaf_test_module(norm):
            continue
        if not (norm.endswith(".py") or norm in ("pyproject.toml", "uv.lock")):
            continue
        entry = snap.dirty_entries[norm]
        if norm == "pyproject.toml":
            old_cfg = (base_blobs.get(norm) or b"").decode("utf-8", errors="replace")
            new_raw = staged_blobs.get(norm) if staged else _read_disk_bytes(repo_path, norm)
            new_cfg = (new_raw or b"").decode("utf-8", errors="replace")
            if _runtime_pyproject_digest(old_cfg) == _runtime_pyproject_digest(new_cfg):
                continue
            h.update(f"{norm}\x1f{entry.xy}\x1f{_runtime_pyproject_digest(new_cfg)}\x00".encode())
            continue
        if staged:
            val = entry.index_oid if entry.index_oid != _ZERO_OID else "DELETED"
        else:
            raw_bytes = _read_disk_bytes(repo_path, norm)
            val = (
                "DELETED"
                if raw_bytes is None
                else hashlib.blake2b(raw_bytes, digest_size=16).hexdigest()
            )
        h.update(f"{norm}\x1f{entry.xy}\x1f{val}\x00".encode())
    return h.hexdigest()[:24]


def compute_env_fingerprint(
    repo_path: Path, base_ref: str = "HEAD", *, staged: bool = False
) -> str:
    """Hash HEAD + base_ref + dirty/untracked non-leaf-test Python files + runtime pyproject."""
    resolved = repo_path.resolve()
    snap = _collect_git_snapshot(resolved, base_ref, staged)
    base_req = (
        ["pyproject.toml"]
        if "pyproject.toml" in snap.dirty_entries and "pyproject.toml" not in snap.absent_on_base
        else []
    )
    stg_req = ["pyproject.toml"] if (staged and "pyproject.toml" in snap.dirty_entries) else []
    base_blobs, stg_blobs = _fetch_blobs_batch(resolved, snap.base_sha, base_req, stg_req)
    return _compute_fingerprint(resolved, snap, staged, base_blobs, stg_blobs)


def _changed_line_numbers(old_s: str, new_s: str) -> list[int]:
    old_lines = old_s.splitlines()
    new_lines = new_s.splitlines()
    lo = 0
    min_len = min(len(old_lines), len(new_lines))
    while lo < min_len and old_lines[lo] == new_lines[lo]:
        lo += 1
    hi_old = len(old_lines)
    hi_new = len(new_lines)
    while hi_old > lo and hi_new > lo and old_lines[hi_old - 1] == new_lines[hi_new - 1]:
        hi_old -= 1
        hi_new -= 1
    if lo == hi_old and lo == hi_new:
        return []
    out: list[int] = []
    matcher = difflib.SequenceMatcher(None, old_lines[lo:hi_old], new_lines[lo:hi_new], False)
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag in ("insert", "replace"):
            out.extend(range(lo + j1 + 1, lo + j2 + 1))
    return out


def _is_dunder_all_stmt(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.Assign):
        return any(isinstance(t, ast.Name) and t.id == "__all__" for t in stmt.targets)
    if isinstance(stmt, (ast.AnnAssign, ast.AugAssign)):
        return isinstance(stmt.target, ast.Name) and stmt.target.id == "__all__"
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Call)
        and isinstance(stmt.value.func, ast.Attribute)
        and isinstance(stmt.value.func.value, ast.Name)
        and stmt.value.func.value.id == "__all__"
        and stmt.value.func.attr in ("append", "extend")
    )


def _is_doc(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def _is_overload_func(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in node.decorator_list:
        if (isinstance(dec, ast.Name) and dec.id == "overload") or (
            isinstance(dec, ast.Attribute) and dec.attr == "overload"
        ):
            return True
    return False


def _parse_module_parts(
    src: str, filename: str
) -> tuple[
    list[tuple[str, str]],
    dict[str, tuple[list[str], list[str], list[str], list[str]]],
    dict[tuple[str | None, str], list[ast.FunctionDef | ast.AsyncFunctionDef]],
]:
    tree = ast.parse(src, filename=filename)
    top_stmts: list[tuple[str, str]] = []
    classes: dict[str, tuple[list[str], list[str], list[str], list[str]]] = {}
    funcs: dict[tuple[str | None, str], list[ast.FunctionDef | ast.AsyncFunctionDef]] = {}
    for stmt in tree.body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            top_stmts.append(("import", ast.unparse(stmt)))
        elif _is_dunder_all_stmt(stmt):
            top_stmts.append(("dunder_all", ast.unparse(stmt)))
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not _is_overload_func(stmt):
                funcs.setdefault((None, stmt.name), []).append(stmt)
        elif isinstance(stmt, ast.ClassDef):
            non_m: list[str] = []
            for sub in stmt.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if not _is_overload_func(sub):
                        funcs.setdefault((stmt.name, sub.name), []).append(sub)
                elif not _is_doc(sub):
                    non_m.append(ast.unparse(sub))
            classes[stmt.name] = (
                [ast.unparse(b) for b in stmt.bases],
                [ast.unparse(k) for k in stmt.keywords],
                [ast.unparse(d) for d in stmt.decorator_list],
                non_m,
            )
        elif not _is_doc(stmt):
            top_stmts.append((type(stmt).__name__, ast.unparse(stmt)))
    return top_stmts, classes, funcs


def _compile_fn_code_info(
    node: ast.FunctionDef | ast.AsyncFunctionDef, cls_name: str | None, filename: str
) -> tuple[tuple[str, ...], int]:
    fn_ast = ast.parse(ast.unparse(node), filename=filename).body[0]
    body: list[ast.stmt] = (
        [ast.ClassDef(cls_name, [], [], [fn_ast], [], [])] if cls_name else [fn_ast]
    )
    code = compile(ast.fix_missing_locations(ast.Module(body, [])), filename, "exec")
    scope = (
        next(c for c in code.co_consts if isinstance(c, type(code)) and c.co_name == cls_name)
        if cls_name
        else code
    )
    fn_code = next(
        c for c in scope.co_consts if isinstance(c, type(code)) and c.co_name == node.name
    )
    return fn_code.co_freevars, fn_code.co_flags & _ASYNC_GEN_CORO_MASK


def _has_zero_arg_super(node: ast.AST) -> bool:
    return any(
        isinstance(sub, ast.Call)
        and isinstance(sub.func, ast.Name)
        and sub.func.id == "super"
        and len(sub.args) == 0
        for sub in ast.walk(node)
    )


def _extract_test_func_spans(src: str, norm_path: str) -> list[tuple[int, int, str]]:
    try:
        tree = ast.parse(src, filename=norm_path)
    except SyntaxError:
        return []
    spans: list[tuple[int, int, str]] = []
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name.startswith(
            "test_"
        ):
            s = min((d.lineno for d in stmt.decorator_list), default=stmt.lineno)
            spans.append((s, int(stmt.end_lineno or stmt.lineno), f"{norm_path}::{stmt.name}"))
        elif isinstance(stmt, ast.ClassDef):
            for sub in stmt.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub.name.startswith(
                    "test_"
                ):
                    s = min((d.lineno for d in sub.decorator_list), default=sub.lineno)
                    spans.append(
                        (
                            s,
                            int(sub.end_lineno or sub.lineno),
                            f"{norm_path}::{stmt.name}::{sub.name}",
                        )
                    )
    return spans


def _extract_added_test_nodeids(
    test_files: list[str],
    base_blobs: dict[str, bytes | None],
    new_blobs: dict[str, bytes | None],
) -> list[str]:
    seen: dict[str, None] = {}
    for tf in test_files:
        new_b, old_b = new_blobs.get(tf), base_blobs.get(tf)
        if new_b is None or (
            old_b is not None and old_b.replace(b"\r\n", b"\n") == new_b.replace(b"\r\n", b"\n")
        ):
            continue
        new_s = new_b.decode("utf-8", errors="replace")
        spans = _extract_test_func_spans(new_s, tf)
        if old_b is None:
            for _, _, nid in spans:
                seen.setdefault(nid)
            continue
        added = _changed_line_numbers(old_b.decode("utf-8", errors="replace"), new_s)
        for ln in added:
            for start, end, nid in spans:
                if start <= ln <= end:
                    seen.setdefault(nid)
    return list(seen)


def _module_identifiers(rel_path: str, repo_path: Path) -> set[str]:
    parts = (rel_path.replace("\\", "/").removesuffix(".py")).split("/")
    if parts and parts[0] == "src" and (repo_path / "src").is_dir():
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return {x for x in ([".".join(parts), parts[-1], parts[0]] if parts else []) if x}


def _classify_diff_kind(has_added: bool, has_modified: bool) -> DiffKind:
    if has_added and has_modified:
        return "MIXED"
    return "PURELY_ADDITIVE" if has_added else ("MODIFIED_ONLY" if has_modified else "NONE")


def _analyze_source_patches(
    resolved: Path,
    changed_src: list[str],
    base_blobs: dict[str, bytes | None],
    new_blobs: dict[str, bytes | None],
    runtime_cfg_changed: bool,
    initial_reasons: list[str],
) -> _CachedSrcDiff:
    patches: list[FilePatchPlan] = []
    added_symbols: set[str] = set()
    added_params: set[str] = set()
    added_modules: set[str] = set()
    effective_src: list[str] = []
    reasons = list(initial_reasons)
    any_added = False
    any_modified = runtime_cfg_changed
    overall_tier: ReplacementTier = "C" if runtime_cfg_changed else "A"

    for sf in changed_src:
        old_b, new_b = base_blobs.get(sf), new_blobs.get(sf)
        if (old_b is None) == (new_b is None) and (
            old_b is None
            or new_b is None
            or old_b.replace(b"\r\n", b"\n") == new_b.replace(b"\r\n", b"\n")
        ):
            continue
        effective_src.append(sf)
        old_s = None if old_b is None else old_b.decode("utf-8", errors="replace")
        new_s = None if new_b is None else new_b.decode("utf-8", errors="replace")
        old_exists = old_s is not None
        new_exists = new_s is not None
        ch_lines = (
            _changed_line_numbers(old_s, new_s) if (old_s is not None and new_s is not None) else []
        )

        if not old_exists or not new_exists:
            overall_tier = "C"
            mut_targets_new: list[dict[str, str | None]] = []
            f_added, f_mod = False, not (not old_exists and new_s is not None)
            if not f_mod and new_s is not None:
                f_added = True
                added_modules.update(_module_identifiers(sf, resolved))
                ch_lines = list(range(1, len(new_s.splitlines()) + 1))
                try:
                    _, cls_new, fn_new = _parse_module_parts(new_s, sf)
                except SyntaxError:
                    cls_new, fn_new = {}, {}
                added_symbols.update(cls_new)
                for c_new, f_new in sorted(fn_new, key=lambda x: (x[0] or "", x[1])):
                    added_symbols.add(f_new)
                    mut_targets_new.append({"cls": c_new, "name": f_new})
            any_added |= f_added
            any_modified |= f_mod
            reasons.append(f"{sf}:NEW_OR_DELETED_MODULE")
            patches.append(
                FilePatchPlan(
                    sf,
                    "C",
                    old_s or "",
                    new_s or "",
                    old_exists,
                    new_exists,
                    ch_lines,
                    [],
                    [],
                    [],
                    mut_targets_new,
                    ["NEW_OR_DELETED_MODULE"],
                    f_added,
                    f_mod,
                )
            )
            continue

        assert old_s is not None and new_s is not None
        try:
            top_o, cls_o, fn_o = _parse_module_parts(old_s, sf)
            top_n, cls_n, fn_n = _parse_module_parts(new_s, sf)
        except SyntaxError as exc:
            overall_tier, any_modified = "C", True
            reasons.append(f"{sf}:SYNTAX_ERROR({exc.msg})")
            patches.append(
                FilePatchPlan(
                    sf,
                    "C",
                    old_s,
                    new_s,
                    True,
                    True,
                    ch_lines,
                    [],
                    [],
                    [],
                    [],
                    [f"SYNTAX_ERROR({exc.msg})"],
                    False,
                    True,
                )
            )
            continue

        file_tier: Literal["A", "B", "C"] = "A"
        file_reasons: list[str] = []
        f_added = False
        f_mod = False
        old_imps = [s for k, s in top_o if k == "import" and (k, s) not in set(top_n)]

        if top_o != top_n:
            sym_diff = set(top_o) ^ set(top_n)
            non_imp = sorted({k for k, _ in sym_diff if k != "import"})
            if non_imp:
                file_tier = "C"
                file_reasons.append(f"TOP_EXEC({','.join(non_imp)})")
                if any(k not in ("import", "dunder_all") for k, _ in sym_diff):
                    f_mod = True
            else:
                file_tier = "B"
                file_reasons.append("TOP_IMPORT_CHANGED")

        for cname in sorted(set(cls_o) | set(cls_n)):
            if cls_o.get(cname) != cls_n.get(cname):
                file_tier = "C"
                file_reasons.append(f"CLASS_BODY_OR_HEADER({cname})")
                if cname not in cls_o:
                    added_symbols.add(cname)
                    f_added = True
                else:
                    f_mod = True

        funcs_a: list[dict[str, str | None]] = []
        items_b: list[dict[str, str | None]] = []
        mut_targets: list[dict[str, str | None]] = []

        for fk in sorted(set(fn_o) | set(fn_n), key=lambda x: (x[0] or "", x[1])):
            cls_name, fn_name = fk
            label = f"{cls_name}.{fn_name}" if cls_name else fn_name
            old_defs = fn_o.get(fk, [])
            new_defs = fn_n.get(fk, [])
            if len(old_defs) > 1 or len(new_defs) > 1:
                if [ast.unparse(d) for d in old_defs] != [ast.unparse(d) for d in new_defs]:
                    file_tier = "C"
                    file_reasons.append(f"DUPLICATE_OR_DESCRIPTOR_FN({label})")
                    if not old_defs:
                        f_added = True
                        added_symbols.add(fn_name)
                    else:
                        f_mod = True
                    if new_defs:
                        mut_targets.append({"cls": cls_name, "name": fn_name})
                    if old_defs and new_defs:
                        old_p_u = {
                            a.arg
                            for d in old_defs
                            for a in (*d.args.posonlyargs, *d.args.args, *d.args.kwonlyargs)
                        }
                        new_p_u = {
                            a.arg
                            for d in new_defs
                            for a in (*d.args.posonlyargs, *d.args.args, *d.args.kwonlyargs)
                        }
                        added_params.update(new_p_u - old_p_u)
                continue
            if not old_defs:
                f_added = True
                nn = new_defs[0]
                decs_n = [ast.unparse(d) for d in nn.decorator_list]
                added_symbols.add(fn_name)
                mut_targets.append({"cls": cls_name, "name": fn_name})
                if cls_name is None and decs_n:
                    file_tier = "C"
                    file_reasons.append(f"ADDED_DECORATED_TOP_FN({label})")
                elif cls_name is not None and any(
                    d not in _ALLOWED_METHOD_DECORATORS for d in decs_n
                ):
                    file_tier = "C"
                    file_reasons.append(f"ADDED_UNKNOWN_METHOD_DEC({label})")
                else:
                    if file_tier == "A":
                        file_tier = "B"
                    items_b.append({"cls": cls_name, "name": fn_name, "action": "del"})
                    file_reasons.append(f"ADD_FN({label})")
            elif not new_defs:
                f_mod = True
                if file_tier == "A":
                    file_tier = "B"
                items_b.append({"cls": cls_name, "name": fn_name, "action": "set"})
                file_reasons.append(f"DEL_FN({label})")
            elif ast.unparse(old_defs[0]) != ast.unparse(new_defs[0]):
                f_mod = True
                no, nn = old_defs[0], new_defs[0]
                decs_o = [ast.unparse(d) for d in no.decorator_list]
                decs_n = [ast.unparse(d) for d in nn.decorator_list]
                fv_o, fl_o = _compile_fn_code_info(no, cls_name, sf)
                fv_n, fl_n = _compile_fn_code_info(nn, cls_name, sf)
                old_p = {a.arg for a in (*no.args.posonlyargs, *no.args.args, *no.args.kwonlyargs)}
                new_p = {a.arg for a in (*nn.args.posonlyargs, *nn.args.args, *nn.args.kwonlyargs)}
                added_params.update(new_p - old_p)
                mut_targets.append({"cls": cls_name, "name": fn_name})

                if cls_name is None and (decs_o or decs_n):
                    file_tier = "C"
                    file_reasons.append(f"DECORATED_TOP_FN({label})")
                elif cls_name is None and len(fv_o) != len(fv_n):
                    file_tier = "C"
                    file_reasons.append(f"FREEVAR_COUNT_CHG({label})")
                elif cls_name is not None and any(
                    d not in _ALLOWED_METHOD_DECORATORS for d in (*decs_o, *decs_n)
                ):
                    file_tier = "C"
                    file_reasons.append(f"UNKNOWN_METHOD_DEC({label})")
                else:
                    needs_b = (
                        decs_o != decs_n
                        or ast.unparse(no.args) != ast.unparse(nn.args)
                        or _has_zero_arg_super(no)
                        or _has_zero_arg_super(nn)
                        or fv_o != fv_n
                        or fl_o != fl_n
                    )
                    if needs_b:
                        if file_tier == "A":
                            file_tier = "B"
                        items_b.append({"cls": cls_name, "name": fn_name, "action": "set"})
                        file_reasons.append(f"TIER_B_MOD({label})")
                    else:
                        funcs_a.append({"cls": cls_name, "name": fn_name})
                        file_reasons.append(f"TIER_A_MOD({label})")

        if file_tier == "B":
            for fa in funcs_a:
                items_b.append({"cls": fa["cls"], "name": fa["name"], "action": "set"})
            funcs_a = []
        if file_tier == "C":
            overall_tier = "C"
        elif file_tier == "B" and overall_tier == "A":
            overall_tier = "B"

        any_added |= f_added
        any_modified |= f_mod
        reasons.extend(f"{sf}:{r}" for r in file_reasons)
        patches.append(
            FilePatchPlan(
                sf,
                file_tier,
                old_s,
                new_s,
                True,
                True,
                ch_lines,
                funcs_a,
                items_b,
                old_imps,
                mut_targets,
                file_reasons,
                f_added,
                f_mod,
            )
        )

    if not effective_src and not runtime_cfg_changed:
        return _CachedSrcDiff(
            "NONE", "NONE", [], [], [], [], [], False, reasons or ["NO_SOURCE_DIFF"]
        )
    return _CachedSrcDiff(
        overall_tier,
        _classify_diff_kind(any_added, any_modified),
        patches,
        effective_src,
        sorted(added_symbols),
        sorted(added_params),
        sorted(added_modules),
        runtime_cfg_changed,
        reasons,
    )


def analyze_repo_diff(
    repo_path: Path,
    *,
    base_ref: str = "HEAD",
    staged: bool = False,
) -> RepoDiffAnalysis:
    """Classify working-tree/staged changes into Tier A / B / C with two-tier caching."""
    resolved = repo_path.resolve()
    snap = _collect_git_snapshot(resolved, base_ref, staged)

    changed_src: list[str] = []
    changed_tests: list[str] = []
    has_uv_lock = False
    has_pyproject = "pyproject.toml" in snap.changed_paths or "pyproject.toml" in snap.dirty_entries

    for rel in sorted(snap.changed_paths):
        if rel == "uv.lock":
            has_uv_lock = True
        elif _is_leaf_test_module(rel):
            changed_tests.append(rel)
        elif _is_src_module(rel):
            changed_src.append(rel)

    def _get_new(rel: str) -> bytes | None:
        return stg_blobs.get(rel) if staged else _read_disk_bytes(resolved, rel)

    base_req = [
        p
        for p in (*(["pyproject.toml"] if has_pyproject else []), *changed_src, *changed_tests)
        if p not in snap.absent_on_base
    ]
    stg_req = (
        [
            *([k for k in ("pyproject.toml",) if k in snap.dirty_entries]),
            *changed_src,
            *changed_tests,
        ]
        if staged
        else []
    )
    base_blobs, stg_blobs = _fetch_blobs_batch(resolved, snap.base_sha, base_req, stg_req)
    env_fp = _compute_fingerprint(resolved, snap, staged, base_blobs, stg_blobs)
    added_nodeids = _extract_added_test_nodeids(
        changed_tests, base_blobs, {tf: _get_new(tf) for tf in changed_tests}
    )

    cache_key = (str(resolved), base_ref, staged, snap.head_sha, snap.base_sha, env_fp)
    with _CACHE_LOCK:
        cached = _SRC_DIFF_CACHE.get(cache_key)
        if cached is not None:
            _SRC_DIFF_CACHE.move_to_end(cache_key)
    if cached is None:
        runtime_cfg_changed = has_uv_lock
        init_reasons = ["uv.lock changed"] if has_uv_lock else []
        if "pyproject.toml" in snap.changed_paths:
            old_cfg = (base_blobs.get("pyproject.toml") or b"").decode("utf-8", errors="replace")
            new_cfg = (_get_new("pyproject.toml") or b"").decode("utf-8", errors="replace")
            if _runtime_pyproject_digest(old_cfg) != _runtime_pyproject_digest(new_cfg):
                runtime_cfg_changed = True
                init_reasons.append("pyproject.toml runtime section changed")
        cached = _analyze_source_patches(
            resolved,
            changed_src,
            base_blobs,
            {sf: _get_new(sf) for sf in changed_src},
            runtime_cfg_changed,
            init_reasons,
        )
        with _CACHE_LOCK:
            _SRC_DIFF_CACHE[cache_key] = cached
            _SRC_DIFF_CACHE.move_to_end(cache_key)
            while len(_SRC_DIFF_CACHE) > _SRC_CACHE_MAX_ENTRIES:
                _SRC_DIFF_CACHE.popitem(last=False)

    return RepoDiffAnalysis(
        resolved,
        base_ref,
        cached.tier,
        env_fp,
        cached.diff_kind,
        list(cached.patches),
        list(cached.changed_src_files),
        changed_tests,
        added_nodeids,
        list(cached.added_symbols),
        list(cached.added_params),
        list(cached.added_modules),
        cached.runtime_config_changed,
        list(cached.reasons),
    )
