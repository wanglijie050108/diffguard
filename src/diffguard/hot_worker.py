"""Persistent hot pytest worker with neutral standby, --tb=no, and cold_once shadow mode."""

from __future__ import annotations

import ast
import contextlib
import copy
import hashlib
import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import io
import json
import linecache
import os
import re
import sys
import time
import traceback
import types
from pathlib import Path
from typing import Any

import pytest

_MISSING = object()
_ATTR_ERR_RE = re.compile(r"has no attribute '([^']+)'")
_NAME_ERR_RE = re.compile(r"name '([^']+)' is not defined")
_KW_ERR_RE = re.compile(r"unexpected keyword argument '([^']+)'")
_POS_ERR_RE = re.compile(r"(takes .+ positional argument|missing \d+ required)")
_MOD_ERR_RE = re.compile(r"No module named '([^']+)'")
_IMP_ERR_RE = re.compile(r"cannot import name '([^']+)'")
_COL_ERR_LOC_RE = re.compile(r"([^\s:]+\.py):(\d+)")
_INTERNAL_MARKERS = ("pluggy", "_pytest")


def _norm(p: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(p)))


def _rel_display(filename: str, repo_root: Path | None) -> str:
    if repo_root is not None:
        try:
            rp = Path(filename).resolve()
            if rp.is_relative_to(repo_root):
                return rp.relative_to(repo_root).as_posix()
        except OSError:
            pass
    return Path(filename).name


def _one_line(text: str, limit: int = 200) -> str:
    collapsed = " ".join(text.splitlines()[:2]).strip()
    if len(collapsed) > limit:
        return collapsed[: limit - 3].rstrip() + "..."
    return collapsed


def _extract_exc_details(
    excinfo: pytest.ExceptionInfo[BaseException], repo_root: Path | None
) -> dict[str, str]:
    frames = [
        fr
        for fr in traceback.extract_tb(excinfo.tb)
        if not any(m in fr.filename.replace("\\", "/") for m in _INTERNAL_MARKERS)
    ]
    loc = ""
    stmt = ""
    if frames:
        last = frames[-1]
        loc = f"{_rel_display(last.filename, repo_root)}:{last.lineno}"
        stmt = (last.line or "").strip()[:140]
    tail = frames[-4:]
    tb_parts = [f"{_rel_display(fr.filename, repo_root)}:{fr.lineno} in {fr.name}" for fr in tail]
    tb = " -> ".join(tb_parts)
    msg = _one_line(str(excinfo.value), 200)
    return {"loc": loc, "stmt": stmt, "tb": tb, "msg": msg}


def _parse_collection_error(report: pytest.CollectReport) -> dict[str, str]:
    raw = str(report.longrepr)
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    loc = report.nodeid
    m_loc = _COL_ERR_LOC_RE.search(raw)
    if m_loc:
        loc = f"{m_loc.group(1).replace(chr(92), '/')}:{m_loc.group(2)}"
    exc_name = "CollectionError"
    msg = lines[-1] if lines else "collection failed"
    for ln in reversed(lines):
        if ln.startswith("E "):
            body = ln[2:].strip()
            if ":" in body:
                head, tail = body.split(":", 1)
                exc_name = head.strip()
                msg = tail.strip()
            else:
                msg = body
            break
    return {
        "nodeid": report.nodeid,
        "loc": loc,
        "exc": exc_name,
        "msg": _one_line(msg, 200),
        "tb": _one_line(" | ".join(lines[-3:]), 180),
    }


class _FastReportPlugin:
    def __init__(self, repo_root: Path | None = None) -> None:
        self.repo_root = repo_root
        self.record_tb = False
        self.outcomes: dict[str, dict[str, Any]] = {}
        self.phase_failed = False
        self.first_fail_node: str | None = None
        self.first_fail_exc: str | None = None
        self.first_fail_msg: str = ""
        self.first_fail_loc: str = ""
        self.first_fail_stmt: str = ""
        self.first_fail_tb: str = ""
        self.first_fail_phase: str | None = None
        self.collection_errors: list[str] = []
        self.first_collect_error: dict[str, str] | None = None

    def reset(self, *, record_tb: bool) -> None:
        self.record_tb = record_tb
        self.outcomes = {}
        self.phase_failed = False
        self.first_fail_node = None
        self.first_fail_exc = None
        self.first_fail_msg = ""
        self.first_fail_loc = ""
        self.first_fail_stmt = ""
        self.first_fail_tb = ""
        self.first_fail_phase = None
        self.collection_errors = []
        self.first_collect_error = None

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.outcome == "failed":
            self.collection_errors.append(str(report.longrepr)[:300])
            if self.first_collect_error is None:
                self.first_collect_error = _parse_collection_error(report)

    def pytest_runtest_makereport(self, item: pytest.Item, call: pytest.CallInfo[Any]) -> None:
        ent = self.outcomes.setdefault(item.nodeid, {})
        if call.excinfo is not None:
            typename = call.excinfo.typename
            if typename in ("Skipped", "XFailed"):
                ent[call.when] = "skipped"
                return
            ent[call.when] = "failed"
            ent[f"{call.when}_exc"] = typename
            if not self.phase_failed:
                self.phase_failed = True
                self.first_fail_node = item.nodeid
                self.first_fail_exc = typename
                self.first_fail_msg = _one_line(str(call.excinfo.value), 200)
                self.first_fail_phase = call.when
                if self.record_tb:
                    details = _extract_exc_details(call.excinfo, self.repo_root)
                    self.first_fail_loc = details["loc"]
                    self.first_fail_stmt = details["stmt"]
                    self.first_fail_tb = details["tb"]
                    self.first_fail_msg = details["msg"]
        else:
            ent[call.when] = "passed"


def _evict_modules_for_file(abs_file: str) -> None:
    target = _norm(abs_file)
    for mod_name, mod in list(sys.modules.items()):
        mf = getattr(mod, "__file__", None)
        if mf and _norm(mf) == target:
            sys.modules.pop(mod_name, None)


def _import_module_by_file(repo_root: Path, rel_path: str) -> types.ModuleType:
    norm_rel = rel_path.replace("\\", "/")
    mod_rel = norm_rel[:-3] if norm_rel.endswith(".py") else norm_rel
    parts = mod_rel.split("/")
    if parts and parts[0] == "src" and (repo_root / "src").is_dir():
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    mod_name = ".".join(parts)
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    return importlib.import_module(mod_name)


def _extract_func_node(
    source: str, cls_name: str | None, fn_name: str, filename: str
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    tree = ast.parse(source, filename=filename)
    body: list[ast.stmt] = tree.body
    if cls_name is not None:
        found = next(
            (s for s in tree.body if isinstance(s, ast.ClassDef) and s.name == cls_name),
            None,
        )
        if found is None:
            return None
        body = found.body
    return next(
        (
            s
            for s in body
            if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)) and s.name == fn_name
        ),
        None,
    )


def _unwrap_descriptor_fn(raw: Any) -> types.FunctionType | None:
    if isinstance(raw, types.FunctionType):
        return raw
    if isinstance(raw, (classmethod, staticmethod)):
        return raw.__func__ if isinstance(raw.__func__, types.FunctionType) else None
    if isinstance(raw, property):
        return raw.fget if isinstance(raw.fget, types.FunctionType) else None
    func = getattr(raw, "func", None)
    return func if isinstance(func, types.FunctionType) else None


def _rebind_class_closure(raw: Any, real_cls: type) -> None:
    fn = _unwrap_descriptor_fn(raw)
    if fn is None or not fn.__closure__:
        return
    if "__class__" in fn.__code__.co_freevars:
        idx = fn.__code__.co_freevars.index("__class__")
        fn.__closure__[idx].cell_contents = real_cls


def _compile_slice_raw(
    src_text: str,
    cls_name: str | None,
    fn_name: str,
    filename: str,
    mod_globals: dict[str, Any],
) -> Any:
    node = _extract_func_node(src_text, cls_name, fn_name, filename)
    if node is None:
        return None
    start_ln = min((d.lineno for d in node.decorator_list), default=node.lineno)
    end_ln = int(node.end_lineno or node.lineno)
    lines = src_text.splitlines(keepends=True)
    seg = "".join(lines[start_ln - 1 : end_ln])
    ns: dict[str, Any] = {}
    if cls_name is not None:
        mod_ast = ast.parse(f"class {cls_name}:\n" + seg, filename=filename)
        ast.increment_lineno(mod_ast, start_ln - 2)
        exec(compile(mod_ast, filename, "exec"), mod_globals, ns)
        return ns[cls_name].__dict__[fn_name]
    mod_ast = ast.parse(seg, filename=filename)
    ast.increment_lineno(mod_ast, start_ln - 1)
    exec(compile(mod_ast, filename, "exec"), mod_globals, ns)
    return ns[fn_name]


def _apply_tier_b(
    mod: types.ModuleType,
    items: list[dict[str, Any]],
    precompiled: dict[tuple[str | None, str], Any],
    filename: str,
    old_added_imports: list[str],
) -> list[tuple[Any, ...]]:
    undo: list[tuple[Any, ...]] = []
    for imp_stmt in old_added_imports:
        exec(compile(imp_stmt, filename, "exec"), mod.__dict__)

    for it in items:
        cls_name = it.get("cls")
        attr_name = str(it["name"])
        action = str(it.get("action", "set"))
        owner: Any = getattr(mod, cls_name) if cls_name else mod
        live_obj = owner.__dict__.get(attr_name, _MISSING)

        if cls_name is None:
            if action == "del":
                if isinstance(live_obj, types.FunctionType) and not live_obj.__code__.co_freevars:
                    ns_s: dict[str, Any] = {}
                    exec(
                        f"def _absent(*a, **k):\n"
                        f"    raise NameError(\"name '{attr_name}' is not defined\")\n",
                        {},
                        ns_s,
                    )
                    undo.append(
                        (
                            "fn_inplace",
                            live_obj,
                            (live_obj.__code__, live_obj.__defaults__, live_obj.__kwdefaults__),
                        )
                    )
                    live_obj.__code__ = ns_s["_absent"].__code__
                    live_obj.__defaults__ = None
                    live_obj.__kwdefaults__ = None
                undo.append(("attr", owner, attr_name, live_obj))
                if attr_name in owner.__dict__:
                    delattr(owner, attr_name)
                continue
            target_fn = precompiled.get((None, attr_name))
            if (
                isinstance(live_obj, types.FunctionType)
                and isinstance(target_fn, types.FunctionType)
                and len(live_obj.__code__.co_freevars) == len(target_fn.__code__.co_freevars)
            ):
                undo.append(
                    (
                        "fn_inplace",
                        live_obj,
                        (live_obj.__code__, live_obj.__defaults__, live_obj.__kwdefaults__),
                    )
                )
                live_obj.__code__ = target_fn.__code__
                live_obj.__defaults__ = target_fn.__defaults__
                live_obj.__kwdefaults__ = target_fn.__kwdefaults__
            else:
                undo.append(("attr", owner, attr_name, live_obj))
                if target_fn is None:
                    if attr_name in owner.__dict__:
                        delattr(owner, attr_name)
                else:
                    setattr(owner, attr_name, target_fn)
            continue

        undo.append(("attr", owner, attr_name, live_obj))
        if action == "del":
            if attr_name in owner.__dict__:
                delattr(owner, attr_name)
            continue
        raw = precompiled.get((cls_name, attr_name))
        if raw is None:
            if attr_name in owner.__dict__:
                delattr(owner, attr_name)
            continue
        _rebind_class_closure(raw, owner)
        if hasattr(raw, "__set_name__"):
            raw.__set_name__(owner, attr_name)
        setattr(owner, attr_name, raw)
    return undo


def _restore_undo(undo: list[tuple[Any, ...]]) -> None:
    for entry in reversed(undo):
        if entry[0] == "fn_inplace":
            _, live_fn, (orig_code, orig_defaults, orig_kwdefaults) = entry
            live_fn.__code__ = orig_code
            live_fn.__defaults__ = orig_defaults
            live_fn.__kwdefaults__ = orig_kwdefaults
        else:
            _, owner, attr_name, prev = entry
            if prev is _MISSING:
                if attr_name in owner.__dict__:
                    delattr(owner, attr_name)
            else:
                setattr(owner, attr_name, prev)


def _generate_tier1_mutants(
    src_text: str,
    cls_name: str | None,
    fn_name: str,
    filename: str,
    changed_lines: list[int],
    max_mutants: int,
) -> list[tuple[str, int, str, str, str]]:
    if max_mutants <= 0:
        return []
    node = _extract_func_node(src_text, cls_name, fn_name, filename)
    if node is None:
        return []
    target_set = set(changed_lines)
    lines = src_text.splitlines(keepends=True)
    start_ln = min((d.lineno for d in node.decorator_list), default=node.lineno)
    end_ln = int(node.end_lineno or node.lineno)
    seg = "".join(lines[start_ln - 1 : end_ln])
    wrapped = (f"class {cls_name}:\n" + seg) if cls_name else seg
    offset = (start_ln - 2) if cls_name else (start_ln - 1)
    tree = ast.parse(wrapped, filename=filename)
    ast.increment_lineno(tree, offset)
    out: list[tuple[str, int, str, str, str]] = []

    def _follow(root: ast.AST, path: list[tuple[str, int | None]]) -> Any:
        cur: Any = root
        for fn, idx in path:
            cur = getattr(cur, fn)
            if idx is not None:
                cur = cur[idx]
        return cur

    def _add(mt: ast.AST, ln: int, op: str, orig_s: str, mut_s: str) -> None:
        if len(out) < max_mutants:
            out.append((ast.unparse(mt), ln, op, orig_s, mut_s))

    def _walk(n: ast.AST, path: list[tuple[str, int | None]]) -> None:
        if len(out) >= max_mutants:
            return
        ln = getattr(n, "lineno", None)
        if isinstance(ln, int) and ln in target_set:
            if isinstance(n, ast.Compare) and len(n.ops) == 1:
                op = n.ops[0]
                swap_map: list[tuple[type[ast.cmpop], ast.cmpop, str]] = [
                    (ast.Gt, ast.GtE(), "GtToGtE"),
                    (ast.GtE, ast.Gt(), "GtEToGt"),
                    (ast.Lt, ast.LtE(), "LtToLtE"),
                    (ast.LtE, ast.Lt(), "LtEToLt"),
                    (ast.Eq, ast.NotEq(), "EqToNotEq"),
                    (ast.NotEq, ast.Eq(), "NotEqToEq"),
                    (ast.IsNot, ast.Is(), "IsNotToIs"),
                    (ast.Is, ast.IsNot(), "IsToIsNot"),
                ]
                for cls_t, repl_op, tag in swap_map:
                    if isinstance(op, cls_t):
                        mt = copy.deepcopy(tree)
                        tgt = _follow(mt, path)
                        orig_s = ast.unparse(n)
                        tgt.ops[0] = repl_op
                        _add(mt, ln, f"Compare_{tag}", orig_s, ast.unparse(tgt))
                        break
            elif isinstance(n, ast.BoolOp) and isinstance(n.op, (ast.And, ast.Or)):
                mt = copy.deepcopy(tree)
                tgt = _follow(mt, path)
                tgt.op = ast.Or() if isinstance(n.op, ast.And) else ast.And()
                tag = "AndToOr" if isinstance(n.op, ast.And) else "OrToAnd"
                _add(mt, ln, f"BoolOp_{tag}", ast.unparse(n), ast.unparse(tgt))
            elif isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not):
                mt = copy.deepcopy(tree)
                parent = _follow(mt, path[:-1])
                fn_k, idx = path[-1]
                repl = copy.deepcopy(n.operand)
                if idx is None:
                    setattr(parent, fn_k, repl)
                else:
                    getattr(parent, fn_k)[idx] = repl
                _add(mt, ln, "UnaryNotDrop", ast.unparse(n), ast.unparse(repl))
            elif (
                isinstance(n, ast.Return)
                and n.value is not None
                and not (isinstance(n.value, ast.Constant) and n.value.value is None)
            ):
                mt = copy.deepcopy(tree)
                tgt = _follow(mt, path)
                tgt.value = ast.Constant(value=None)
                _add(mt, ln, "ReturnNone", ast.unparse(n), ast.unparse(tgt))
            elif isinstance(n, ast.If):
                mt = copy.deepcopy(tree)
                tgt = _follow(mt, path)
                orig_s = ast.unparse(n.test)
                tgt.test = ast.Constant(value=True)
                _add(mt, ln, "BranchToTrue", orig_s, "True")

        for field_name, val in ast.iter_fields(n):
            if isinstance(val, list):
                for i, item in enumerate(val):
                    if isinstance(item, ast.AST):
                        _walk(item, [*path, (field_name, i)])
            elif isinstance(val, ast.AST):
                _walk(val, [*path, (field_name, None)])

    _walk(tree, [])
    return out


def _test_has_assertion(test_text: str, fn_name: str) -> tuple[bool, int]:
    try:
        tree = ast.parse(test_text)
    except SyntaxError:
        return True, 0
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == fn_name:
            cnt = 0
            for sub in ast.walk(node):
                if isinstance(sub, ast.Assert):
                    cnt += 1
                elif isinstance(sub, ast.Call):
                    fn = sub.func
                    name = (
                        fn.id
                        if isinstance(fn, ast.Name)
                        else (fn.attr if isinstance(fn, ast.Attribute) else "")
                    )
                    if name in ("raises", "warns", "fail") or name.startswith("assert"):
                        cnt += 1
            return cnt > 0, cnt
    return False, 0


def _is_absent_symbol_or_sig_error(
    exc_type: str | None,
    exc_msg: str,
    added_symbols: set[str],
    added_params: set[str],
    added_modules: set[str] | None = None,
) -> tuple[bool, str]:
    if not exc_type:
        return False, ""
    if exc_type == "ModuleNotFoundError" and added_modules:
        m = _MOD_ERR_RE.search(exc_msg)
        if m:
            mod_name = m.group(1)
            leaf = mod_name.rsplit(".", 1)[-1]
            top = mod_name.split(".", 1)[0]
            if mod_name in added_modules or leaf in added_modules or top in added_modules:
                return True, f"ModuleNotFoundError missing added module `{mod_name}` on HEAD"
    if exc_type == "ImportError":
        m = _IMP_ERR_RE.search(exc_msg)
        if m and m.group(1) in added_symbols:
            return True, f"ImportError missing added symbol `{m.group(1)}` on HEAD"
    if exc_type == "AttributeError":
        m = _ATTR_ERR_RE.search(exc_msg)
        if m and m.group(1) in added_symbols:
            return True, f"AttributeError missing added symbol `{m.group(1)}` on HEAD"
    if exc_type == "NameError":
        m = _NAME_ERR_RE.search(exc_msg)
        if m and m.group(1) in added_symbols:
            return True, f"NameError missing added symbol `{m.group(1)}` on HEAD"
    if exc_type == "TypeError":
        m = _KW_ERR_RE.search(exc_msg)
        if m and m.group(1) in added_params:
            return True, f"TypeError unexpected added kwarg `{m.group(1)}` on HEAD"
        if _POS_ERR_RE.search(exc_msg) and added_params:
            return True, f"TypeError signature mismatch on HEAD: {exc_msg[:80]}"
    return False, ""


class _ShadowMetaPathFinder(importlib.abc.MetaPathFinder):
    """Force imports of shadowed modules from `shadow_dirs` regardless of `sys.path` order.

    Defeats pytest's `prepend` import mode (which inserts `rootdir` at `sys.path[0]` inside
    `perform_collect`), `''` cwd entries, and editable `.pth` files.
    """

    def __init__(self, shadow_dirs: list[str]) -> None:
        self._roots = [Path(sd).resolve() for sd in shadow_dirs]

    def find_spec(
        self,
        fullname: str,
        path: Any = None,
        target: Any = None,
    ) -> importlib.machinery.ModuleSpec | None:
        rel_parts = fullname.split(".")
        for root in self._roots:
            pkg_init = root.joinpath(*rel_parts, "__init__.py")
            if pkg_init.is_file():
                return importlib.util.spec_from_file_location(
                    fullname,
                    pkg_init,
                    submodule_search_locations=[str(pkg_init.parent)],
                )
            mod_file = root.joinpath(*rel_parts).with_suffix(".py")
            if mod_file.is_file():
                return importlib.util.spec_from_file_location(fullname, mod_file)
        return None


def _pin_shadow_dirs(shadow_dirs: list[str]) -> None:
    if not shadow_dirs:
        return
    norm_shadows = {_norm(sd) for sd in shadow_dirs}
    sys.path[:] = [p for p in sys.path if _norm(p) not in norm_shadows]
    for sd in reversed(shadow_dirs):
        sys.path.insert(0, sd)
    if not any(isinstance(f, _ShadowMetaPathFinder) for f in sys.meta_path):
        sys.meta_path.insert(0, _ShadowMetaPathFinder(shadow_dirs))
    # Evict any pre-loaded module matching a top-level entry in shadow_dirs
    shadow_tops: set[str] = set()
    for sd in shadow_dirs:
        p = Path(sd)
        if not p.is_dir():
            continue
        for child in p.iterdir():
            if child.is_dir() and (child / "__init__.py").is_file():
                shadow_tops.add(child.name)
            elif child.is_file() and child.suffix == ".py":
                shadow_tops.add(child.stem)
    for mod_name in list(sys.modules.keys()):
        top = mod_name.split(".", 1)[0]
        if top in shadow_tops:
            mod = sys.modules.get(mod_name)
            mf = getattr(mod, "__file__", None)
            if mf is None or not any(_norm(mf).startswith(_norm(sd)) for sd in shadow_dirs):
                sys.modules.pop(mod_name, None)


def _nodeid_test_files(test_file: str, nodeids: list[str]) -> list[str]:
    files = sorted({n.split("::", 1)[0] for n in nodeids if "::" in n})
    if files:
        return files
    return [test_file] if test_file else []


class HotPytestSession:
    """Single-session pytest host using --tb=no to eliminate mutant repr overhead."""

    def __init__(
        self,
        cwd: str,
        cache_dir: str,
        preload_src: list[str],
        preload_tests: list[str],
        shadow_dirs: list[str] | None = None,
    ) -> None:
        self.cwd = Path(cwd).resolve()
        self.shadow_dirs = [str(Path(sd).resolve()) for sd in (shadow_dirs or [])]
        os.chdir(self.cwd)
        if (self.cwd / "src").is_dir():
            s = str(self.cwd / "src")
            if s not in sys.path:
                sys.path.insert(0, s)
        r = str(self.cwd)
        if r not in sys.path:
            sys.path.insert(0, r)
        _pin_shadow_dirs(self.shadow_dirs)

        args = [
            "-p",
            "no:capture",
            "-o",
            f"cache_dir={cache_dir}",
            "-W",
            "ignore::DeprecationWarning",
            "-W",
            "ignore::pytest.PytestDeprecationWarning",
            "--tb=no",
            "-q",
        ]
        if importlib.util.find_spec("pytest_cov"):
            args.append("--no-cov")
        if importlib.util.find_spec("pytest_randomly"):
            args.append("--randomly-dont-reorganize")

        buf_out, buf_err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
            self.cfg = pytest.Config.fromdictargs(
                {"override_ini": [f"cache_dir={cache_dir}"]}, args
            )
            self.cfg._do_configure()
            _pin_shadow_dirs(self.shadow_dirs)
            self.plugin = _FastReportPlugin(repo_root=self.cwd)
            self.cfg.pluginmanager.register(self.plugin, name="dg_v3_fast_report")
            self.session = pytest.Session.from_config(self.cfg)
            self.cfg.hook.pytest_sessionstart(session=self.session)
            _pin_shadow_dirs(self.shadow_dirs)

        for rel in preload_src:
            _import_module_by_file(self.cwd, rel)
        for rel in preload_tests:
            if (self.cwd / rel).is_file():
                with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
                    self.session.perform_collect([rel])

        self._compile_cache: dict[tuple[Any, ...], dict[str, Any]] = {}

    def _run_items(
        self, items: list[pytest.Item], *, short_circuit: bool, record_tb: bool
    ) -> _FastReportPlugin:
        self.plugin.reset(record_tb=record_tb)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            for idx, item in enumerate(items):
                nextitem = items[idx + 1] if idx + 1 < len(items) else None
                item.ihook.pytest_runtest_protocol(item=item, nextitem=nextitem)
                if self.plugin.phase_failed and short_circuit:
                    if nextitem is not None:
                        self.session._setupstate.teardown_exact(None)
                    break
            else:
                self.session._setupstate.teardown_exact(None)
        return self.plugin

    def _collect(self, test_files: list[str], nodeids: list[str]) -> list[pytest.Item]:
        for tf in test_files:
            abs_tf = str((self.cwd / tf).resolve())
            linecache.checkcache(abs_tf)
            _evict_modules_for_file(abs_tf)
        importlib.invalidate_caches()
        _pin_shadow_dirs(self.shadow_dirs)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            try:
                return list(self.session.perform_collect(nodeids))
            except pytest.UsageError:
                if self.plugin.collection_errors:
                    return []
                raise

    def _build_collection_error_result(self, t_collect: float, t_start: float) -> dict[str, Any]:
        ce = self.plugin.first_collect_error or {}
        return {
            "verdict": "FAIL",
            "reason": "COLLECTION_ERROR",
            "nodeid": ce.get("nodeid", ""),
            "loc": ce.get("loc", ""),
            "exc": ce.get("exc", "CollectionError"),
            "msg": ce.get("msg", "collection failed"),
            "tb": ce.get("tb", ""),
            "errors": self.plugin.collection_errors,
            "timings_ms": {
                "collect": round(t_collect, 2),
                "total": round((time.perf_counter() - t_start) * 1000.0, 2),
            },
        }

    def verify(self, req: dict[str, Any]) -> dict[str, Any]:
        t_start = time.perf_counter()
        test_file = str(req["test_file"])
        nodeids = [str(n) for n in req["nodeids"]]
        test_files = _nodeid_test_files(test_file, nodeids)
        patches: list[dict[str, Any]] = list(req["patches"])
        added_syms = {str(s) for s in (req.get("added_symbols") or ())}
        added_params = {str(p) for p in (req.get("added_params") or ())}
        added_mods = {str(m) for m in (req.get("added_modules") or ())}
        max_mutants = int(req.get("max_mutants", 3))
        refactor = bool(req.get("refactor", False))
        check_head = bool(req.get("check_head", True))

        t0 = time.perf_counter()
        items = self._collect(test_files, nodeids)
        t_collect = (time.perf_counter() - t0) * 1000.0
        if not items or self.plugin.collection_errors:
            return self._build_collection_error_result(t_collect, t_start)

        tf_texts: dict[str, str] = {}
        for tf in test_files:
            p_tf = self.cwd / tf
            if p_tf.is_file():
                tf_texts[tf] = p_tf.read_text(encoding="utf-8", errors="replace")

        has_assert = False
        assert_map: dict[str, int] = {}
        for nid in nodeids:
            tf_nid = nid.split("::", 1)[0] if "::" in nid else test_file
            fn_name = nid.split("::")[-1].split("[", 1)[0]
            key_a = f"{tf_nid}::{fn_name}"
            if key_a not in assert_map:
                ok_a, cnt = _test_has_assertion(tf_texts.get(tf_nid, ""), fn_name)
                assert_map[key_a] = cnt
                if ok_a:
                    has_assert = True

        t0 = time.perf_counter()
        swaps_a: list[tuple[types.FunctionType, types.CodeType, types.CodeType]] = []
        patches_b: list[
            tuple[
                types.ModuleType,
                str,
                list[dict[str, Any]],
                list[str],
                dict[tuple[str | None, str], Any],
            ]
        ] = []
        mutants: list[dict[str, Any]] = []
        cache_hits = 0
        eff_max_mutants = 0 if refactor else max_mutants

        for ps in patches:
            rel_src = str(ps["src_file"])
            abs_src = str((self.cwd / rel_src).resolve())
            mod = _import_module_by_file(self.cwd, rel_src)
            old_src = str(ps["old_src"])
            new_src = str(ps["new_src"])
            n_sha = hashlib.sha256(new_src.encode("utf-8")).hexdigest()[:16]
            o_sha = hashlib.sha256(old_src.encode("utf-8")).hexdigest()[:16]
            budget = max(0, eff_max_mutants - len(mutants))
            key = (rel_src, ps["tier"], n_sha, o_sha, budget, tuple(ps.get("changed_lines") or ()))
            cached = self._compile_cache.get(key)
            if cached is not None:
                cache_hits += 1
                swaps_a.extend(cached["swaps_a"])
                patches_b.extend(cached["patches_b"])
                mutants.extend(cached["mutants"])
                continue

            la: list[tuple[types.FunctionType, types.CodeType, types.CodeType]] = []
            lb: list[
                tuple[
                    types.ModuleType,
                    str,
                    list[dict[str, Any]],
                    list[str],
                    dict[tuple[str | None, str], Any],
                ]
            ] = []
            lm: list[dict[str, Any]] = []

            if ps["tier"] == "A":
                for fs in ps.get("funcs") or ():
                    cn, fn = fs.get("cls"), str(fs["name"])
                    old_raw = _compile_slice_raw(old_src, cn, fn, abs_src, mod.__dict__)
                    old_fn = _unwrap_descriptor_fn(old_raw)
                    owner = getattr(mod, cn) if cn else mod
                    live_fn = _unwrap_descriptor_fn(owner.__dict__[fn])
                    if old_fn is None or live_fn is None:
                        continue
                    la.append((live_fn, live_fn.__code__, old_fn.__code__))
                    for mw, ln, op, orig_s, mut_s in _generate_tier1_mutants(
                        new_src,
                        cn,
                        fn,
                        abs_src,
                        list(ps.get("changed_lines") or ()),
                        budget - len(lm),
                    ):
                        ns: dict[str, Any] = {}
                        exec(compile(mw, abs_src, "exec"), mod.__dict__, ns)
                        m_raw = ns[cn].__dict__[fn] if cn else ns[fn]
                        m_fn = _unwrap_descriptor_fn(m_raw)
                        if m_fn is not None:
                            lm.append(
                                {
                                    "kind": "code",
                                    "fn": live_fn,
                                    "orig": live_fn.__code__,
                                    "mut": m_fn.__code__,
                                    "line": ln,
                                    "op": op,
                                    "orig_src": orig_s,
                                    "mut_src": mut_s,
                                }
                            )
            elif ps["tier"] == "B":
                old_imps = list(ps.get("old_added_imports") or ())
                for imp_stmt in old_imps:
                    exec(compile(imp_stmt, abs_src, "exec"), mod.__dict__)
                pre_old: dict[tuple[str | None, str], Any] = {}
                tb_items = list(ps.get("tier_b_items") or ())
                for it in tb_items:
                    if it.get("action", "set") == "set":
                        c_n, a_n = it.get("cls"), str(it["name"])
                        pre_old[(c_n, a_n)] = _compile_slice_raw(
                            old_src, c_n, a_n, abs_src, mod.__dict__
                        )
                lb.append((mod, abs_src, tb_items, old_imps, pre_old))
                for mt in ps.get("mutant_targets") or ():
                    cn, fn = mt.get("cls"), str(mt["name"])
                    for mw, ln, op, orig_s, mut_s in _generate_tier1_mutants(
                        new_src,
                        cn,
                        fn,
                        abs_src,
                        list(ps.get("changed_lines") or ()),
                        budget - len(lm),
                    ):
                        ns = {}
                        exec(compile(mw, abs_src, "exec"), mod.__dict__, ns)
                        m_raw = ns[cn].__dict__[fn] if cn else ns[fn]
                        owner = getattr(mod, cn) if cn else mod
                        if cn is None and isinstance(owner.__dict__.get(fn), types.FunctionType):
                            live_f = owner.__dict__[fn]
                            lm.append(
                                {
                                    "kind": "fn_inplace",
                                    "fn": live_f,
                                    "orig": (
                                        live_f.__code__,
                                        live_f.__defaults__,
                                        live_f.__kwdefaults__,
                                    ),
                                    "mut": (
                                        m_raw.__code__,
                                        m_raw.__defaults__,
                                        m_raw.__kwdefaults__,
                                    ),
                                    "line": ln,
                                    "op": op,
                                    "orig_src": orig_s,
                                    "mut_src": mut_s,
                                }
                            )
                        else:
                            lm.append(
                                {
                                    "kind": "attr",
                                    "owner": owner,
                                    "attr": fn,
                                    "orig": owner.__dict__.get(fn, _MISSING),
                                    "mut": m_raw,
                                    "line": ln,
                                    "op": op,
                                    "orig_src": orig_s,
                                    "mut_src": mut_s,
                                }
                            )

            self._compile_cache[key] = {"swaps_a": la, "patches_b": lb, "mutants": lm}
            swaps_a.extend(la)
            patches_b.extend(lb)
            mutants.extend(lm)
        t_compile = (time.perf_counter() - t0) * 1000.0

        t0 = time.perf_counter()
        self._run_items(items, short_circuit=False, record_tb=True)
        t_new = (time.perf_counter() - t0) * 1000.0
        new_outcomes = copy.deepcopy(self.plugin.outcomes)
        if self.plugin.phase_failed:
            return {
                "verdict": "FAIL",
                "reason": "BASELINE_FAILED",
                "nodeid": self.plugin.first_fail_node,
                "loc": self.plugin.first_fail_loc,
                "stmt": self.plugin.first_fail_stmt,
                "exc": self.plugin.first_fail_exc,
                "msg": self.plugin.first_fail_msg,
                "tb": self.plugin.first_fail_tb,
                "phase": self.plugin.first_fail_phase,
                "new_outcomes": new_outcomes,
                "old_outcomes": {},
                "compile_cache_hits": cache_hits,
                "timings_ms": {
                    "collect": round(t_collect, 2),
                    "compile": round(t_compile, 2),
                    "new_run": round(t_new, 2),
                    "old_run": 0.0,
                    "mut_run": 0.0,
                    "total": round((time.perf_counter() - t_start) * 1000.0, 2),
                },
            }

        old_outcomes: dict[str, dict[str, Any]] = {}
        old_failed = False
        old_exc: str | None = None
        old_msg = ""
        old_phase: str | None = None
        t_old = 0.0
        old_catch_valid = False
        old_invalid_reason = ""
        if check_head:
            t0 = time.perf_counter()
            undo_b: list[tuple[Any, ...]] = []
            try:
                for live_fn, _orig_c, old_c in swaps_a:
                    live_fn.__code__ = old_c
                for mod, abs_src, tb_items, old_imps, pre_old in patches_b:
                    undo_b.extend(_apply_tier_b(mod, tb_items, pre_old, abs_src, old_imps))
                self._run_items(items, short_circuit=True, record_tb=False)
                old_outcomes = copy.deepcopy(self.plugin.outcomes)
                old_failed = self.plugin.phase_failed
                old_exc = self.plugin.first_fail_exc
                old_msg = self.plugin.first_fail_msg
                old_phase = self.plugin.first_fail_phase
            finally:
                for live_fn, orig_c, _old_c in reversed(swaps_a):
                    live_fn.__code__ = orig_c
                _restore_undo(undo_b)
            t_old = (time.perf_counter() - t0) * 1000.0

            if old_failed:
                if old_phase != "call":
                    old_invalid_reason = f"NON_CALL_PHASE_FAIL:{old_phase}:{old_exc}"
                else:
                    is_fake, fake_reason = _is_absent_symbol_or_sig_error(
                        old_exc, old_msg, added_syms, added_params, added_mods
                    )
                    if is_fake:
                        old_invalid_reason = f"SIGNATURE_OR_SYMBOL_ABSENT_ON_HEAD:{fake_reason}"
                    else:
                        old_catch_valid = True

        t0 = time.perf_counter()
        killed = 0
        mut_details: list[dict[str, Any]] = []
        for m in mutants:
            mk = m["kind"]
            if mk == "code":
                fn_o = m["fn"]
                try:
                    fn_o.__code__ = m["mut"]
                    self._run_items(items, short_circuit=True, record_tb=False)
                    was_k = self.plugin.phase_failed
                finally:
                    fn_o.__code__ = m["orig"]
            elif mk == "fn_inplace":
                fn_o = m["fn"]
                mc, md, mkw = m["mut"]
                oc, od, okw = m["orig"]
                try:
                    fn_o.__code__ = mc
                    fn_o.__defaults__ = md
                    fn_o.__kwdefaults__ = mkw
                    self._run_items(items, short_circuit=True, record_tb=False)
                    was_k = self.plugin.phase_failed
                finally:
                    fn_o.__code__ = oc
                    fn_o.__defaults__ = od
                    fn_o.__kwdefaults__ = okw
            else:
                owner, attr, orig_raw, mut_raw = m["owner"], m["attr"], m["orig"], m["mut"]
                try:
                    _rebind_class_closure(mut_raw, owner)
                    if hasattr(mut_raw, "__set_name__"):
                        mut_raw.__set_name__(owner, attr)
                    setattr(owner, attr, mut_raw)
                    self._run_items(items, short_circuit=True, record_tb=False)
                    was_k = self.plugin.phase_failed
                finally:
                    if orig_raw is _MISSING:
                        if attr in owner.__dict__:
                            delattr(owner, attr)
                    else:
                        setattr(owner, attr, orig_raw)
            killed += int(was_k)
            mut_details.append(
                {
                    "line": m["line"],
                    "op": m["op"],
                    "killed": was_k,
                    "orig": m.get("orig_src", ""),
                    "mut": m.get("mut_src", ""),
                }
            )
        t_mut = (time.perf_counter() - t0) * 1000.0
        total_mut = len(mutants)

        if not has_assert:
            verdict = "WEAK_ORACLE"
            reason = f"NO_ASSERTION:{assert_map}"
        elif not check_head:
            if total_mut == 0:
                verdict = "WARN"
                reason = "PURE_MUTATION_NO_APPLICABLE_MUTANTS"
            elif killed == total_mut:
                verdict = "PASS"
                reason = "PURE_MUTATION_KILLED"
            else:
                verdict = "WEAK_ORACLE"
                reason = f"SURVIVED_MUTANTS:{total_mut - killed}/{total_mut}"
        elif refactor:
            verdict = "PASS" if not old_failed else "FAIL"
            reason = "REFACTOR_EQUIVALENT" if not old_failed else "REFACTOR_BEHAVIOR_CHANGED"
        elif old_catch_valid:
            if killed < total_mut:
                verdict = "WARN"
                reason = f"CAUGHT_HEAD_DIFF_BUT_{total_mut - killed}_BOUNDARY_SURVIVED"
            else:
                verdict = "PASS"
                reason = "CAUGHT_HEAD_DIFF"
        elif old_invalid_reason:
            if total_mut > 0 and killed == total_mut:
                verdict = "PASS"
                reason = f"NEW_SYMBOL_MUTANTS_KILLED ({old_invalid_reason})"
            else:
                verdict = "WEAK_ORACLE"
                reason = old_invalid_reason
        else:
            verdict = "WEAK_ORACLE"
            reason = "NEW=PASS & OLD=PASS on HEAD counterfactual diff"

        return {
            "verdict": verdict,
            "reason": reason,
            "has_assert": has_assert,
            "old_failed": old_failed,
            "old_catch_valid": old_catch_valid,
            "old_invalid_reason": old_invalid_reason,
            "killed_mutants": killed,
            "total_mutants": total_mut,
            "mutants": mut_details,
            "new_outcomes": new_outcomes,
            "old_outcomes": old_outcomes,
            "compile_cache_hits": cache_hits,
            "timings_ms": {
                "collect": round(t_collect, 2),
                "compile": round(t_compile, 2),
                "new_run": round(t_new, 2),
                "old_run": round(t_old, 2),
                "mut_run": round(t_mut, 2),
                "total": round((time.perf_counter() - t_start) * 1000.0, 2),
            },
        }


def _run_cold_once(init: dict[str, Any], real_out: Any) -> None:
    t_start = time.perf_counter()
    cwd = str(init["cwd"])
    cache_dir = str(init["cache_dir"])
    shadow_dirs = [str(s) for s in (init.get("shadow_dirs") or ())]
    test_file = str(init["test_file"])
    nodeids = [str(n) for n in init["nodeids"]]
    test_files = _nodeid_test_files(test_file, nodeids)
    short_circuit = bool(init.get("short_circuit", False))
    record_tb = bool(init.get("record_tb", False))

    sess = HotPytestSession(
        cwd=cwd,
        cache_dir=cache_dir,
        preload_src=[],
        preload_tests=[],
        shadow_dirs=shadow_dirs,
    )
    t0 = time.perf_counter()
    items = sess._collect(test_files, nodeids)
    t_collect = (time.perf_counter() - t0) * 1000.0
    if not items or sess.plugin.collection_errors:
        ce = sess.plugin.first_collect_error or {}
        res: dict[str, Any] = {
            "ok": True,
            "collection_errors": sess.plugin.collection_errors,
            "phase_failed": True,
            "nodeid": ce.get("nodeid", ""),
            "loc": ce.get("loc", ""),
            "stmt": "",
            "exc": ce.get("exc", "CollectionError"),
            "msg": ce.get("msg", "collection failed"),
            "tb": ce.get("tb", ""),
            "phase": "collect",
            "outcomes": {},
            "timings_ms": {
                "collect": round(t_collect, 2),
                "run": 0.0,
                "total": round((time.perf_counter() - t_start) * 1000.0, 2),
            },
        }
    else:
        t0 = time.perf_counter()
        sess._run_items(items, short_circuit=short_circuit, record_tb=record_tb)
        t_run = (time.perf_counter() - t0) * 1000.0
        res = {
            "ok": True,
            "collection_errors": [],
            "phase_failed": sess.plugin.phase_failed,
            "nodeid": sess.plugin.first_fail_node or "",
            "loc": sess.plugin.first_fail_loc,
            "stmt": sess.plugin.first_fail_stmt,
            "exc": sess.plugin.first_fail_exc or "",
            "msg": sess.plugin.first_fail_msg,
            "tb": sess.plugin.first_fail_tb,
            "phase": sess.plugin.first_fail_phase or "",
            "outcomes": copy.deepcopy(sess.plugin.outcomes),
            "timings_ms": {
                "collect": round(t_collect, 2),
                "run": round(t_run, 2),
                "total": round((time.perf_counter() - t_start) * 1000.0, 2),
            },
        }
    real_out.write(json.dumps(res) + "\n")
    real_out.flush()


def _main() -> None:
    real_out = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", buffering=1)
    real_in = os.fdopen(os.dup(sys.stdin.fileno()), "r", encoding="utf-8")
    t0 = time.perf_counter()
    init_line = real_in.readline()
    if not init_line:
        return
    init = json.loads(init_line)
    if init.get("mode") == "cold_once":
        try:
            _run_cold_once(init, real_out)
        except Exception as exc:
            real_out.write(
                json.dumps(
                    {
                        "ok": False,
                        "pid": os.getpid(),
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                + "\n"
            )
            real_out.flush()
        return

    sess: HotPytestSession | None = None
    if init.get("mode") == "standby":
        nd = str(init.get("neutral_dir") or ".")
        os.makedirs(nd, exist_ok=True)
        os.chdir(nd)
        boot_ms = (time.perf_counter() - t0) * 1000.0
        real_out.write(
            json.dumps(
                {"ready": True, "pid": os.getpid(), "boot_ms": round(boot_ms, 2), "bound": False}
            )
            + "\n"
        )
    else:
        sess = HotPytestSession(
            cwd=str(init["cwd"]),
            cache_dir=str(init["cache_dir"]),
            preload_src=list(init.get("preload_src") or ()),
            preload_tests=list(init.get("preload_tests") or ()),
        )
        boot_ms = (time.perf_counter() - t0) * 1000.0
        real_out.write(
            json.dumps(
                {"ready": True, "pid": os.getpid(), "boot_ms": round(boot_ms, 2), "bound": True}
            )
            + "\n"
        )
    real_out.flush()

    while True:
        line = real_in.readline()
        if not line:
            break
        req = json.loads(line)
        cmd = req.get("cmd", "verify")
        if cmd == "exit":
            break
        try:
            bind_ms = 0.0
            if sess is None:
                b = req["bind"]
                tb0 = time.perf_counter()
                sess = HotPytestSession(
                    cwd=str(b["cwd"]),
                    cache_dir=str(b["cache_dir"]),
                    preload_src=list(b.get("preload_src") or ()),
                    preload_tests=list(b.get("preload_tests") or ()),
                )
                bind_ms = (time.perf_counter() - tb0) * 1000.0
            res = sess.verify(req)
            if "timings_ms" in res:
                res["timings_ms"]["bind"] = round(bind_ms, 2)
                if bind_ms > 0:
                    res["timings_ms"]["total"] = round(
                        float(res["timings_ms"]["total"]) + bind_ms, 2
                    )
            res["ok"] = True
            res["pid"] = os.getpid()
        except Exception as exc:
            res = {"ok": False, "pid": os.getpid(), "error": f"{type(exc).__name__}: {exc}"}
        real_out.write(json.dumps(res) + "\n")
        real_out.flush()


if __name__ == "__main__":
    _main()
