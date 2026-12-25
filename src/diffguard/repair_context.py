"""Pure-AST 1-hop failure repair context extractor (stdlib only, zero target imports)."""

from __future__ import annotations

import ast
import re
from pathlib import Path

_FIXTURE_NOT_FOUND_RE = re.compile(r"fixture ['\"]([^'\"]+)['\"] not found")
_TYPEERROR_CALL_RES = (
    re.compile(r"([\w.]+)\(\) got an unexpected keyword argument ['\"]([^'\"]+)['\"]"),
    re.compile(r"([\w.]+)\(\) missing \d+ required (?:positional|keyword-only) argument"),
    re.compile(r"([\w.]+)\(\) takes .* positional argument"),
    re.compile(r"([\w.]+)\(\) got multiple values for argument"),
)
_IMPORT_FROM_RE = re.compile(r"cannot import name ['\"]([^'\"]+)['\"] from ['\"]([\w.]+)['\"]")
_MOD_ATTR_RE = re.compile(r"module ['\"]([\w.]+)['\"] has no attribute ['\"]([^'\"]+)['\"]")
_CLS_ATTR_RE = re.compile(r"['\"](?:type object )?([\w.]+)['\"](?: object)? has no attribute ['\"]")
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


def _fmt_sig(qualname: str, fn: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    pfx = "async def" if isinstance(fn, ast.AsyncFunctionDef) else "def"
    ret = f" -> {ast.unparse(fn.returns)}" if fn.returns is not None else ""
    return f"{pfx} {qualname}({ast.unparse(fn.args)}){ret}"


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


def _class_members(repo_root: Path, cls_name: str, candidates: list[Path]) -> list[str]:
    simple = cls_name.split(".")[-1]
    for path in candidates:
        if (tree := _parse_ast(path)) is None:
            continue
        rel = path.relative_to(repo_root).as_posix()
        for s in tree.body:
            if isinstance(s, ast.ClassDef) and s.name == simple:
                mem: list[str] = []
                for sub in s.body:
                    if isinstance(
                        sub, (ast.FunctionDef, ast.AsyncFunctionDef)
                    ) and not sub.name.startswith("_"):
                        mem.append(sub.name)
                    elif isinstance(sub, ast.Assign):
                        mem.extend(
                            t.id
                            for t in sub.targets
                            if isinstance(t, ast.Name) and not t.id.startswith("_")
                        )
                    elif (
                        isinstance(sub, ast.AnnAssign)
                        and isinstance(sub.target, ast.Name)
                        and not sub.target.id.startswith("_")
                    ):
                        mem.append(sub.target.id)
                if mem:
                    return [f"METHODS({rel}::{s.name}): {', '.join(list(dict.fromkeys(mem))[:20])}"]
    return []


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
    max_chars: int = 240,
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
        for m in _CLS_ATTR_RE.finditer(text):
            if m.group(1) not in ("module", "NoneType"):
                entries.extend(_class_members(repo_root, m.group(1), cands))

    if not entries and stmt:
        changed_cands = [
            (repo_root / rel).resolve() for rel in changed_src_files if (repo_root / rel).is_file()
        ]
        for callee in _stmt_callees(stmt):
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
