"""Pure-AST 1-hop failure repair context extractor (stdlib only, zero target imports)."""

from __future__ import annotations

import ast
import difflib
import re
from pathlib import Path

from diffguard.utils import is_src_layout_root

_FIXTURE_NOT_FOUND_RE = re.compile(r"fixture ['\"]([^'\"]+)['\"] not found")
_NAME_ERROR_RE = re.compile(r"name ['\"]([A-Za-z_]\w*)['\"] is not defined")
_TYPEERROR_CALL_RES = (
    re.compile(r"([\w.]+)\(\) got an unexpected keyword argument ['\"]([^'\"]+)['\"]"),
    re.compile(r"([\w.]+)\(\) missing \d+ required (?:positional|keyword-only) argument"),
    re.compile(r"([\w.]+)\(\) takes .* positional argument"),
    re.compile(r"([\w.]+)\(\) got multiple values for argument"),
)
_IMPORT_FROM_RE = re.compile(r"cannot import name ['\"]([^'\"]+)['\"] from ['\"]([\w.]+)['\"]")
_MOD_ATTR_RE = re.compile(r"module ['\"]([\w.]+)['\"] has no attribute ['\"]([^'\"]+)['\"]")
_CLS_ATTR_RE = re.compile(
    r"['\"](?:type object )?([\w.]+)['\"](?: object)? has no attribute ['\"]([^'\"]+)['\"]"
)
_TB_FILE_RE = re.compile(r'([^\s:"\']+\.py):\d+')
_SKIP_CALL_NAMES = frozenset(
    {"assert", "str", "int", "float", "bool", "list", "dict", "set", "tuple", "len", "isinstance"}
)


def _is_test_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("./")
    parts = norm.split("/")
    name = parts[-1]
    return any(p in ("tests", "test") for p in parts[:-1]) or name.startswith("test_")


def _parse_ast(path: Path) -> ast.Module | None:
    try:
        return ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
    except (OSError, SyntaxError):
        return None


def _fixture_meta(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[str, str] | None:
    for dec in fn.decorator_list:
        tgt = dec.func if isinstance(dec, ast.Call) else dec
        ok = (isinstance(tgt, ast.Name) and tgt.id == "fixture") or (
            isinstance(tgt, ast.Attribute) and tgt.attr == "fixture"
        )
        if not ok:
            continue
        name, scope = fn.name, "function"
        if isinstance(dec, ast.Call):
            if (
                dec.args
                and isinstance(dec.args[0], ast.Constant)
                and isinstance(dec.args[0].value, str)
            ):
                scope = dec.args[0].value
            for kw in dec.keywords:
                if (
                    kw.arg in ("scope", "name")
                    and isinstance(kw.value, ast.Constant)
                    and isinstance(kw.value.value, str)
                ):
                    if kw.arg == "scope":
                        scope = kw.value.value
                    else:
                        name = kw.value.value
        return name, scope
    return None


def _conftest_fixtures(repo_root: Path, test_rel: str) -> list[str]:
    clean = test_rel.split("::", 1)[0].strip().replace("\\", "/")
    if not clean:
        return []
    cur = (repo_root / clean).resolve()
    if cur.is_file() or not cur.is_dir():
        cur = cur.parent
    out: list[str] = []
    while cur.is_relative_to(repo_root):
        cf = cur / "conftest.py"
        if cf.is_file() and (tree := _parse_ast(cf)) is not None:
            found = [
                f"{m[0]}({m[1]})"
                for s in tree.body
                if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))
                and (m := _fixture_meta(s))
            ]
            if found:
                rel_cf = cf.relative_to(repo_root).as_posix()
                out.append(f"FIXTURES({rel_cf}): {', '.join(found[:15])}")
        if cur == repo_root:
            break
        cur = cur.parent
    return out


def _source_candidates(repo_root: Path, text: str, changed: list[str], src_dir: str) -> list[Path]:
    ordered: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> None:
        try:
            rp = p.resolve()
        except OSError:
            return
        if rp in seen or not rp.is_file() or not rp.is_relative_to(repo_root):
            return
        if _is_test_path(rp.relative_to(repo_root).as_posix()):
            return
        seen.add(rp)
        ordered.append(rp)

    for rel in changed:
        _add(repo_root / rel)
    for m in _TB_FILE_RE.finditer(text):
        raw = m.group(1)
        if raw:
            p = Path(raw)
            _add(p if p.is_absolute() else (repo_root / raw))
    base = repo_root / src_dir
    if base.is_dir():
        for py in sorted(base.rglob("*.py"))[:50]:
            _add(py)
    return ordered[:40]


def _is_property_node(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    return any(
        (isinstance(d, ast.Name) and d.id in ("property", "cached_property"))
        or (isinstance(d, ast.Attribute) and d.attr in ("property", "cached_property"))
        for d in fn.decorator_list
    )


def _fmt_sig(qualname: str, fn: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    pfx = "async def" if isinstance(fn, ast.AsyncFunctionDef) else "def"
    dec_tag = ""
    for dec in fn.decorator_list:
        nm = (
            dec.id
            if isinstance(dec, ast.Name)
            else (dec.attr if isinstance(dec, ast.Attribute) else "")
        )
        if nm in ("classmethod", "staticmethod", "property", "cached_property"):
            dec_tag = f"@{nm} "
            break
    ret = f" -> {ast.unparse(fn.returns)}" if fn.returns is not None else ""
    return f"{dec_tag}{pfx} {qualname}({ast.unparse(fn.args)}){ret}"


def _find_signatures(repo_root: Path, callee: str, candidates: list[Path]) -> list[str]:
    parts = callee.split(".")
    target, owner = parts[-1], (parts[-2] if len(parts) >= 2 else None)
    out: list[str] = []
    for path in candidates:
        if (tree := _parse_ast(path)) is None:
            continue
        rel = path.relative_to(repo_root).as_posix()
        for s in tree.body:
            if (
                owner is None
                and isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))
                and s.name == target
            ):
                out.append(f"SIG({rel}:{s.lineno}): {_fmt_sig(s.name, s)}")
            elif isinstance(s, ast.ClassDef):
                if owner is None and s.name == target:
                    init = next(
                        (
                            x
                            for x in s.body
                            if isinstance(x, ast.FunctionDef) and x.name == "__init__"
                        ),
                        None,
                    )
                    if init is not None:
                        sig = _fmt_sig(f"{s.name}.__init__", init)
                        out.append(f"SIG({rel}:{init.lineno}): {sig}")
                    else:
                        is_dc = any("dataclass" in ast.unparse(d) for d in s.decorator_list)
                        fields = [
                            f"{sub.target.id}: {ast.unparse(sub.annotation)}"
                            + (f"={ast.unparse(sub.value)}" if sub.value is not None else "")
                            for sub in s.body
                            if isinstance(sub, ast.AnnAssign) and isinstance(sub.target, ast.Name)
                        ]
                        if is_dc and fields:
                            f_s = ", ".join(fields[:12])
                            out.append(f"SIG({rel}:{s.lineno}): @dataclass class {s.name}({f_s})")
                elif owner is None or s.name == owner:
                    for sub in s.body:
                        if (
                            isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef))
                            and sub.name == target
                        ):
                            sig = _fmt_sig(f"{s.name}.{sub.name}", sub)
                            out.append(f"SIG({rel}:{sub.lineno}): {sig}")
        if len(out) >= 2:
            break
    return out[:2]


def _module_exports(repo_root: Path, mod: str, src_dir: str) -> str | None:
    parts = mod.split(".")
    target = next(
        (
            c.resolve()
            for root in (repo_root / src_dir, repo_root / "src", repo_root)
            for c in (
                root.joinpath(*parts).with_suffix(".py"),
                root.joinpath(*parts, "__init__.py"),
            )
            if c.is_file() and c.resolve().is_relative_to(repo_root)
        ),
        None,
    )
    if target is None or (tree := _parse_ast(target)) is None:
        return None
    exports: list[str] = []
    for s in tree.body:
        if isinstance(s, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "__all__" for t in s.targets
        ):
            if isinstance(s.value, (ast.List, ast.Tuple, ast.Set)):
                exports = [
                    e.value
                    for e in s.value.elts
                    if isinstance(e, ast.Constant) and isinstance(e.value, str)
                ]
                if exports:
                    break
    if not exports:
        for s in tree.body:
            if isinstance(
                s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ) and not s.name.startswith("_"):
                exports.append(s.name)
            elif isinstance(s, ast.Assign):
                exports.extend(
                    t.id for t in s.targets if isinstance(t, ast.Name) and not t.id.startswith("_")
                )
    dedup = list(dict.fromkeys(exports))
    return f"EXPORTS({mod}): {', '.join(dedup[:20])}" if dedup else None


def _class_members(
    repo_root: Path,
    cls_name: str,
    candidates: list[Path],
    missing_attr: str = "",
    *,
    has_did_you_mean: bool = False,
) -> list[str]:
    simple = cls_name.split(".")[-1]
    for path in candidates:
        if (tree := _parse_ast(path)) is None:
            continue
        rel = path.relative_to(repo_root).as_posix()
        for s in tree.body:
            if isinstance(s, ast.ClassDef) and s.name == simple:
                mem: list[str] = []
                raw_names: list[str] = []
                for sub in s.body:
                    if isinstance(
                        sub, (ast.FunctionDef, ast.AsyncFunctionDef)
                    ) and not sub.name.startswith("_"):
                        raw_names.append(sub.name)
                        mem.append(f"{sub.name}(property)" if _is_property_node(sub) else sub.name)
                    elif isinstance(sub, ast.Assign):
                        for t in sub.targets:
                            if isinstance(t, ast.Name) and not t.id.startswith("_"):
                                raw_names.append(t.id)
                                mem.append(t.id)
                    elif (
                        isinstance(sub, ast.AnnAssign)
                        and isinstance(sub.target, ast.Name)
                        and not sub.target.id.startswith("_")
                    ):
                        raw_names.append(sub.target.id)
                        mem.append(sub.target.id)
                res: list[str] = []
                if missing_attr and not has_did_you_mean and raw_names:
                    close = difflib.get_close_matches(
                        missing_attr, list(dict.fromkeys(raw_names)), n=3, cutoff=0.55
                    )
                    if close:
                        res.append(f"DID_YOU_MEAN: {', '.join(close)}")
                if mem:
                    res.append(
                        f"METHODS({rel}::{s.name}): {', '.join(list(dict.fromkeys(mem))[:20])}"
                    )
                if res:
                    return res
    return []


def _expected_attrs_on_param(repo_root: Path, loc: str, stmt: str, missing_attr: str) -> list[str]:
    if not loc or ":" not in loc or not stmt or not missing_attr:
        return []
    f_part, ln_part = loc.rsplit(":", 1)
    if not ln_part.isdigit():
        return []
    src_p = (repo_root / f_part).resolve()
    if not src_p.is_file() or not src_p.is_relative_to(repo_root):
        return []
    if _is_test_path(src_p.relative_to(repo_root).as_posix()):
        return []
    m_var = re.search(rf"\b([A-Za-z_]\w*)\.{re.escape(missing_attr)}\b", stmt)
    if not m_var:
        return []
    var_name = m_var.group(1)
    if (tree := _parse_ast(src_p)) is None:
        return []
    fail_ln = int(ln_part)
    enclosing: ast.FunctionDef | ast.AsyncFunctionDef | None = None
    best_span = 10**9
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end_ln = int(node.end_lineno or node.lineno)
            if node.lineno <= fail_ln <= end_ln:
                span = end_ln - node.lineno
                if span < best_span:
                    best_span = span
                    enclosing = node
    if enclosing is None:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for node in ast.walk(enclosing):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == var_name
            and not (node.attr.startswith("__") and node.attr.endswith("__"))
            and node.attr not in seen
        ):
            seen.add(node.attr)
            found.append(node.attr)
    if len(found) < 2:
        return []
    ordered = [missing_attr, *sorted(a for a in found if a != missing_attr)]
    if missing_attr not in seen:
        ordered = sorted(found)
    return [f"EXPECTED_ATTRS({var_name}): {', '.join(ordered[:10])}"]


def _stmt_callees(stmt: str) -> list[str]:
    cleaned = stmt.strip()
    if not cleaned:
        return []
    try:
        tree = ast.parse(cleaned)
    except SyntaxError:
        return []
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id not in _SKIP_CALL_NAMES:
                names.append(node.func.id)
            elif isinstance(node.func, ast.Attribute) and node.func.attr not in _SKIP_CALL_NAMES:
                names.append(node.func.attr)
    return list(dict.fromkeys(names))


def _path_to_module(repo_root: Path, path: Path, src_dir: str) -> str:
    rel = path.resolve().relative_to(repo_root)
    parts = list(rel.parts)
    # Strip `src/` layout root (including repos with `src/__init__.py` + src-layout config).
    if parts and parts[0] == "src" and is_src_layout_root(repo_root):
        parts = parts[1:]
    if parts and parts[-1] == "__init__.py":
        parts = parts[:-1]
    elif parts and parts[-1].endswith(".py"):
        parts[-1] = parts[-1][:-3]
    _ = src_dir
    return ".".join(parts)


def _sibling_package_files(
    repo_root: Path, changed_src_files: list[str], limit: int = 30
) -> list[Path]:
    ordered: list[Path] = []
    seen: set[Path] = set()
    pkg_dirs: list[Path] = []
    for rel in changed_src_files:
        p = (repo_root / rel).resolve()
        if p.is_file() and p.is_relative_to(repo_root) and p not in seen:
            seen.add(p)
            ordered.append(p)
            if p.parent not in pkg_dirs:
                pkg_dirs.append(p.parent)
    for d in pkg_dirs:
        if not d.is_dir():
            continue
        for py in sorted(d.glob("*.py")):
            rp = py.resolve()
            if (
                rp not in seen
                and rp.is_relative_to(repo_root)
                and not _is_test_path(rp.relative_to(repo_root).as_posix())
            ):
                seen.add(rp)
                ordered.append(rp)
            if len(ordered) >= limit:
                return ordered[:limit]
    return ordered[:limit]


def _find_import_hints(
    repo_root: Path, symbol: str, changed_src_files: list[str], src_dir: str
) -> list[str]:
    if not symbol:
        return []
    files = _sibling_package_files(repo_root, changed_src_files, limit=30)
    out: list[str] = []
    for path in files:
        if (tree := _parse_ast(path)) is None:
            continue
        defined = False
        for s in tree.body:
            if isinstance(s, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                if s.name == symbol:
                    defined = True
                    break
            elif isinstance(s, ast.Assign):
                if any(isinstance(t, ast.Name) and t.id == symbol for t in s.targets):
                    defined = True
                    break
            elif isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name):
                if s.target.id == symbol:
                    defined = True
                    break
        if defined:
            mod = _path_to_module(repo_root, path, src_dir)
            if mod:
                out.append(f"IMPORT_HINT: from {mod} import {symbol}")
                if len(out) >= 2:
                    break
    return out


def build_unreached_caller_hint(
    repo_path: Path,
    changed_src_files: list[str],
    changed_symbols: list[str],
    *,
    src_dir: str = "src",
    max_chars: int = 240,
) -> str:
    """Return compact static caller hint when diff lines had 0 runtime hits."""
    if not changed_symbols or max_chars <= 0:
        return ""
    repo_root = repo_path.resolve()
    leaf_set = {s.split(".")[-1] for s in changed_symbols if s and len(s.split(".")[-1]) >= 2}
    if not leaf_set:
        return ""
    files = _sibling_package_files(repo_root, changed_src_files, limit=30)
    found: list[str] = []
    seen: set[str] = set()

    def _scan_fn(owner_cls: str | None, fn: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        qual = f"{owner_cls}.{fn.name}" if owner_cls else fn.name
        if fn.name in leaf_set or qual in changed_symbols:
            return
        for node in ast.walk(fn):
            if not isinstance(node, ast.Call):
                continue
            callee = (
                node.func.id
                if isinstance(node.func, ast.Name)
                else (node.func.attr if isinstance(node.func, ast.Attribute) else "")
            )
            if callee in leaf_set and callee != fn.name:
                args_s = ast.unparse(fn.args)
                if len(args_s) > 48:
                    args_s = args_s[:45].rstrip() + "..."
                entry = f"{qual}({args_s}) -> {callee}"
                if entry not in seen:
                    seen.add(entry)
                    found.append(entry)
                return

    for path in files:
        if (tree := _parse_ast(path)) is None:
            continue
        for s in tree.body:
            if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _scan_fn(None, s)
            elif isinstance(s, ast.ClassDef):
                for sub in s.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        _scan_fn(s.name, sub)
            if len(found) >= 3:
                break
        if len(found) >= 3:
            break
    if not found:
        return ""
    text = f"CALLED_BY: {'; '.join(found[:3])}"
    if len(text) > max_chars:
        return text[: max(0, max_chars - 3)].rstrip() + "..."
    return text


def build_repair_context(
    repo_path: Path,
    *,
    changed_src_files: list[str],
    nodeid: str = "",
    loc: str = "",
    exc: str = "",
    msg: str = "",
    tb: str = "",
    stmt: str = "",
    src_dir: str = "src",
    max_chars: int = 480,
) -> str:
    """Return compact single-line 1-hop AST repair hint for a failed NEW baseline."""
    if max_chars <= 0:
        return ""
    repo_root = repo_path.resolve()
    text = f"{exc}: {msg}\n{loc}\n{tb}"
    cands = _source_candidates(repo_root, text, changed_src_files, src_dir)
    entries: list[str] = []

    if exc == "FixtureLookupError" or _FIXTURE_NOT_FOUND_RE.search(text):
        entries.extend(_conftest_fixtures(repo_root, nodeid or loc))
    if exc == "NameError" or "NameError" in text:
        for m in _NAME_ERROR_RE.finditer(text):
            sym = m.group(1)
            if sym == "self":
                entries.append(
                    "HINT: top-level pytest function has no 'self'; use plain 'assert' statements"
                )
            elif sym == "pytest":
                entries.append("IMPORT_HINT: import pytest")
            else:
                entries.extend(_find_import_hints(repo_root, sym, changed_src_files, src_dir))
    if "TypeError" in exc or "TypeError" in text:
        for pat in _TYPEERROR_CALL_RES:
            for m in pat.finditer(text):
                entries.extend(_find_signatures(repo_root, m.group(1), cands))
    for pat in (_IMPORT_FROM_RE, _MOD_ATTR_RE):
        for m in pat.finditer(text):
            mod = m.group(2) if pat is _IMPORT_FROM_RE else m.group(1)
            if exp := _module_exports(repo_root, mod, src_dir):
                entries.append(exp)
    if exc == "AttributeError" or "AttributeError" in text:
        already_dym = "Did you mean" in msg
        matched_src_cls = False
        for m in _CLS_ATTR_RE.finditer(text):
            if m.group(1) not in ("module", "NoneType"):
                found_cls = _class_members(
                    repo_root,
                    m.group(1),
                    cands,
                    missing_attr=m.group(2),
                    has_did_you_mean=already_dym,
                )
                if found_cls:
                    matched_src_cls = True
                    entries.extend(found_cls)
                elif not matched_src_cls:
                    entries.extend(_expected_attrs_on_param(repo_root, loc, stmt, m.group(2)))

    if not entries and stmt:
        changed_cands = [
            (repo_root / rel).resolve() for rel in changed_src_files if (repo_root / rel).is_file()
        ]
        probe_stmt = stmt
        if exc == "Failed" and stmt.lstrip().startswith("with ") and ":" in loc:
            f_part, ln_part = loc.rsplit(":", 1)
            if ln_part.isdigit():
                src_p = (repo_root / f_part).resolve()
                if src_p.is_file() and src_p.is_relative_to(repo_root):
                    try:
                        f_lines = src_p.read_text(encoding="utf-8", errors="replace").splitlines()
                        idx = int(ln_part)
                        probe_stmt = "\n".join(f_lines[idx : idx + 4])
                    except OSError:
                        pass
        for callee in _stmt_callees(probe_stmt):
            entries.extend(_find_signatures(repo_root, callee, changed_cands or cands))
            if entries:
                break

    dedup = [" ".join(e.splitlines()).strip() for e in entries if e.strip()]
    dedup = list(dict.fromkeys(dedup))
    kept: list[str] = []
    used = 0
    for item in dedup:
        sep = 2 if kept else 0
        if used + sep + len(item) <= max_chars:
            kept.append(item)
            used += sep + len(item)
        elif not kept:
            kept.append(item[: max(0, max_chars - 3)].rstrip() + "...")
            break
        else:
            break
    return "; ".join(kept)
