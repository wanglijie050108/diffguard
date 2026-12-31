"""Opt-in Layer 2 AST Micro-Slicer (pure static, cross-platform, zero target imports)."""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import sysconfig
from pathlib import Path
from typing import Literal

_BUILTINS_SKIP = frozenset(
    {
        "str",
        "int",
        "float",
        "bool",
        "list",
        "dict",
        "set",
        "tuple",
        "len",
        "isinstance",
        "getattr",
        "setattr",
        "range",
        "min",
        "max",
        "sum",
        "any",
        "all",
        "print",
        "join",
        "format",
        "append",
        "extend",
        "update",
        "get",
        "pop",
        "add",
        "values",
        "keys",
        "items",
        "copy",
        "super",
    }
)


def _git_show(repo: Path, ref: str, rel_path: str) -> str | None:
    r = subprocess.run(
        ["git", "show", f"{ref}:{rel_path}"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    return r.stdout if r.returncode == 0 else None


def _added_lines(
    repo: Path, base_ref: str, target_ref: str | None, src_files: list[str]
) -> dict[str, set[int]]:
    args = ["diff", "-U0", base_ref]
    if target_ref is not None:
        args.append(target_ref)
    args.extend(["--", *src_files])
    r = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    out: dict[str, set[int]] = {}
    cur: str | None = None
    for line in r.stdout.splitlines():
        if line.startswith("+++ b/"):
            cur = line[6:].strip()
            out.setdefault(cur, set())
        elif line.startswith("@@ ") and cur is not None:
            m = re.search(r"\+(\d+)(?:,(\d+))?", line)
            if m:
                st = int(m.group(1))
                cnt = int(m.group(2)) if m.group(2) is not None else 1
                if cnt > 0:
                    out[cur].update(range(st, st + cnt))
    return out


def _first_doc_sentence(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    doc = ast.get_docstring(node) or ""
    if not doc:
        return ""
    first = " ".join(doc.strip().splitlines()[:2]).strip()
    if "." in first:
        first = first.split(".", 1)[0] + "."
    return first[:90]


def _format_sig(node: ast.FunctionDef | ast.AsyncFunctionDef, cls_name: str | None = None) -> str:
    prefix = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
    qual = f"{cls_name}.{node.name}" if cls_name else node.name
    args_s = ast.unparse(node.args)
    ret_s = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    doc = _first_doc_sentence(node)
    return f"{prefix}{qual}({args_s}){ret_s}:" + (f"  # {doc}" if doc else "")


def _slice_function(
    src_text: str,
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    changed_lns: set[int],
) -> str:
    lines = src_text.splitlines()
    start_ln = min((d.lineno for d in node.decorator_list), default=node.lineno)
    end_ln = int(node.end_lineno or node.lineno)
    if end_ln - start_ln + 1 <= 60:
        return "\n".join(lines[start_ln - 1 : end_ln])

    hdr_end = max(start_ln, node.body[0].lineno - 1)
    keep: set[int] = set(range(start_ln, min(end_ln, hdr_end + 1) + 1))
    chg_text = "\n".join(lines[ln - 1] for ln in sorted(changed_lns) if start_ln <= ln <= end_ln)
    used_names = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", chg_text))
    for ln in changed_lns:
        if start_ln <= ln <= end_ln:
            keep.update(range(max(start_ln, ln - 8), min(end_ln, ln + 8) + 1))
    for stmt in node.body:
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.lineno <= end_ln:
            tgts = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            names = {sub.id for t in tgts for sub in ast.walk(t) if isinstance(sub, ast.Name)}
            if names & used_names:
                keep.update(
                    range(stmt.lineno, min(end_ln, int(stmt.end_lineno or stmt.lineno)) + 1)
                )

    out: list[str] = []
    prev = start_ln - 1
    for ln in sorted(keep):
        if ln > prev + 1:
            out.append("    # ...")
        out.append(lines[ln - 1])
        prev = ln
    return "\n".join(out)


def _site_packages_candidates(venv_root: Path) -> list[Path]:
    cands: list[Path] = [venv_root / "Lib" / "site-packages"]
    for lib_name in ("lib", "lib64"):
        lib_dir = venv_root / lib_name
        if lib_dir.is_dir():
            cands.extend(sorted(lib_dir.glob("python*/site-packages"), reverse=True))
    cands.append(venv_root / "site-packages")
    return cands


def find_site_packages_dir(
    target_python: Path | str | None = None,
    *,
    repo_path: Path | None = None,
) -> Path | None:
    """Locate target virtualenv's site-packages on Windows/Linux/macOS without imports.

    Uses `os.path.abspath` (never `.resolve()`) on `target_python` so symlinked
    `.venv/bin/python` binaries on Linux/macOS still map to `.venv/lib/python*/site-packages`.
    """
    venv_roots: list[Path] = []
    target_abs: str | None = None
    if target_python is not None and str(target_python).strip():
        target_abs = os.path.abspath(str(target_python))
        venv_roots.append(Path(target_abs).parent.parent)
    if repo_path is not None:
        rp = repo_path.resolve()
        venv_roots.extend([rp / ".venv", rp / "venv"])
    active_venv = os.environ.get("VIRTUAL_ENV", "").strip()
    if active_venv:
        venv_roots.append(Path(os.path.abspath(active_venv)))

    seen: set[str] = set()
    for vr in venv_roots:
        key = os.path.normcase(os.path.abspath(str(vr)))
        if key in seen:
            continue
        seen.add(key)
        for cand in _site_packages_candidates(vr):
            if cand.is_dir():
                return cand

    if target_abs is None or os.path.normcase(target_abs) == os.path.normcase(
        os.path.abspath(sys.executable)
    ):
        purelib = sysconfig.get_paths().get("purelib")
        if purelib and Path(purelib).is_dir():
            return Path(purelib)
    return None


def static_site_packages_1hop_lookup(
    site_packages: Path,
    callee_names: list[str],
    *,
    package_hints: tuple[str, ...] = ("click", "rich", "packaging"),
    max_sigs: int = 4,
    max_depth: int = 3,
    max_files_per_pkg: int = 80,
) -> list[str]:
    """Pure-static AST lookup in target virtualenv site-packages (ZERO imports!)."""
    remaining = set(callee_names)
    found: list[str] = []
    if not remaining or not site_packages.is_dir():
        return found

    skip_dirs = frozenset({"__pycache__", "tests", "test", "testing"})
    for pkg in package_hints:
        pkg_dir = site_packages / pkg
        if not pkg_dir.is_dir():
            continue
        candidates: list[tuple[int, str, Path]] = []
        for cur_root, dirnames, filenames in os.walk(pkg_dir):
            cur_path = Path(cur_root)
            rel_parts = cur_path.relative_to(pkg_dir).parts
            depth = len(rel_parts)
            if depth >= max_depth:
                dirnames[:] = []
            else:
                dirnames[:] = sorted(
                    d for d in dirnames if d not in skip_dirs and not d.startswith(".")
                )
            for fname in filenames:
                if fname.endswith(".py"):
                    fp = cur_path / fname
                    rel_posix = fp.relative_to(pkg_dir).as_posix()
                    candidates.append((depth, rel_posix, fp))
        candidates.sort(key=lambda item: (item[0], item[1]))
        for _depth, _rel_posix, py_file in candidates[:max_files_per_pkg]:
            if not remaining or len(found) >= max_sigs:
                return found
            try:
                text = py_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if not any(name in text for name in remaining):
                continue
            try:
                tree = ast.parse(text, filename=str(py_file))
            except SyntaxError:
                continue
            mod_tag = ".".join((pkg, *py_file.relative_to(pkg_dir).with_suffix("").parts))
            for node in tree.body:
                if isinstance(node, ast.ClassDef):
                    for sub in node.body:
                        if (
                            isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef))
                            and sub.name in remaining
                        ):
                            found.append(f"# [ext-ast:{mod_tag}] {_format_sig(sub, node.name)}")
                            remaining.discard(sub.name)
                            if len(found) >= max_sigs:
                                return found
                elif (
                    isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name in remaining
                ):
                    found.append(f"# [ext-ast:{mod_tag}] {_format_sig(node)}")
                    remaining.discard(node.name)
                    if len(found) >= max_sigs:
                        return found
    return found


def _detect_test_style(tree: ast.Module) -> Literal["pytest", "unittest", "mixed"]:
    """Classify a test module as top-level pytest, unittest.TestCase, or mixed."""
    has_top = any(
        isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)) and s.name.startswith("test_")
        for s in tree.body
    )
    has_ut = False
    for stmt in tree.body:
        if not isinstance(stmt, ast.ClassDef):
            continue
        fns = [
            s
            for s in stmt.body
            if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)) and s.name.startswith("test_")
        ]
        if not fns:
            continue
        if any(k in ast.unparse(b) for b in stmt.bases for k in ("TestCase", "TestMixin")) or any(
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and isinstance(n.func.value, ast.Name)
            and n.func.value.id == "self"
            and n.func.attr.startswith("assert")
            for fn in fns
            for n in ast.walk(fn)
        ):
            has_ut = True
            break
    return "mixed" if (has_ut and has_top) else ("unittest" if has_ut else "pytest")


def _contains_orphan_self(code: str) -> bool:
    """Return True if snippet references `self` outside an enclosing class body."""
    if "self" not in code:
        return False
    try:
        tree = ast.parse(code)
    except SyntaxError:
        try:
            tree = ast.parse(
                "\n".join(ln[4:] if ln.startswith("    ") else ln for ln in code.splitlines())
            )
        except SyntaxError:
            return bool(re.search(r"\bself\.", code))

    def _walk(node: ast.AST) -> bool:
        if isinstance(node, ast.ClassDef):
            return False
        if isinstance(node, ast.Name) and node.id == "self":
            return True
        return any(_walk(child) for child in ast.iter_child_nodes(node))

    return _walk(tree)


def _target_packages_from_src_files(src_files: list[str]) -> tuple[str, ...]:
    pkgs = (
        (ps[1] if ps[0] == "src" and len(ps) > 1 else ps[0]).removesuffix(".py")
        for sf in src_files
        if (ps := [p for p in sf.replace("\\", "/").split("/") if p])
    )
    return tuple(dict.fromkeys(p for p in pkgs if p))


def _is_priority_import(stmt: ast.Import | ast.ImportFrom, target_pkgs: set[str]) -> bool:
    keep = target_pkgs | {"pytest", "unittest"}
    if isinstance(stmt, ast.Import):
        return any(a.name.split(".", 1)[0] in keep for a in stmt.names)
    return stmt.level > 0 or bool(stmt.module and stmt.module.split(".", 1)[0] in keep)


def _is_pytest_fixture(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in fn.decorator_list:
        tgt = dec.func if isinstance(dec, ast.Call) else dec
        if (isinstance(tgt, ast.Name) and tgt.id == "fixture") or (
            isinstance(tgt, ast.Attribute) and tgt.attr == "fixture"
        ):
            return True
    return False


def _extract_test_helpers_and_header(
    tf_src: str,
    changed_syms: set[str],
    *,
    target_packages: tuple[str, ...] = (),
    max_header_chars: int = 750,
    max_helper_lines: int = 25,
) -> tuple[str, str, Literal["pytest", "unittest", "mixed"]]:
    """Extract prioritized imports/globals + safe fixtures/helpers + top-level skeleton."""
    tree = ast.parse(tf_src)
    style = _detect_test_style(tree)
    lines = tf_src.splitlines()
    priority_imports: list[str] = []
    other_imports: list[str] = []
    top_assigns: list[str] = []
    fixtures: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    helpers: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    helper_calls: dict[str, int] = {}
    fixture_refs: dict[str, int] = {}
    target_pkgs = set(target_packages)

    for stmt in tree.body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            seg = "\n".join(lines[stmt.lineno - 1 : int(stmt.end_lineno or stmt.lineno)])
            if "TYPE_CHECKING" not in seg:
                if _is_priority_import(stmt, target_pkgs):
                    priority_imports.append(seg)
                else:
                    other_imports.append(seg)
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.lineno <= 120:
            end_l = int(stmt.end_lineno or stmt.lineno)
            seg = "\n".join(lines[stmt.lineno - 1 : end_l])
            if end_l - stmt.lineno <= 4 and (
                any(k in seg for k in ("runner", "CliRunner", "app", "Typer", "Console"))
                or len(seg) <= 80
            ):
                if len(top_assigns) < 12:
                    top_assigns.append(seg)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and not stmt.name.startswith(
            "test_"
        ):
            if _is_pytest_fixture(stmt):
                fixtures[stmt.name] = stmt
            else:
                helpers[stmt.name] = stmt

    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in helpers
        ):
            helper_calls[node.func.id] = helper_calls.get(node.func.id, 0) + 1

    if fixtures:
        for stmt in tree.body:
            fn_nodes: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn_nodes.append(stmt)
            elif isinstance(stmt, ast.ClassDef):
                fn_nodes.extend(
                    sub
                    for sub in stmt.body
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef))
                )
            for fn_n in fn_nodes:
                for arg in (*fn_n.args.posonlyargs, *fn_n.args.args, *fn_n.args.kwonlyargs):
                    if arg.arg in fixtures:
                        fixture_refs[arg.arg] = fixture_refs.get(arg.arg, 0) + 1

    sym_leaves = {s.split(".")[-1].lower() for s in changed_syms if len(s.split(".")[-1]) >= 3}

    def _pack_snippets(
        ranked: list[ast.FunctionDef | ast.AsyncFunctionDef],
    ) -> list[str]:
        snippets: list[str] = []
        for fn in ranked:
            start_l = min((d.lineno for d in fn.decorator_list), default=fn.lineno)
            end_l = int(fn.end_lineno or fn.lineno)
            body_end = min(end_l, start_l + max_helper_lines - 1)
            snippet = "\n".join(lines[start_l - 1 : body_end])
            if _contains_orphan_self(snippet):
                continue
            if body_end < end_l:
                snippet += "\n    # ..."
            snippets.append(snippet)
            if len(snippets) >= 2:
                break
        return snippets

    ranked_fixtures = sorted(
        fixtures.values(),
        key=lambda fn: (
            -sum(5 for leaf in sym_leaves if leaf in fn.name.lower()),
            -fixture_refs.get(fn.name, 0),
            fn.lineno,
        ),
    )
    ranked_helpers = sorted(
        helpers.values(),
        key=lambda fn: (
            -sum(5 for leaf in sym_leaves if leaf in fn.name.lower()),
            -helper_calls.get(fn.name, 0),
            fn.lineno,
        ),
    )
    fixture_snippets = _pack_snippets(ranked_fixtures)
    helper_snippets = _pack_snippets(ranked_helpers)

    # Pack priority imports first so target-package imports never get truncated out
    packed_parts: list[str] = []
    used = 0
    for seg in (*priority_imports, *other_imports, *top_assigns):
        sep = 1 if packed_parts else 0
        if used + sep + len(seg) <= max_header_chars:
            packed_parts.append(seg)
            used += sep + len(seg)
        elif not packed_parts:
            packed_parts.append(seg[:max_header_chars] + "\n# ...")
            break
    header = "\n".join(packed_parts)
    if len(packed_parts) < len(priority_imports) + len(other_imports) + len(top_assigns):
        header += "\n# ..."
    if fixture_snippets:
        header = (
            header
            + "\n\n# Fixtures (inject as test parameters, do NOT call directly):\n"
            + "\n\n".join(fixture_snippets)
        ).strip()
    if helper_snippets:
        header = (header + "\n\n# Helpers:\n" + "\n\n".join(helper_snippets)).strip()

    best_score = -1
    best_code = ""
    # Only consider top-level test functions so unittest.TestCase methods are never orphaned
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
            "test_"
        ):
            start_l = min((d.lineno for d in node.decorator_list), default=node.lineno)
            end_l = int(node.end_lineno or node.lineno)
            if end_l - start_l + 1 > 35:
                continue
            raw = "\n".join(lines[start_l - 1 : end_l])
            if _contains_orphan_self(raw):
                continue
            score = sum(3 for leaf in sym_leaves if leaf in raw.lower())
            if "runner.invoke" in raw or "CliRunner" in raw:
                score += 1
            if score > best_score:
                best_score = score
                kept: list[str] = []
                paren_depth = 0
                skip_block_indent: int | None = None
                for ln in lines[start_l - 1 : end_l]:
                    st = ln.strip()
                    cur_indent = len(ln) - len(ln.lstrip())
                    if paren_depth > 0:
                        paren_depth = max(0, paren_depth + st.count("(") - st.count(")"))
                        continue
                    if skip_block_indent is not None:
                        if not st or cur_indent > skip_block_indent:
                            continue
                        skip_block_indent = None
                    if st.startswith(("assert ", "with pytest.raises")):
                        indent = ln[:cur_indent]
                        kept.append(f"{indent}# TODO: assert new diff behavior")
                        paren_depth = max(0, st.count("(") - st.count(")"))
                        if st.startswith("with pytest.raises"):
                            skip_block_indent = cur_indent
                        continue
                    kept.append(ln)
                cand_code = "\n".join(kept)
                try:
                    ast.parse(cand_code)
                except SyntaxError:
                    todo_indent = next(
                        (
                            k[: len(k) - len(k.lstrip())]
                            for k in kept
                            if k.lstrip().startswith("# TODO:")
                        ),
                        "    ",
                    )
                    cand_code = "\n".join([*kept, f"{todo_indent}pass"])
                if not _contains_orphan_self(cand_code):
                    best_code = cand_code
    if len(best_code) > 550:
        best_code = best_code[:550] + "\n    # ..."
    if not best_code and style == "unittest":
        best_code = (
            "# Target test file uses unittest.TestCase; write standalone top-level "
            "def test_*() pytest functions using plain `assert` (do NOT reference `self`)."
        )
    return header, best_code, style


def build_micro_slice(
    repo_path: Path,
    src_files: list[str],
    target_test_file: str,
    *,
    base_ref: str = "HEAD",
    target_ref: str | None = None,
    test_ref: str | None = None,
    target_python: Path | str | None = None,
    site_packages: Path | None = None,
) -> dict[str, object]:
    """Build compact AST micro-slice with ClassName headers, helpers, and static ext 1-hop."""
    resolved = repo_path.resolve()
    added_map = _added_lines(resolved, base_ref, target_ref, src_files) if src_files else {}
    fn_slices: list[str] = []
    changed_syms: set[str] = set()
    repo_sigs: list[str] = []
    callee_names: set[str] = set()
    found_sigs: set[str] = set()
    imported_pkgs: list[str] = []
    pkg_cache: dict[str, ast.Module | None] = {}

    for sf in src_files:
        src_txt = (
            _git_show(resolved, target_ref, sf)
            if target_ref is not None
            else (
                (resolved / sf).read_text(encoding="utf-8", errors="replace")
                if (resolved / sf).is_file()
                else None
            )
        )
        if not src_txt:
            continue
        ch_lns = added_map.get(sf, set()) or set(range(1, len(src_txt.splitlines()) + 1))
        try:
            tree = ast.parse(src_txt, filename=sf)
        except SyntaxError:
            continue
        for stmt in tree.body:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    top_p = alias.name.split(".", 1)[0]
                    if top_p and top_p not in imported_pkgs:
                        imported_pkgs.append(top_p)
            elif isinstance(stmt, ast.ImportFrom) and stmt.module and stmt.level == 0:
                top_p = stmt.module.split(".", 1)[0]
                if top_p and top_p not in imported_pkgs:
                    imported_pkgs.append(top_p)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if any(stmt.lineno <= ln <= int(stmt.end_lineno or stmt.lineno) for ln in ch_lns):
                    changed_syms.add(stmt.name)
                    fn_slices.append(
                        f"# {sf}::{stmt.name}\n" + _slice_function(src_txt, stmt, ch_lns)
                    )
            elif isinstance(stmt, ast.ClassDef):
                for sub in stmt.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if any(
                            sub.lineno <= ln <= int(sub.end_lineno or sub.lineno) for ln in ch_lns
                        ):
                            changed_syms.add(f"{stmt.name}.{sub.name}")
                            fn_slices.append(
                                f"# {sf}::{stmt.name}.{sub.name}\n"
                                + _slice_function(src_txt, sub, ch_lns)
                            )

        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node, "lineno", 0) in ch_lns:
                if isinstance(node.func, ast.Name):
                    callee_names.add(node.func.id)
                elif isinstance(node.func, ast.Attribute):
                    callee_names.add(node.func.attr)

        target_callees = sorted(callee_names - _BUILTINS_SKIP)

        def _scan(mt: ast.Module, tag: str) -> None:
            for n in mt.body:
                if isinstance(n, ast.ClassDef):
                    for sub in n.body:
                        if (
                            isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef))
                            and sub.name in target_callees
                            and sub.name not in found_sigs
                        ):
                            found_sigs.add(sub.name)
                            repo_sigs.append(f"# {tag}: {_format_sig(sub, n.name)}")
                elif (
                    isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and n.name in target_callees
                    and n.name not in found_sigs
                ):
                    found_sigs.add(n.name)
                    repo_sigs.append(f"# {tag}: {_format_sig(n)}")

        _scan(tree, Path(sf).name)
        for stmt in tree.body:
            if isinstance(stmt, ast.ImportFrom):
                cands: list[str] = []
                if stmt.level >= 1:
                    cur_dir = (resolved / sf).resolve().parent
                    valid_base = cur_dir.is_relative_to(resolved)
                    if valid_base:
                        for _ in range(stmt.level - 1):
                            parent_dir = cur_dir.parent
                            if parent_dir == cur_dir or not parent_dir.is_relative_to(resolved):
                                valid_base = False
                                break
                            cur_dir = parent_dir
                    if valid_base:
                        rel_base = cur_dir.relative_to(resolved)
                        if stmt.module:
                            mod_rel = stmt.module.replace(".", "/")
                            cands.append((rel_base / f"{mod_rel}.py").as_posix())
                            cands.append((rel_base / mod_rel / "__init__.py").as_posix())
                        else:
                            for alias in stmt.names:
                                if alias.name and alias.name != "*":
                                    cands.append((rel_base / f"{alias.name}.py").as_posix())
                                    cands.append((rel_base / alias.name / "__init__.py").as_posix())
                elif stmt.module:
                    mp = "/".join(stmt.module.split(".")) + ".py"
                    cands.extend([mp, f"src/{mp}"])
                for c in cands:
                    if c not in pkg_cache:
                        disk_path = (resolved / c).resolve()
                        txt = (
                            _git_show(resolved, target_ref, c)
                            if target_ref is not None
                            else (
                                disk_path.read_text(encoding="utf-8", errors="replace")
                                if disk_path.is_relative_to(resolved) and disk_path.is_file()
                                else None
                            )
                        )
                        try:
                            pkg_cache[c] = ast.parse(txt) if txt else None
                        except SyntaxError:
                            pkg_cache[c] = None
                    mt = pkg_cache[c]
                    if mt is not None:
                        _scan(mt, Path(c).name)

    missing_callees = sorted((callee_names - _BUILTINS_SKIP) - found_sigs)
    eff_sp = site_packages or find_site_packages_dir(target_python, repo_path=resolved)
    hints = tuple(dict.fromkeys([*imported_pkgs, "click", "rich", "packaging"]))
    ext_sigs = (
        static_site_packages_1hop_lookup(eff_sp, missing_callees, package_hints=hints)
        if eff_sp is not None and missing_callees
        else []
    )

    tf_src = (
        _git_show(resolved, test_ref, target_test_file)
        if test_ref is not None
        else (
            (resolved / target_test_file).read_text(encoding="utf-8", errors="replace")
            if (resolved / target_test_file).is_file()
            else ""
        )
    ) or ""
    target_pkgs = _target_packages_from_src_files(src_files)
    header, skeleton, test_style = (
        _extract_test_helpers_and_header(tf_src, changed_syms, target_packages=target_pkgs)
        if tf_src
        else ("", "", "pytest")
    )
    sections = [
        "\n\n".join(fn_slices),
        "\n".join(repo_sigs[:6]),
        "\n".join(ext_sigs[:4]),
        f"# Test header ({target_test_file}):\n{header}" if header else "",
        f"# Skeleton:\n{skeleton}" if skeleton else "",
    ]
    text = "\n\n".join(s for s in sections if s)
    return {
        "text": text,
        "chars": len(text),
        "changed_symbols": sorted(changed_syms),
        "repo_sigs": repo_sigs[:6],
        "ext_sigs": ext_sigs[:4],
        "test_style": test_style,
    }
