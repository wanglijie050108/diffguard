"""Persistent hot pytest worker with neutral standby, --tb=no, and cold_once shadow mode."""

from __future__ import annotations
import __future__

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
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import pytest

    from diffguard import _kernel_shared as _ks
elif __package__:
    from diffguard import _kernel_shared as _ks
else:
    _ks_spec = importlib.util.spec_from_file_location(
        "_dg_kernel_shared", Path(__file__).resolve().with_name("_kernel_shared.py")
    )
    assert _ks_spec is not None and _ks_spec.loader is not None
    _ks = importlib.util.module_from_spec(_ks_spec)
    _ks_spec.loader.exec_module(_ks)

_PYTEST_MOD: Any = None


def _get_pytest() -> Any:
    """Lazily import pytest so target repos can shadow pytest deps via sys.path first."""
    global _PYTEST_MOD
    if _PYTEST_MOD is None:
        import pytest as _pt

        _PYTEST_MOD = _pt
    return _PYTEST_MOD


_MISSING = object()
_MEM_ADDR_RE = re.compile(r" at 0x[0-9a-fA-F]+>")
_COL_ERR_LOC_RE = re.compile(r"([^\s:]+\.py):(\d+)")
_INTERNAL_MARKERS = ("/pluggy/", "/_pytest/")
_IDENT_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\b")
_COMMON_LOCAL_NAMES = (
    "result",
    "output",
    "out",
    "res",
    "text",
    "spans",
    "written",
    "rendered",
    "actual",
    "value",
    "err",
    "meta",
)
_LOCAL_SKIP_TYPE_NAMES = frozenset({"ExceptionInfo", "FixtureRequest"})
_LOCALS_EXC_TYPES = frozenset(
    {"AssertionError", "TypeError", "AttributeError", "KeyError", "ValueError", "Failed"}
)
_PREFERRED_TEST_FRAME_SUFFIXES = ("/_callers.py", "/mock.py")
_STREAM_ATTRS = ("file", "stream", "_file", "console", "out", "err")


class _CaptureBuf(io.StringIO):
    """StringIO with a `.buffer` BytesIO property for libraries writing raw stdout bytes."""

    def __init__(self) -> None:
        super().__init__()
        self._raw_buffer = io.BytesIO()

    @property
    def buffer(self) -> io.BytesIO:
        return self._raw_buffer

    @property
    def encoding(self) -> str:  # type: ignore[override]
        return "utf-8"


class _DontReadFromInput:
    """Block stdin reads during test execution so prompt/confirm tests fail fast."""

    _MSG = "DiffGuard: test attempted to read from stdin; pass input=... or monkeypatch stdin"

    def read(self, *_args: Any, **_kwargs: Any) -> str:
        raise OSError(self._MSG)

    def readline(self, *_args: Any, **_kwargs: Any) -> str:
        raise OSError(self._MSG)

    def readlines(self, *_args: Any, **_kwargs: Any) -> list[str]:
        raise OSError(self._MSG)

    def __iter__(self) -> Any:
        raise OSError(self._MSG)

    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        raise io.UnsupportedOperation("stdin disabled during test execution")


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


def _safe_repr(val: Any, limit: int = 90) -> str:
    try:
        text = repr(val)
    except Exception as exc:
        text = f"<unreprable {type(exc).__name__}>"
    text = " ".join(text.splitlines()).strip()
    if len(text) > limit:
        return text[: limit - 3].rstrip() + "..."
    return text


def _probe_repr(val: Any, limit: int = 80) -> str:
    """Normalize memory addresses before truncation for stable NEW vs OLD comparison."""
    try:
        text = repr(val)
    except Exception as exc:
        text = f"<unreprable {type(exc).__name__}>"
    text = _MEM_ADDR_RE.sub(">", " ".join(text.splitlines()).strip())
    if len(text) > limit:
        return text[: limit - 3].rstrip() + "..."
    return text


def _find_raises_with_body_range(file_path: Path, fail_ln: int) -> tuple[int, int, str] | None:
    """Return `(body_start, body_end, call_label)` for innermost `with` spanning `fail_ln`."""
    try:
        tree = ast.parse(file_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError):
        return None
    best: ast.With | ast.AsyncWith | None = None
    best_span = 10**9
    for node in ast.walk(tree):
        if isinstance(node, (ast.With, ast.AsyncWith)) and node.body:
            end_ln = int(node.end_lineno or node.lineno)
            if node.lineno <= fail_ln <= end_ln:
                span = end_ln - node.lineno
                if span < best_span:
                    best_span = span
                    best = node
    if best is None:
        return None
    body_start = int(best.body[0].lineno)
    body_end = max(int(getattr(s, "end_lineno", s.lineno) or s.lineno) for s in best.body)
    call_label = ""
    if (
        len(best.body) == 1
        and isinstance(best.body[0], ast.Expr)
        and isinstance(best.body[0].value, ast.Call)
    ):
        call_label = _one_line(ast.unparse(best.body[0].value), 60)
    return body_start, body_end, call_label


def _reset_asyncio_event_loop_if_loaded() -> None:
    """Reset stdlib asyncio policy between hot runs so asyncio.run() won't poison get_event_loop."""
    asyncio_mod = sys.modules.get("asyncio")
    if asyncio_mod is None:
        return
    try:
        if asyncio_mod._get_running_loop() is not None:
            return
        policy = asyncio_mod.get_event_loop_policy()
        if not type(policy).__module__.startswith("asyncio"):
            return
        local = getattr(policy, "_local", None)
        loop = getattr(local, "_loop", None) if local is not None else None
        if loop is not None and not loop.is_running() and not loop.is_closed():
            loop.close()
        asyncio_mod.set_event_loop_policy(None)
    except Exception:
        pass


def _format_exc_message(exc_val: BaseException, exc_type: str, limit: int = 420) -> str:
    if exc_type == "AssertionError":
        raw_lines = [ln.rstrip() for ln in str(exc_val).splitlines() if ln.strip()]
        if len(raw_lines) > 1:
            kept: list[str] = []
            used = 0
            for ln in raw_lines[:6]:
                sep = 1 if kept else 0
                if used + sep + len(ln) <= limit:
                    kept.append(ln)
                    used += sep + len(ln)
                elif not kept:
                    kept.append(ln[: limit - 3].rstrip() + "...")
                    break
                else:
                    break
            msg = "\n".join(kept)
        else:
            raw = raw_lines[0] if raw_lines else ""
            if len(raw) > limit and " in " in raw:
                lhs, rhs = raw.split(" in ", 1)
                if len(lhs) > 120:
                    lhs_prev = f"{lhs[:70]}...{lhs[-25:]}"
                    rhs_prev = rhs[:140] + ("..." if len(rhs) > 140 else "")
                    raw = f"{lhs_prev} in {rhs_prev}"
            msg = _one_line(raw, limit)
    elif exc_type in ("AttributeError", "NameError"):
        formatted = "".join(traceback.format_exception_only(type(exc_val), exc_val)).strip()
        prefix = f"{exc_type}: "
        if formatted.startswith(prefix):
            formatted = formatted[len(prefix) :]
        msg = _one_line(formatted or str(exc_val), limit)
    else:
        msg = _one_line(str(exc_val), limit)

    if isinstance(exc_val, BaseExceptionGroup):
        subs = [f"{type(e).__name__}: {_one_line(str(e), 90)}" for e in exc_val.exceptions[:4]]
        if subs:
            extra = f" [{'; '.join(subs)}]"
            base_max = max(40, limit - len(extra))
            msg = _one_line(msg, base_max) + extra

    cause = getattr(exc_val, "__cause__", None)
    if cause is not None and len(msg) < limit - 25:
        cause_txt = f" (caused by {type(cause).__name__}: {_one_line(str(cause), 90)})"
        if type(cause).__name__ not in msg:
            msg = _one_line(msg + cause_txt, limit)
    return msg


def _is_test_filename(filename: str) -> bool:
    norm = filename.replace("\\", "/")
    parts = norm.split("/")
    name = parts[-1]
    return any(p in ("tests", "test", "testing") for p in parts[:-1]) or name.startswith("test_")


_NON_EXEC_LINES = frozenset({")", "]", "}", ",", "):"})


def _is_internal_frame(filename: str, repo_root: Path | None) -> bool:
    """Return True for external pluggy/_pytest frames while never hiding repo files."""
    if repo_root is not None:
        try:
            if Path(filename).resolve().is_relative_to(repo_root):
                return False
        except OSError:
            pass
    norm = filename.replace("\\", "/")
    return any(m in norm for m in _INTERNAL_MARKERS)


def _executable_lines(src_text: str) -> set[int]:
    """Return executable statement line numbers inside function/method bodies."""
    if not src_text.strip():
        return set()
    try:
        tree = ast.parse(src_text)
    except SyntaxError:
        return set()

    raw_lines = src_text.splitlines()
    exec_lns: set[int] = set()

    def _collect_stmts(stmts: list[ast.stmt], *, skip_leading_doc: bool) -> None:
        start_idx = 0
        if (
            skip_leading_doc
            and stmts
            and isinstance(stmts[0], ast.Expr)
            and isinstance(stmts[0].value, ast.Constant)
            and isinstance(stmts[0].value.value, str)
        ):
            start_idx = 1
        for stmt in stmts[start_idx:]:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            ln = int(stmt.lineno)
            if 1 <= ln <= len(raw_lines):
                st = raw_lines[ln - 1].strip()
                if st and not st.startswith("#") and st not in _NON_EXEC_LINES:
                    exec_lns.add(ln)
            for child_attr in ("body", "orelse", "finalbody"):
                sub = getattr(stmt, child_attr, None)
                if isinstance(sub, list) and sub:
                    _collect_stmts(sub, skip_leading_doc=False)
            if isinstance(stmt, ast.Try):
                for h in stmt.handlers:
                    _collect_stmts(h.body, skip_leading_doc=False)
            elif hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar):
                for h in stmt.handlers:
                    _collect_stmts(h.body, skip_leading_doc=False)
            elif isinstance(stmt, ast.Match):
                for case in stmt.cases:
                    _collect_stmts(case.body, skip_leading_doc=False)

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _collect_stmts(node.body, skip_leading_doc=True)
    return exec_lns


def _local_repr_and_noise(val: Any, limit: int = 90) -> tuple[str, bool]:
    is_long_bytes = isinstance(val, (bytes, bytearray)) and len(val) > 40
    try:
        raw = repr(val)
    except Exception as exc:
        raw = f"<unreprable {type(exc).__name__}>"
    collapsed = " ".join(raw.splitlines()).strip()
    is_opaque = bool(_MEM_ADDR_RE.search(collapsed))
    cleaned = _MEM_ADDR_RE.sub(">", collapsed)
    if len(cleaned) > limit:
        cleaned = cleaned[: limit - 3].rstrip() + "..."
    return cleaned, (is_long_bytes or is_opaque)


def _collect_frame_locals(
    frame: types.FrameType, stmt_names: set[str], seen_keys: set[str], max_items: int = 8
) -> list[tuple[int, int, str, str]]:
    items: list[tuple[int, int, str, str]] = []
    for k, v in frame.f_locals.items():
        if not k or k.startswith(("_", "@")) or k in seen_keys:
            continue
        if isinstance(v, (types.ModuleType, types.FunctionType, types.MethodType, type)):
            continue
        if type(v).__name__ in _LOCAL_SKIP_TYPE_NAMES:
            continue
        prio = 0 if k in stmt_names else (1 if k in _COMMON_LOCAL_NAMES else 2)
        rep, is_noisy = _local_repr_and_noise(v, 90)
        items.append((1 if is_noisy else 0, prio, k, rep))
    items.sort(key=lambda x: (x[0], x[1], x[2]))
    return items[:max_items]


def _extract_locals_hint(
    excinfo: pytest.ExceptionInfo[BaseException],
    stmt: str,
    repo_root: Path | None,
    max_chars: int = 280,
) -> str:
    if excinfo.typename not in _LOCALS_EXC_TYPES or excinfo.tb is None:
        return ""
    tb_cur: types.TracebackType | None = excinfo.tb
    test_frame: types.FrameType | None = None
    fail_frame: types.FrameType | None = None
    while tb_cur is not None:
        fr = tb_cur.tb_frame
        fn = fr.f_code.co_filename
        if not _is_internal_frame(fn, repo_root):
            fail_frame = fr
            if _is_test_filename(fn):
                if repo_root is None:
                    test_frame = fr
                else:
                    try:
                        if Path(fn).resolve().is_relative_to(repo_root):
                            test_frame = fr
                    except OSError:
                        pass
        tb_cur = tb_cur.tb_next
    prefer_test = excinfo.typename == "AssertionError" or (
        fail_frame is not None
        and fail_frame.f_code.co_filename.replace("\\", "/").endswith(
            _PREFERRED_TEST_FRAME_SUFFIXES
        )
    )
    primary = (test_frame or fail_frame) if prefer_test else (fail_frame or test_frame)
    if primary is None:
        return ""
    secondary = (
        test_frame
        if (not prefer_test and test_frame is not None and test_frame is not primary)
        else None
    )

    stmt_names = set(_IDENT_RE.findall(stmt))
    seen_keys: set[str] = set()
    cand_items = _collect_frame_locals(primary, stmt_names, seen_keys)
    seen_keys.update(k for _, _, k, _ in cand_items)
    if secondary is not None:
        sec_items = _collect_frame_locals(secondary, stmt_names, seen_keys, max_items=4)
        cand_items.extend(sec_items)

    parts: list[str] = []
    used = 0
    for _noise, _prio, k, rep in cand_items[:8]:
        entry = f"{k}={rep}"
        sep = 2 if parts else 0
        if used + sep + len(entry) <= max_chars:
            parts.append(entry)
            used += sep + len(entry)
        elif not parts:
            parts.append(entry[: max(0, max_chars - 3)].rstrip() + "...")
            break
    return "; ".join(parts)


def _extract_exc_details(
    excinfo: pytest.ExceptionInfo[BaseException], repo_root: Path | None
) -> dict[str, str]:
    frames = [
        fr
        for fr in traceback.extract_tb(excinfo.tb)
        if not _is_internal_frame(fr.filename, repo_root)
    ]
    # Strip pytest/pluggy runner frames preceding the first test frame so `tb` stays readable
    first_test_idx = next(
        (i for i, fr in enumerate(frames) if _is_test_filename(fr.filename)), None
    )
    if first_test_idx is not None:
        frames = frames[first_test_idx:]
    loc = ""
    stmt = ""
    if frames:
        last = frames[-1]
        last_norm = last.filename.replace("\\", "/")
        if excinfo.typename == "AssertionError" or last_norm.endswith(
            _PREFERRED_TEST_FRAME_SUFFIXES
        ):
            test_frames = [fr for fr in frames if _is_test_filename(fr.filename)]
            if test_frames:
                last = test_frames[-1]
        loc = f"{_rel_display(last.filename, repo_root)}:{last.lineno}"
        stmt = (last.line or "").strip()[:140]
    tail = frames[-4:]
    tb_parts = [f"{_rel_display(fr.filename, repo_root)}:{fr.lineno} in {fr.name}" for fr in tail]
    tb = " -> ".join(tb_parts)
    msg = _format_exc_message(excinfo.value, excinfo.typename, limit=420)
    locals_hint = _extract_locals_hint(excinfo, stmt, repo_root)
    return {"loc": loc, "stmt": stmt, "tb": tb, "msg": msg, "locals": locals_hint}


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


def _stmt_snippet(raw_lines: list[str], start_ln: int, end_ln: int, limit: int = 85) -> str:
    hi = min(len(raw_lines), end_ln, start_ln + 2)
    if start_ln < 1 or start_ln > len(raw_lines):
        return ""
    joined = " ".join(ln.strip() for ln in raw_lines[start_ln - 1 : hi] if ln.strip())
    return _one_line(joined, limit)


def _node_idents(node: ast.AST | None) -> set[str]:
    if node is None:
        return set()
    return {
        n.id
        for n in ast.walk(node)
        if isinstance(n, ast.Name) and n.id and not n.id.startswith("_")
    }


def _header_end_line(stmt: ast.stmt) -> int:
    end_ln = int(stmt.end_lineno or stmt.lineno)
    if isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith)):
        if stmt.body:
            return max(int(stmt.lineno), int(stmt.body[0].lineno) - 1)
    return end_ln


def _analyze_diff_guards(
    src_text: str, changed_lines: set[int]
) -> tuple[set[int], dict[int, tuple[int, int, str, set[str]]], dict[int, str]]:
    """Map changed lines to statement heads and enclosing multi-line guard ranges."""
    if not src_text.strip() or not changed_lines:
        return set(), {}, {}
    try:
        tree = ast.parse(src_text)
    except SyntaxError:
        return set(), {}, {}

    raw_lines = src_text.splitlines()
    mapped: set[int] = set()
    guard_map: dict[int, tuple[int, int, str, set[str]]] = {}
    stmt_snips: dict[int, str] = {}

    def _visit_stmts(
        stmts: list[ast.stmt],
        guard_stack: list[tuple[int, int, str, set[str]]],
        *,
        skip_leading_doc: bool,
    ) -> None:
        start_idx = 0
        if (
            skip_leading_doc
            and stmts
            and isinstance(stmts[0], ast.Expr)
            and isinstance(stmts[0].value, ast.Constant)
            and isinstance(stmts[0].value.value, str)
        ):
            start_idx = 1
        for stmt in stmts[start_idx:]:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            head_ln = int(stmt.lineno)
            hdr_end = _header_end_line(stmt)
            snip = _stmt_snippet(raw_lines, head_ln, hdr_end, 85)
            if 1 <= head_ln <= len(raw_lines):
                st_txt = raw_lines[head_ln - 1].strip()
                if st_txt and not st_txt.startswith("#") and st_txt not in _NON_EXEC_LINES:
                    if any(head_ln <= ln <= hdr_end for ln in changed_lines):
                        mapped.add(head_ln)
                        stmt_snips[head_ln] = snip
                        if guard_stack:
                            guard_map[head_ln] = guard_stack[-1]

            if isinstance(stmt, ast.If):
                g_ids = _node_idents(stmt.test)
                g_snip = _one_line(f"if {ast.unparse(stmt.test)}:", 110)
                _visit_stmts(
                    stmt.body,
                    [*guard_stack, (head_ln, hdr_end, g_snip, g_ids)],
                    skip_leading_doc=False,
                )
                if stmt.orelse:
                    alt_snip = _one_line(f"else/elif of {g_snip}", 120)
                    _visit_stmts(
                        stmt.orelse,
                        [*guard_stack, (head_ln, hdr_end, alt_snip, g_ids)],
                        skip_leading_doc=False,
                    )
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                g_ids = _node_idents(stmt.target) | _node_idents(stmt.iter)
                _visit_stmts(
                    stmt.body,
                    [*guard_stack, (head_ln, hdr_end, snip, g_ids)],
                    skip_leading_doc=False,
                )
                if stmt.orelse:
                    _visit_stmts(stmt.orelse, guard_stack, skip_leading_doc=False)
            elif isinstance(stmt, ast.While):
                g_ids = _node_idents(stmt.test)
                g_snip = _one_line(f"while {ast.unparse(stmt.test)}:", 110)
                _visit_stmts(
                    stmt.body,
                    [*guard_stack, (head_ln, hdr_end, g_snip, g_ids)],
                    skip_leading_doc=False,
                )
                if stmt.orelse:
                    _visit_stmts(stmt.orelse, guard_stack, skip_leading_doc=False)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                _visit_stmts(stmt.body, guard_stack, skip_leading_doc=False)
            elif isinstance(stmt, ast.Try) or (
                hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar)
            ):
                _visit_stmts(stmt.body, guard_stack, skip_leading_doc=False)
                for h in stmt.handlers:
                    h_ln = int(h.lineno)
                    h_snip = _stmt_snippet(raw_lines, h_ln, h_ln, 85)
                    h_ids = _node_idents(h.type)
                    _visit_stmts(
                        h.body,
                        [*guard_stack, (h_ln, h_ln, h_snip, h_ids)],
                        skip_leading_doc=False,
                    )
                if stmt.orelse:
                    _visit_stmts(stmt.orelse, guard_stack, skip_leading_doc=False)
                if stmt.finalbody:
                    _visit_stmts(stmt.finalbody, guard_stack, skip_leading_doc=False)
            elif isinstance(stmt, ast.Match):
                m_ids = _node_idents(stmt.subject)
                for case in stmt.cases:
                    _visit_stmts(
                        case.body,
                        [*guard_stack, (head_ln, hdr_end, snip, m_ids)],
                        skip_leading_doc=False,
                    )

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _visit_stmts(node.body, [], skip_leading_doc=True)
    return mapped, guard_map, stmt_snips


def _clear_single_cache(obj: Any) -> None:
    for target in (obj, getattr(obj, "__func__", None), getattr(obj, "fget", None)):
        if target is None:
            continue
        try:
            clear_fn = getattr(target, "cache_clear", None)
            if callable(clear_fn):
                clear_fn()
        except Exception:
            pass


def _clear_module_lru_caches(target_norm_paths: set[str]) -> None:
    if not target_norm_paths:
        return
    for mod in list(sys.modules.values()):
        if mod is None:
            continue
        mf = getattr(mod, "__file__", None)
        if not mf:
            continue
        try:
            if _norm(mf) not in target_norm_paths:
                continue
        except OSError:
            continue
        mod_name = getattr(mod, "__name__", "")
        mod_dict = getattr(mod, "__dict__", None)
        if not isinstance(mod_dict, dict):
            continue
        for obj in list(mod_dict.values()):
            _clear_single_cache(obj)
            if isinstance(obj, type) and getattr(obj, "__module__", "") == mod_name:
                cls_dict = getattr(obj, "__dict__", None)
                if isinstance(cls_dict, dict):
                    for member in list(cls_dict.values()):
                        _clear_single_cache(member)


def _find_stringio_buffers(
    args: tuple[Any, ...], kwargs: dict[str, Any]
) -> list[tuple[str, io.StringIO]]:
    found: list[tuple[str, io.StringIO]] = []
    seen_ids: set[int] = set()

    def _add(label: str, obj: Any) -> None:
        if len(found) >= 4:
            return
        if isinstance(obj, io.StringIO) and id(obj) not in seen_ids:
            seen_ids.add(id(obj))
            found.append((label, obj))

    for idx, arg in enumerate(args):
        _add(f"arg{idx}", arg)
    for k, v in kwargs.items():
        _add(k, v)
    if args:
        self_obj = args[0]
        if not isinstance(self_obj, (str, bytes, int, float, bool, list, dict, tuple, set)):
            for attr in _STREAM_ATTRS:
                if len(found) >= 4:
                    break
                try:
                    val = getattr(self_obj, attr, None)
                except Exception:
                    continue
                if isinstance(val, io.StringIO):
                    _add(f"self.{attr}", val)
                elif attr == "console" and val is not None:
                    try:
                        c_file = getattr(val, "file", None)
                    except Exception:
                        continue
                    _add("self.console.file", c_file)
    return found


def _snapshot_mutable_state(args: tuple[Any, ...], _kwargs: dict[str, Any]) -> dict[str, str]:
    """Capture shallow repr snapshot of `self.__dict__` and up to 2 mutable args."""
    snap: dict[str, str] = {}
    primitives = (str, bytes, int, float, bool, tuple, types.ModuleType, type)
    if args and not isinstance(args[0], (*primitives, list, dict, set)):
        d = getattr(args[0], "__dict__", None)
        if isinstance(d, dict):
            for k, v in list(d.items())[:8]:
                if not str(k).startswith("__") and len(snap) < 6:
                    snap[f"self.{k}"] = _probe_repr(v, 70)
    for idx, arg in enumerate(args):
        if (idx == 0 and snap) or len(snap) >= 6:
            continue
        if isinstance(arg, (list, dict, set)):
            snap[f"arg{idx}"] = _probe_repr(arg, 70)
        elif (
            not isinstance(arg, primitives)
            and isinstance(d := getattr(arg, "__dict__", None), dict)
            and d
        ):
            snap[f"arg{idx}"] = _probe_repr(d, 70)
    return snap


def _format_guard_snapshot(
    frame_locals: dict[str, Any], guard_idents: set[str], max_vars: int = 4
) -> str:
    parts: list[str] = []
    for k in sorted(guard_idents):
        if k.startswith("_") or k not in frame_locals:
            continue
        v = frame_locals[k]
        if isinstance(v, (types.ModuleType, types.FunctionType, types.MethodType, type)):
            continue
        parts.append(f"{k}={_safe_repr(v, 55)}")
        if len(parts) >= max_vars:
            break
    return ", ".join(parts)


class _FastReportPlugin:
    def __init__(self, repo_root: Path | None = None) -> None:
        self.repo_root = repo_root
        self.reset(record_tb=False)

    def reset(self, *, record_tb: bool) -> None:
        self.record_tb, self.phase_failed = record_tb, False
        self.outcomes: dict[str, dict[str, Any]] = {}
        self.first_fail_node: str | None = None
        self.first_fail_exc: str | None = None
        self.first_fail_phase: str | None = None
        self.first_fail_msg = self.first_fail_loc = self.first_fail_stmt = self.first_fail_tb = ""
        self.first_fail_locals = ""
        self.first_skip_reason = ""
        self.collection_errors: list[str] = []
        self.first_collect_error: dict[str, str] | None = None
        self.failures: list[dict[str, str]] = []

    def also_failed_summary(self) -> str:
        if not self.first_fail_node:
            return ""
        first_base = self.first_fail_node.split("[", 1)[0]
        first_exc = self.first_fail_exc or ""
        cands = [
            f
            for f in self.failures
            if (nid := str(f.get("nodeid") or "")) != self.first_fail_node
            and (nid.split("[", 1)[0] != first_base or str(f.get("exc") or "") != first_exc)
        ]
        # Prefer distinct base test name over same-base different-exception failures
        cands.sort(
            key=lambda f: 0 if str(f.get("nodeid") or "").split("[", 1)[0] != first_base else 1
        )
        extras: list[str] = []
        seen_keys: set[tuple[str, str]] = {(first_base, first_exc)}
        for f in cands:
            nid = str(f.get("nodeid") or "")
            exc_s = str(f.get("exc") or "Error")
            key = (nid.split("[", 1)[0], exc_s)
            if not nid or key in seen_keys:
                continue
            seen_keys.add(key)
            short_n = nid.split("::")[-1]
            loc_s = str(f.get("loc") or "")
            brief_m = _one_line(str(f.get("msg") or ""), 60)
            head = f"{short_n} @ {loc_s}" if loc_s else short_n
            extras.append(f"{head}: {exc_s}: {brief_m}" if brief_m else f"{head}: {exc_s}")
            if len(extras) >= 2:
                break
        return "; ".join(extras)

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
                sr = _one_line(str(call.excinfo.value), 120)
                ent[f"{call.when}_skip_reason"] = sr
                if not self.first_skip_reason:
                    self.first_skip_reason = sr
                return
            ent[call.when] = "failed"
            ent[f"{call.when}_exc"] = typename
            exc_msg = _format_exc_message(call.excinfo.value, typename, limit=420)
            sec_loc = ""
            if self.record_tb and self.phase_failed and len(self.failures) < 6:
                f_list = [
                    fr
                    for fr in traceback.extract_tb(call.excinfo.tb)
                    if not _is_internal_frame(fr.filename, self.repo_root)
                ]
                if f_list:
                    pick = f_list[-1]
                    if typename == "AssertionError" or pick.filename.replace("\\", "/").endswith(
                        _PREFERRED_TEST_FRAME_SUFFIXES
                    ):
                        t_list = [fr for fr in f_list if _is_test_filename(fr.filename)]
                        if t_list:
                            pick = t_list[-1]
                    sec_loc = f"{_rel_display(pick.filename, self.repo_root)}:{pick.lineno}"
            self.failures.append(
                {
                    "nodeid": item.nodeid,
                    "phase": call.when,
                    "exc": typename,
                    "msg": exc_msg,
                    "loc": sec_loc,
                }
            )
            if not self.phase_failed:
                self.phase_failed = True
                self.first_fail_node = item.nodeid
                self.first_fail_exc = typename
                self.first_fail_msg = exc_msg
                self.first_fail_phase = call.when
                if self.record_tb:
                    details = _extract_exc_details(call.excinfo, self.repo_root)
                    self.first_fail_loc = details["loc"]
                    self.first_fail_stmt = details["stmt"]
                    self.first_fail_tb = details["tb"]
                    self.first_fail_msg = details["msg"]
                    self.first_fail_locals = details["locals"]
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


def _mut_entry(
    kind: str, orig: Any, mut: Any, ln: int, op: str, orig_s: str, mut_s: str, **extra: Any
) -> dict[str, Any]:
    return {
        "kind": kind,
        "orig": orig,
        "mut": mut,
        "line": ln,
        "op": op,
        "orig_src": orig_s,
        "mut_src": mut_s,
        **extra,
    }


def _timings(
    tc: float, tcmp: float, tn: float, to: float, tm: float, ts: float
) -> dict[str, float]:
    return {
        "collect": round(tc, 2),
        "compile": round(tcmp, 2),
        "new_run": round(tn, 2),
        "old_run": round(to, 2),
        "mut_run": round(tm, 2),
        "total": round((time.perf_counter() - ts) * 1000.0, 2),
    }


def _is_overload_func(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in node.decorator_list:
        if (isinstance(dec, ast.Name) and dec.id == "overload") or (
            isinstance(dec, ast.Attribute) and dec.attr == "overload"
        ):
            return True
    return False


def _has_future_annotations(src_text: str) -> bool:
    if "annotations" not in src_text or "__future__" not in src_text:
        return False
    try:
        tree = ast.parse(src_text)
    except SyntaxError:
        return False
    body = tree.body
    idx = 0
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        idx = 1
    for stmt in body[idx:]:
        if isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__":
            if any(alias.name == "annotations" for alias in stmt.names):
                return True
        else:
            break
    return False


def _compile_flags_for_source(src_text: str) -> int:
    return __future__.annotations.compiler_flag if _has_future_annotations(src_text) else 0


def _clone_fn_with_globals(
    fn: types.FunctionType, target_globals: dict[str, Any]
) -> types.FunctionType:
    cloned = types.FunctionType(
        fn.__code__,
        target_globals,
        name=fn.__name__,
        argdefs=fn.__defaults__,
        closure=fn.__closure__,
    )
    cloned.__kwdefaults__ = fn.__kwdefaults__
    cloned.__annotations__ = dict(fn.__annotations__)
    cloned.__doc__ = fn.__doc__
    cloned.__qualname__ = fn.__qualname__
    cloned.__module__ = fn.__module__
    return cloned


def _rebind_descriptor_globals(raw: Any, target_globals: dict[str, Any]) -> Any:
    if isinstance(raw, types.FunctionType):
        return _clone_fn_with_globals(raw, target_globals)
    if isinstance(raw, classmethod) and isinstance(raw.__func__, types.FunctionType):
        return classmethod(_clone_fn_with_globals(raw.__func__, target_globals))
    if isinstance(raw, staticmethod) and isinstance(raw.__func__, types.FunctionType):
        return staticmethod(_clone_fn_with_globals(raw.__func__, target_globals))
    if isinstance(raw, property):
        fget = (
            _clone_fn_with_globals(raw.fget, target_globals)
            if isinstance(raw.fget, types.FunctionType)
            else raw.fget
        )
        fset = (
            _clone_fn_with_globals(raw.fset, target_globals)
            if isinstance(raw.fset, types.FunctionType)
            else raw.fset
        )
        fdel = (
            _clone_fn_with_globals(raw.fdel, target_globals)
            if isinstance(raw.fdel, types.FunctionType)
            else raw.fdel
        )
        return property(fget, fset, fdel, raw.__doc__)
    func = getattr(raw, "func", None)
    if isinstance(func, types.FunctionType):
        try:
            raw.func = _clone_fn_with_globals(func, target_globals)
        except Exception:
            pass
    return raw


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
            if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))
            and s.name == fn_name
            and not _is_overload_func(s)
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
    flags = _compile_flags_for_source(src_text)
    start_ln = min((d.lineno for d in node.decorator_list), default=node.lineno)
    end_ln = int(node.end_lineno or node.lineno)
    lines = src_text.splitlines(keepends=True)
    seg = "".join(lines[start_ln - 1 : end_ln])
    ns: dict[str, Any] = {}
    if cls_name is not None:
        mod_ast = ast.parse(f"class {cls_name}:\n" + seg, filename=filename)
        ast.increment_lineno(mod_ast, start_ln - 2)
        exec(compile(mod_ast, filename, "exec", flags=flags, dont_inherit=True), mod_globals, ns)
        return ns[cls_name].__dict__[fn_name]
    mod_ast = ast.parse(seg, filename=filename)
    ast.increment_lineno(mod_ast, start_ln - 1)
    exec(compile(mod_ast, filename, "exec", flags=flags, dont_inherit=True), mod_globals, ns)
    return ns[fn_name]


def _apply_tier_b(
    mod: types.ModuleType,
    items: list[dict[str, Any]],
    precompiled: dict[tuple[str | None, str], Any],
    filename: str,
    old_added_imports: list[str],
) -> list[tuple[Any, ...]]:
    undo: list[tuple[Any, ...]] = []
    if old_added_imports:
        before_dict = dict(mod.__dict__)
        try:
            for imp_stmt in old_added_imports:
                exec(compile(imp_stmt, filename, "exec", flags=0, dont_inherit=True), mod.__dict__)
        finally:
            for k in list(mod.__dict__.keys()):
                if k not in before_dict or mod.__dict__[k] is not before_dict[k]:
                    undo.append(("dict_key", mod.__dict__, k, before_dict.get(k, _MISSING)))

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
        elif entry[0] == "dict_key":
            _, target_dict, key_name, prev = entry
            if prev is _MISSING:
                target_dict.pop(key_name, None)
            else:
                target_dict[key_name] = prev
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
    lines = src_text.splitlines(keepends=True)
    start_ln = min((d.lineno for d in node.decorator_list), default=node.lineno)
    end_ln = int(node.end_lineno or node.lineno)
    seg = "".join(lines[start_ln - 1 : end_ln])
    wrapped = (f"class {cls_name}:\n" + seg) if cls_name else seg
    tree = ast.parse(wrapped, filename=filename)
    ast.increment_lineno(tree, (start_ln - 2) if cls_name else (start_ln - 1))
    return _ks.generate_ast_tier1_mutants(tree, set(changed_lines), max_mutants)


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
            "--rootdir",
            str(self.cwd),
            "-s",
            "-o",
            f"cache_dir={cache_dir}",
            "--basetemp",
            str(Path(cache_dir) / "_bt"),
            "-W",
            "ignore::DeprecationWarning",
            "-W",
            "ignore::pytest.PytestDeprecationWarning",
            "--tb=no",
            "-q",
        ]
        has_local_cfg = any(
            (self.cwd / cfg).is_file()
            for cfg in ("pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg")
        )
        if not has_local_cfg:
            args.extend(["-c", os.devnull])
        if importlib.util.find_spec("pytest_cov"):
            args.append("--no-cov")
        if importlib.util.find_spec("pytest_randomly"):
            args.append("--randomly-dont-reorganize")

        buf_out, buf_err = _CaptureBuf(), _CaptureBuf()
        pt = _get_pytest()
        with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
            self.cfg = pt.Config.fromdictargs({"override_ini": [f"cache_dir={cache_dir}"]}, args)
            self.cfg._do_configure()
            _pin_shadow_dirs(self.shadow_dirs)
            self.plugin = _FastReportPlugin(repo_root=self.cwd)
            self.cfg.pluginmanager.register(self.plugin, name="dg_v3_fast_report")
            self.session = pt.Session.from_config(self.cfg)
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
        self,
        items: list[pytest.Item],
        *,
        short_circuit: bool,
        record_tb: bool,
        fake_fail_pred: Callable[[str, str], bool] | None = None,
        capture_stdout: io.StringIO | None = None,
    ) -> _FastReportPlugin:
        self.plugin.reset(record_tb=record_tb)
        buf_out = capture_stdout if capture_stdout is not None else _CaptureBuf()
        buf_err = _CaptureBuf()
        orig_stdin = sys.stdin
        sys.stdin = _DontReadFromInput()
        try:
            with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
                for idx, item in enumerate(items):
                    nextitem = items[idx + 1] if idx + 1 < len(items) else None
                    prev_len = len(self.plugin.failures)
                    item.ihook.pytest_runtest_protocol(item=item, nextitem=nextitem)
                    if short_circuit and self.plugin.phase_failed:
                        if fake_fail_pred is None:
                            should_stop = True
                        else:
                            should_stop = any(
                                f["phase"] == "call" and not fake_fail_pred(f["exc"], f["msg"])
                                for f in self.plugin.failures[prev_len:]
                            )
                        if should_stop:
                            if nextitem is not None:
                                self.session._setupstate.teardown_exact(None)
                            break
                else:
                    self.session._setupstate.teardown_exact(None)
        finally:
            sys.stdin = orig_stdin
            _reset_asyncio_event_loop_if_loaded()
        return self.plugin

    def _collect(self, test_files: list[str], nodeids: list[str]) -> list[pytest.Item]:
        for tf in test_files:
            abs_tf = str((self.cwd / tf).resolve())
            linecache.checkcache(abs_tf)
            _evict_modules_for_file(abs_tf)
        importlib.invalidate_caches()
        _pin_shadow_dirs(self.shadow_dirs)
        self.plugin.reset(record_tb=False)
        # Re-queue conftest plugins in FixtureManager for pytest 9.x node-scoped lookup:
        # repeated perform_collect() creates fresh Directory nodes while conftest modules
        # stay cached in pluginmanager, so _pending_conftests would otherwise be empty.
        fm = getattr(self.session, "_fixturemanager", None)
        if fm is not None and hasattr(fm, "_pending_conftests"):
            pm = self.cfg.pluginmanager
            for conf_mod in getattr(pm, "_conftest_plugins", ()):
                p_name = pm.get_name(conf_mod) or getattr(conf_mod, "__file__", "")
                if p_name and str(p_name).endswith("conftest.py"):
                    c_dir = Path(str(p_name)).resolve().parent
                    fm._pending_conftests[c_dir] = conf_mod
        buf = _CaptureBuf()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            try:
                return list(self.session.perform_collect(nodeids))
            except _get_pytest().UsageError:
                if self.plugin.collection_errors:
                    return []
                raise

    def _trace_diff_coverage(
        self, items: list[pytest.Item], patches: list[dict[str, Any]]
    ) -> tuple[str, int, str]:
        """Trace changed source lines & enclosing guard locals (called only on FAIL/WEAK)."""
        targets: dict[
            str,
            tuple[
                str,
                set[int],
                list[str],
                dict[int, tuple[int, int, str, set[str]]],
                dict[int, str],
            ],
        ] = {}
        # Map every line inside a multi-line guard header to (canonical_head_line, idents)
        watch_guards: dict[str, dict[int, tuple[int, set[str]]]] = {}
        total_lines = 0
        for p in patches:
            ch = {int(ln) for ln in (p.get("changed_lines") or ()) if isinstance(ln, int)}
            rel = str(p.get("src_file") or "")
            if not rel or not ch:
                continue
            new_src_s = str(p.get("new_src") or "")
            src_lines = new_src_s.splitlines()
            mapped_ch, guard_map, stmt_snips = _analyze_diff_guards(new_src_s, ch)
            if not mapped_ch:
                continue
            norm_p = _norm(self.cwd / rel)
            targets[norm_p] = (rel, mapped_ch, src_lines, guard_map, stmt_snips)
            wg: dict[int, tuple[int, set[str]]] = {}
            for _ln, (g_ln, g_end, _g_snip, g_ids) in guard_map.items():
                if g_ids:
                    for span_ln in range(g_ln, g_end + 1):
                        prev = wg.get(span_ln)
                        if prev is None:
                            wg[span_ln] = (g_ln, set(g_ids))
                        elif prev[0] == g_ln:
                            prev[1].update(g_ids)
            if wg:
                watch_guards[norm_p] = wg
            total_lines += len(mapped_ch)
        if not targets or total_lines == 0:
            return "", -1, ""

        hit_by_file: dict[str, set[int]] = {k: set() for k in targets}
        guard_snaps: dict[tuple[str, int], list[str]] = {}
        code_cache: dict[str, str | None] = {}

        def _tracer(frame: types.FrameType, event: str, _arg: Any) -> Any:
            if event == "call":
                fname = frame.f_code.co_filename
                if fname not in code_cache:
                    nf = _norm(fname)
                    code_cache[fname] = nf if nf in targets else None
                return _tracer if code_cache[fname] is not None else None
            if event == "line":
                nf_hit = code_cache.get(frame.f_code.co_filename)
                if nf_hit is not None:
                    ln_now = frame.f_lineno
                    hit_by_file[nf_hit].add(ln_now)
                    wg_file = watch_guards.get(nf_hit)
                    if wg_file is not None and ln_now in wg_file:
                        canon_ln, g_ids = wg_file[ln_now]
                        g_key = (nf_hit, canon_ln)
                        snaps = guard_snaps.setdefault(g_key, [])
                        if len(snaps) < 2:
                            snap = _format_guard_snapshot(frame.f_locals, g_ids)
                            if snap and snap not in snaps:
                                snaps.append(snap)
            return _tracer

        _clear_module_lru_caches(set(targets.keys()))
        try:
            sys.settrace(_tracer)
            self._run_items(items, short_circuit=False, record_tb=False)
        except Exception:
            return "", -1, ""
        finally:
            sys.settrace(None)

        hit_total = 0
        unreached: list[str] = []
        guard_parts: list[str] = []
        seen_guards: set[tuple[str, int]] = set()
        for norm_p, (rel, ch_lines, src_lines, guard_map, stmt_snips) in targets.items():
            hits = hit_by_file[norm_p] & ch_lines
            hit_total += len(hits)
            for ln in sorted(ch_lines - hits):
                if len(unreached) < 2:
                    text_ln = stmt_snips.get(ln) or (
                        src_lines[ln - 1].strip()[:85] if 1 <= ln <= len(src_lines) else ""
                    )
                    unreached.append(f"{rel}:{ln} ({text_ln})" if text_ln else f"{rel}:{ln}")
                if len(guard_parts) < 2 and ln in guard_map:
                    g_ln, _g_end, g_snip, _g_ids = guard_map[ln]
                    g_key = (norm_p, g_ln)
                    snaps = guard_snaps.get(g_key) or []
                    if snaps and g_key not in seen_guards:
                        seen_guards.add(g_key)
                        guard_parts.append(f"{rel}:{g_ln} ({g_snip}) [{'; '.join(snaps)}]")
        guard_trace = _one_line(" | ".join(guard_parts), 240)
        if hit_total == 0:
            return f"0/{total_lines} UNREACHED: {'; '.join(unreached)}", 0, guard_trace
        if hit_total < total_lines:
            return (
                f"{hit_total}/{total_lines} PARTIAL; unreached: {'; '.join(unreached)}",
                hit_total,
                guard_trace,
            )
        return f"{hit_total}/{total_lines} ALL_HIT", hit_total, ""

    def _probe_did_not_raise_return(
        self,
        items: list[pytest.Item],
        fail_nodeid: str | None,
        fail_loc: str,
    ) -> str:
        """Re-run only the failing item under setprofile to capture `pytest.raises` return value."""
        if not fail_nodeid or ":" not in fail_loc:
            return ""
        f_part, ln_part = fail_loc.rsplit(":", 1)
        if not ln_part.isdigit():
            return ""
        src_path = (self.cwd / f_part).resolve()
        if not src_path.is_file() or not src_path.is_relative_to(self.cwd):
            return ""
        body_info = _find_raises_with_body_range(src_path, int(ln_part))
        if body_info is None:
            return ""
        body_start, body_end, call_label = body_info
        targets = [it for it in items if it.nodeid == fail_nodeid]
        if not targets:
            return ""
        target_norm = _norm(str(src_path))
        captured: tuple[str, str, str, bool] | None = None

        def _profiler(frame: types.FrameType, event: str, arg: Any) -> None:
            nonlocal captured
            if event != "return":
                return
            caller = frame.f_back
            if caller is None:
                return
            if (
                _norm(caller.f_code.co_filename) == target_norm
                and body_start <= caller.f_lineno <= body_end
                and frame.f_code.co_name != "<module>"
                and not _is_internal_frame(frame.f_code.co_filename, self.cwd)
            ):
                captured = (
                    frame.f_code.co_name,
                    type(arg).__name__,
                    _safe_repr(arg, 120),
                    isinstance(arg, BaseException),
                )

        prev_prof = sys.getprofile()
        try:
            sys.setprofile(_profiler)
            self._run_items(targets, short_circuit=False, record_tb=False)
        except Exception:
            return ""
        finally:
            sys.setprofile(prev_prof)
        if captured is None:
            return ""
        fn_name, type_name, val_repr, is_exc = captured
        label = call_label or fn_name
        suffix = " (returned exception object instead of raising)" if is_exc else ""
        return _one_line(f"{label} -> {type_name}: {val_repr}{suffix}", 220)

    def _probe_counterfactual_diff(
        self,
        items: list[pytest.Item],
        probe_targets: list[tuple[Any, str, str]],
        swaps_a: list[tuple[types.FunctionType, types.CodeType, types.CodeType]],
        patches_b: list[Any],
        *,
        all_hit: bool = False,
        added_syms: set[str] | None = None,
    ) -> str:
        """Record NEW vs OLD outputs/exceptions/streams on patched funcs for WEAK_ORACLE."""
        try:
            eff_targets = (
                [t for t in probe_targets if t[1] not in added_syms]
                if added_syms
                else probe_targets
            )
            if not eff_targets:
                eff_targets = probe_targets
            target_norm_files: set[str] = set()
            for owner, _attr, _qual in eff_targets:
                mf = getattr(owner, "__file__", None)
                if not mf:
                    mod_obj = sys.modules.get(getattr(owner, "__module__", ""))
                    mf = getattr(mod_obj, "__file__", None)
                if mf:
                    target_norm_files.add(_norm(mf))

            def _run_traced(
                is_old: bool,
            ) -> tuple[
                list[tuple[str, str]],
                str,
                list[tuple[str, str]],
                list[tuple[str, dict[str, str]]],
            ]:
                calls: list[tuple[str, str]] = []
                stream_deltas: list[tuple[str, str]] = []
                state_deltas: list[tuple[str, dict[str, str]]] = []
                out_buf = _CaptureBuf()
                undo_wrap: list[tuple[Any, str, Any]] = []
                undo_b: list[tuple[Any, ...]] = []
                try:
                    if is_old:
                        for live_fn, _orig_c, old_c in swaps_a:
                            live_fn.__code__ = old_c
                        for mod, abs_src, tb_items, old_imps, pre_old in patches_b:
                            undo_b.extend(_apply_tier_b(mod, tb_items, pre_old, abs_src, old_imps))

                    _clear_module_lru_caches(target_norm_files)

                    undo_alias: list[tuple[dict[str, Any], str, Any]] = []
                    seen_tgt: set[tuple[int, str]] = set()
                    for owner, attr, qual in eff_targets:
                        key_t = (id(owner), attr)
                        if key_t in seen_tgt:
                            continue
                        seen_tgt.add(key_t)
                        raw = owner.__dict__.get(attr, _MISSING)
                        if not isinstance(raw, types.FunctionType):
                            continue

                        def _make_wrap(fn_orig: types.FunctionType, qn: str) -> types.FunctionType:
                            def _wrapped(*a: Any, **kw: Any) -> Any:
                                pre_streams = [
                                    (lbl, buf, len(buf.getvalue()))
                                    for lbl, buf in _find_stringio_buffers(a, kw)
                                ]
                                pre_state = _snapshot_mutable_state(a, kw)
                                try:
                                    rv = fn_orig(*a, **kw)
                                except BaseException as exc:
                                    if len(calls) < 6:
                                        calls.append(
                                            (
                                                qn,
                                                f"RAISED {type(exc).__name__}: "
                                                f"{_one_line(str(exc), 60)}",
                                            )
                                        )
                                    raise
                                finally:
                                    for _lbl, buf, pre_len in pre_streams:
                                        if len(stream_deltas) >= 6:
                                            break
                                        try:
                                            delta = buf.getvalue()[pre_len:]
                                        except Exception:
                                            continue
                                        if delta:
                                            stream_deltas.append((qn, _one_line(delta, 140)))
                                if rv is None and pre_state and len(state_deltas) < 4:
                                    post_state = _snapshot_mutable_state(a, kw)
                                    changed = {
                                        k: v for k, v in post_state.items() if pre_state.get(k) != v
                                    }
                                    if changed:
                                        state_deltas.append((qn, dict(list(changed.items())[:4])))
                                if len(calls) < 6:
                                    calls.append((qn, _probe_repr(rv, 80)))
                                return rv

                            return _wrapped  # type: ignore[return-value]

                        wrapped = _make_wrap(raw, qual)
                        undo_wrap.append((owner, attr, raw))
                        setattr(owner, attr, wrapped)
                        # Also intercept `from pkg.mod import fn` aliases in loaded repo modules
                        for mod_obj in list(sys.modules.values()):
                            if mod_obj is None or mod_obj is owner:
                                continue
                            mf = getattr(mod_obj, "__file__", None)
                            if not mf:
                                continue
                            try:
                                if not Path(mf).resolve().is_relative_to(self.cwd):
                                    continue
                            except OSError:
                                continue
                            md = getattr(mod_obj, "__dict__", None)
                            if isinstance(md, dict):
                                for mk, mv in list(md.items()):
                                    if mv is raw:
                                        undo_alias.append((md, mk, raw))
                                        md[mk] = wrapped

                    self._run_items(
                        items, short_circuit=False, record_tb=False, capture_stdout=out_buf
                    )
                finally:
                    for md, mk, orig_fn in reversed(undo_alias):
                        md[mk] = orig_fn
                    for owner, attr, orig_raw in reversed(undo_wrap):
                        if orig_raw is _MISSING:
                            if attr in owner.__dict__:
                                delattr(owner, attr)
                        else:
                            setattr(owner, attr, orig_raw)
                    if is_old:
                        for live_fn, orig_c, _old_c in reversed(swaps_a):
                            live_fn.__code__ = orig_c
                        _restore_undo(undo_b)
                return calls, out_buf.getvalue(), stream_deltas, state_deltas

            new_calls, new_stdout, new_streams, new_states = _run_traced(False)
            old_calls, old_stdout, old_streams, old_states = _run_traced(True)
            for idx in range(max(len(new_calls), len(old_calls))):
                nc = new_calls[idx] if idx < len(new_calls) else None
                oc = old_calls[idx] if idx < len(old_calls) else None
                if nc != oc:
                    qual = (nc or oc or ("fn", ""))[0]
                    nv = nc[1] if nc is not None else "<not called>"
                    ov = oc[1] if oc is not None else "<not called>"
                    return (
                        f"DIFF_NOT_ASSERTED: {qual} returned NEW={nv} vs OLD={ov} "
                        "(assert NEW's behavior!)"
                    )
            if new_stdout.strip() != old_stdout.strip():
                ns = _one_line(new_stdout, 110)
                os_s = _one_line(old_stdout, 110)
                return f"DIFF_STDOUT_NOT_ASSERTED: NEW={ns!r} vs OLD={os_s!r}"
            if new_streams != old_streams:
                ns_entry = new_streams[0] if new_streams else ("fn", "")
                os_entry = old_streams[0] if old_streams else ("fn", "")
                qual_s = ns_entry[0] or os_entry[0]
                return (
                    f"DIFF_STREAM_NOT_ASSERTED: {qual_s} wrote "
                    f"NEW={ns_entry[1]!r} vs OLD={os_entry[1]!r} "
                    "(assert NEW's stream output!)"
                )
            if new_states != old_states:
                for idx in range(max(len(new_states), len(old_states))):
                    ns_st = new_states[idx] if idx < len(new_states) else None
                    os_st = old_states[idx] if idx < len(old_states) else None
                    if ns_st == os_st:
                        continue
                    qual_st = (ns_st or os_st or ("fn", {}))[0]
                    nd = ns_st[1] if ns_st is not None else {}
                    od = os_st[1] if os_st is not None else {}
                    diff_k = next((k for k in (*nd, *od) if nd.get(k) != od.get(k)), "")
                    return (
                        f"DIFF_STATE_NOT_ASSERTED: {qual_st} mutated {diff_k}: "
                        f"NEW={nd.get(diff_k, '<unchanged>')} vs "
                        f"OLD={od.get(diff_k, '<unchanged>')} (assert NEW's mutated state!)"
                    )
            if not new_calls and not old_calls:
                names = list(dict.fromkeys(q for _o, _a, q in eff_targets))
                if names:
                    return (
                        f"NEVER_CALLED({','.join(names[:3])}): "
                        "test never executed the changed function(s)"
                    )
                return ""
            qual0, val0 = new_calls[0]
            if val0 == "None" and all_hit:
                if new_streams:
                    return (
                        f"SAME_STREAM_OUTPUT: {qual0} wrote identical {new_streams[0][1]!r} "
                        "on BOTH NEW & OLD -> vary input or object config/flags so NEW and "
                        "OLD produce different output!"
                    )
                if new_states:
                    return (
                        f"SAME_STATE: {qual0} produced identical state delta on NEW & OLD "
                        "-> vary input so NEW and OLD diverge!"
                    )
                return (
                    f"SIDE_EFFECT_NOT_ASSERTED: {qual0} executed changed line(s) and "
                    "returned None on both NEW & OLD -> assert the side effect "
                    "(stream/console output, mutated state, or exception) or vary input "
                    "to trigger the behavioral difference!"
                )
            if all_hit:
                return (
                    f"SAME_OUTPUT: {qual0} returned identical {val0} on NEW & OLD "
                    "(changed lines ran, but inputs didn't diverge) -> vary inputs/edge cases"
                )
            return (
                f"SAME_OUTPUT: {qual0} returned identical {val0} on NEW & OLD "
                "-> vary input to trigger unreached diff branch"
            )
        except Exception:
            return ""

    def _build_collection_error_result(self, t_collect: float, t_start: float) -> dict[str, Any]:
        ce = self.plugin.first_collect_error or {}
        return {
            "verdict": "FAIL",
            "reason": "COLLECTION_ERROR",
            **{
                k: ce.get(k, d)
                for k, d in (
                    ("nodeid", ""),
                    ("loc", ""),
                    ("exc", "CollectionError"),
                    ("msg", "collection failed"),
                    ("tb", ""),
                )
            },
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
        diff_kind = str(req.get("diff_kind") or "")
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
                ok_a, cnt = _ks.test_has_assertion(tf_texts.get(tf_nid, ""), fn_name)
                assert_map[key_a] = cnt
                if ok_a:
                    has_assert = True

        t0 = time.perf_counter()
        swaps_a: list[tuple[types.FunctionType, types.CodeType, types.CodeType]] = []
        probe_targets: list[tuple[Any, str, str]] = []
        patches_b: list[Any] = []
        patch_mut_candidates: list[tuple[bool, str, list[dict[str, Any]]]] = []
        cache_hits = 0
        eff_max_mutants = 0 if refactor else max_mutants

        for ps in patches:
            rel_src = str(ps["src_file"])
            abs_src = str((self.cwd / rel_src).resolve())
            mod = _import_module_by_file(self.cwd, rel_src)
            if ps["tier"] == "A":
                for fs in ps.get("funcs") or ():
                    cn, fn = fs.get("cls"), str(fs["name"])
                    owner = getattr(mod, cn, None) if cn else mod
                    if owner is not None:
                        probe_targets.append((owner, fn, f"{cn}.{fn}" if cn else fn))
            elif ps["tier"] == "B":
                for mt in ps.get("mutant_targets") or ():
                    cn, fn = mt.get("cls"), str(mt["name"])
                    owner = getattr(mod, cn, None) if cn else mod
                    if owner is not None:
                        probe_targets.append((owner, fn, f"{cn}.{fn}" if cn else fn))
            old_src = str(ps["old_src"])
            new_src = str(ps["new_src"])
            n_sha = hashlib.sha256(new_src.encode("utf-8")).hexdigest()[:16]
            o_sha = hashlib.sha256(old_src.encode("utf-8")).hexdigest()[:16]
            budget = eff_max_mutants
            key = (rel_src, ps["tier"], n_sha, o_sha, budget, tuple(ps.get("changed_lines") or ()))
            cached = self._compile_cache.get(key)
            if cached is not None:
                cache_hits += 1
                swaps_a.extend(cached["swaps_a"])
                patches_b.extend(cached["patches_b"])
                patch_mut_candidates.append(
                    (bool(ps.get("has_modified_existing", True)), rel_src, list(cached["mutants"]))
                )
                continue

            la: list[tuple[types.FunctionType, types.CodeType, types.CodeType]] = []
            lb: list[Any] = []
            lm: list[dict[str, Any]] = []

            new_flags = _compile_flags_for_source(new_src)
            if ps["tier"] == "A":
                for fs in ps.get("funcs") or ():
                    cn, fn = fs.get("cls"), str(fs["name"])
                    old_raw = _compile_slice_raw(old_src, cn, fn, abs_src, mod.__dict__)
                    old_fn = _unwrap_descriptor_fn(old_raw)
                    owner = getattr(mod, cn, None) if cn else mod
                    if owner is None:
                        continue
                    live_fn = _unwrap_descriptor_fn(owner.__dict__.get(fn))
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
                        exec(
                            compile(mw, abs_src, "exec", flags=new_flags, dont_inherit=True),
                            mod.__dict__,
                            ns,
                        )
                        m_raw = ns[cn].__dict__.get(fn) if (cn and cn in ns) else ns.get(fn)
                        if m_raw is None:
                            continue
                        m_fn = _unwrap_descriptor_fn(m_raw)
                        if m_fn is not None:
                            lm.append(
                                _mut_entry(
                                    "code",
                                    live_fn.__code__,
                                    m_fn.__code__,
                                    ln,
                                    op,
                                    orig_s,
                                    mut_s,
                                    fn=live_fn,
                                )
                            )
            elif ps["tier"] == "B":
                old_imps = list(ps.get("old_added_imports") or ())
                compile_globals: dict[str, Any] = mod.__dict__
                if old_imps:
                    compile_globals = dict(mod.__dict__)
                    for imp_stmt in old_imps:
                        exec(
                            compile(imp_stmt, abs_src, "exec", flags=0, dont_inherit=True),
                            compile_globals,
                        )
                pre_old: dict[tuple[str | None, str], Any] = {}
                tb_items = list(ps.get("tier_b_items") or ())
                for it in tb_items:
                    if it.get("action", "set") == "set":
                        c_n, a_n = it.get("cls"), str(it["name"])
                        compiled_raw = _compile_slice_raw(
                            old_src, c_n, a_n, abs_src, compile_globals
                        )
                        if old_imps and compiled_raw is not None:
                            compiled_raw = _rebind_descriptor_globals(compiled_raw, mod.__dict__)
                        pre_old[(c_n, a_n)] = compiled_raw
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
                        exec(
                            compile(mw, abs_src, "exec", flags=new_flags, dont_inherit=True),
                            mod.__dict__,
                            ns,
                        )
                        m_raw = ns[cn].__dict__.get(fn) if (cn and cn in ns) else ns.get(fn)
                        if m_raw is None:
                            continue
                        owner = getattr(mod, cn, None) if cn else mod
                        if owner is None:
                            continue
                        if cn is None and isinstance(owner.__dict__.get(fn), types.FunctionType):
                            lf = owner.__dict__[fn]
                            lm.append(
                                _mut_entry(
                                    "fn_inplace",
                                    (lf.__code__, lf.__defaults__, lf.__kwdefaults__),
                                    (m_raw.__code__, m_raw.__defaults__, m_raw.__kwdefaults__),
                                    ln,
                                    op,
                                    orig_s,
                                    mut_s,
                                    fn=lf,
                                )
                            )
                        else:
                            lm.append(
                                _mut_entry(
                                    "attr",
                                    owner.__dict__.get(fn, _MISSING),
                                    m_raw,
                                    ln,
                                    op,
                                    orig_s,
                                    mut_s,
                                    owner=owner,
                                    attr=fn,
                                )
                            )

            self._compile_cache[key] = {"swaps_a": la, "patches_b": lb, "mutants": lm}
            swaps_a.extend(la)
            patches_b.extend(lb)
            patch_mut_candidates.append(
                (bool(ps.get("has_modified_existing", True)), rel_src, list(lm))
            )
        mutants = _ks.select_round_robin_mutants(patch_mut_candidates, eff_max_mutants)
        t_compile = (time.perf_counter() - t0) * 1000.0

        t0 = time.perf_counter()
        self._run_items(items, short_circuit=False, record_tb=True)
        t_new = (time.perf_counter() - t0) * 1000.0
        new_outcomes = copy.deepcopy(self.plugin.outcomes)
        if self.plugin.phase_failed:
            # Snapshot failure details before _trace_diff_coverage resets self.plugin
            fail_node = self.plugin.first_fail_node
            fail_loc = self.plugin.first_fail_loc
            fail_stmt = self.plugin.first_fail_stmt
            fail_exc = self.plugin.first_fail_exc
            fail_msg = self.plugin.first_fail_msg
            fail_tb = self.plugin.first_fail_tb
            fail_locals = self.plugin.first_fail_locals
            fail_also = self.plugin.also_failed_summary()
            fail_phase = self.plugin.first_fail_phase
            returned_hint = ""
            if fail_exc == "Failed" and "DID NOT RAISE" in fail_msg:
                returned_hint = self._probe_did_not_raise_return(items, fail_node, fail_loc)
            diff_cov, diff_hit_total, guard_trace = self._trace_diff_coverage(items, patches)
            return {
                "verdict": "FAIL",
                "reason": "BASELINE_FAILED",
                "nodeid": fail_node,
                "loc": fail_loc,
                "stmt": fail_stmt,
                "returned_hint": returned_hint,
                "exc": fail_exc,
                "msg": fail_msg,
                "tb": fail_tb,
                "locals_hint": fail_locals,
                "also_failed": fail_also,
                "diff_cov": diff_cov,
                "diff_hit_total": diff_hit_total,
                "guard_trace": guard_trace,
                "phase": fail_phase,
                "new_outcomes": new_outcomes,
                "old_outcomes": {},
                "compile_cache_hits": cache_hits,
                "timings_ms": _timings(t_collect, t_compile, t_new, 0.0, 0.0, t_start),
            }

        passed_any = any(
            (new_outcomes.get(it.nodeid) or {}).get("call") == "passed" for it in items
        )
        if not passed_any:
            sr = self.plugin.first_skip_reason or "no reason given"
            return {
                "verdict": "FAIL",
                "reason": "ALL_TESTS_SKIPPED",
                "nodeid": items[0].nodeid,
                "exc": "Skipped",
                "msg": f"All {len(items)} test(s) were skipped (0 executed): {sr}",
                "new_outcomes": new_outcomes,
                "old_outcomes": {},
                "compile_cache_hits": cache_hits,
                "timings_ms": _timings(t_collect, t_compile, t_new, 0.0, 0.0, t_start),
            }

        old_outcomes: dict[str, dict[str, Any]] = {}
        old_failed = False
        t_old = 0.0
        old_catch_valid = False
        old_invalid_reason = ""
        if check_head:
            t0 = time.perf_counter()
            undo_b: list[tuple[Any, ...]] = []
            old_failures: list[dict[str, str]] = []
            try:
                for live_fn, _orig_c, old_c in swaps_a:
                    live_fn.__code__ = old_c
                for mod, abs_src, tb_items, old_imps, pre_old in patches_b:
                    undo_b.extend(_apply_tier_b(mod, tb_items, pre_old, abs_src, old_imps))
                self._run_items(
                    items,
                    short_circuit=True,
                    record_tb=False,
                    fake_fail_pred=lambda exc, msg: _ks.is_absent_symbol_or_sig_error(
                        exc, msg, added_syms, added_params, added_mods
                    )[0],
                )
                old_outcomes = copy.deepcopy(self.plugin.outcomes)
                old_failed = self.plugin.phase_failed
                old_failures = list(self.plugin.failures)
            finally:
                for live_fn, orig_c, _old_c in reversed(swaps_a):
                    live_fn.__code__ = orig_c
                _restore_undo(undo_b)
            t_old = (time.perf_counter() - t0) * 1000.0

            if old_failed:
                old_catch_valid, old_invalid_reason = _ks.evaluate_old_failures(
                    old_failures, added_syms, added_params, added_mods
                )

        t0 = time.perf_counter()
        killed = 0
        mut_details: list[dict[str, Any]] = []
        for m in mutants:
            mk = m["kind"]
            was_k: bool = False
            if mk == "code":
                fn_o = m["fn"]
                try:
                    fn_o.__code__ = m["mut"]
                    self._run_items(items, short_circuit=True, record_tb=False)
                    was_k = self.plugin.phase_failed
                except Exception:
                    was_k = True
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
                except Exception:
                    was_k = True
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
                except Exception:
                    was_k = True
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

        verdict, reason = _ks.resolve_verdict(
            has_assert=has_assert,
            assert_map=assert_map,
            check_head=check_head,
            refactor=refactor,
            old_failed=old_failed,
            old_catch_valid=old_catch_valid,
            head_collection_masked=False,
            old_invalid_reason=old_invalid_reason,
            killed=killed,
            total_mut=total_mut,
            warn_on_survived=True,
            diff_kind=diff_kind,
        )

        diff_cov = ""
        diff_hit_total = -1
        guard_trace = ""
        counterfactual_diff = ""
        if verdict == "WEAK_ORACLE" and has_assert and check_head and not refactor:
            diff_cov, diff_hit_total, guard_trace = self._trace_diff_coverage(items, patches)
            counterfactual_diff = self._probe_counterfactual_diff(
                items,
                probe_targets,
                swaps_a,
                patches_b,
                all_hit=diff_cov.endswith("ALL_HIT"),
                added_syms=added_syms,
            )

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
            "diff_cov": diff_cov,
            "diff_hit_total": diff_hit_total,
            "guard_trace": guard_trace,
            "counterfactual_diff": counterfactual_diff,
            "new_outcomes": new_outcomes,
            "old_outcomes": old_outcomes,
            "compile_cache_hits": cache_hits,
            "timings_ms": _timings(t_collect, t_compile, t_new, t_old, t_mut, t_start),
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
    ignore_fake = bool(init.get("ignore_fake_short_circuit", False))
    added_syms = {str(s) for s in (init.get("added_symbols") or ())}
    added_params = {str(p) for p in (init.get("added_params") or ())}
    added_mods = {str(m) for m in (init.get("added_modules") or ())}
    fake_pred = (
        (
            lambda exc, msg: _ks.is_absent_symbol_or_sig_error(
                exc, msg, added_syms, added_params, added_mods
            )[0]
        )
        if ignore_fake
        else None
    )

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
    pl = sess.plugin
    if not items or pl.collection_errors:
        res: dict[str, Any] = {
            **sess._build_collection_error_result(t_collect, t_start),
            "ok": True,
            "collection_errors": pl.collection_errors,
            "phase_failed": True,
            "stmt": "",
            "phase": "collect",
            "outcomes": {},
            "timings_ms": {
                "collect": round(t_collect, 2),
                "run": 0.0,
                "total": round((time.perf_counter() - t_start) * 1000.0, 2),
            },
        }
    else:
        trace_patches: list[dict[str, Any]] = list(init.get("trace_patches") or ())
        force_trace = bool(init.get("force_trace", False))
        t0 = time.perf_counter()
        if force_trace and trace_patches:
            diff_cov, diff_hit_total, guard_trace = sess._trace_diff_coverage(items, trace_patches)
            t_run = (time.perf_counter() - t0) * 1000.0
            outcomes_copy = copy.deepcopy(pl.outcomes)
            phase_failed = False
            first_skip_reason = ""
            first_fail_node = None
            first_fail_loc = first_fail_stmt = first_fail_msg = first_fail_tb = ""
            first_fail_exc = first_fail_phase = None
            first_fail_locals = also_failed = returned_hint = ""
            failures_copy: list[dict[str, str]] = []
            all_skipped = False
        else:
            sess._run_items(
                items, short_circuit=short_circuit, record_tb=record_tb, fake_fail_pred=fake_pred
            )
            t_run = (time.perf_counter() - t0) * 1000.0
            outcomes_copy = copy.deepcopy(pl.outcomes)
            phase_failed = pl.phase_failed
            first_skip_reason = pl.first_skip_reason
            first_fail_node = pl.first_fail_node
            first_fail_loc = pl.first_fail_loc
            first_fail_stmt = pl.first_fail_stmt
            first_fail_exc = pl.first_fail_exc
            first_fail_msg = pl.first_fail_msg
            first_fail_tb = pl.first_fail_tb
            first_fail_locals = pl.first_fail_locals
            also_failed = pl.also_failed_summary()
            first_fail_phase = pl.first_fail_phase
            failures_copy = list(pl.failures)
            all_skipped = False
            if not phase_failed and record_tb:
                all_skipped = not any(
                    (outcomes_copy.get(it.nodeid) or {}).get("call") == "passed" for it in items
                )
            diff_cov = ""
            diff_hit_total = -1
            guard_trace = ""
            returned_hint = ""
            if (
                record_tb
                and phase_failed
                and first_fail_exc == "Failed"
                and ("DID NOT RAISE" in first_fail_msg)
            ):
                returned_hint = sess._probe_did_not_raise_return(
                    items, first_fail_node, first_fail_loc
                )
            if trace_patches and record_tb and phase_failed:
                diff_cov, diff_hit_total, guard_trace = sess._trace_diff_coverage(
                    items, trace_patches
                )
        res = {
            "ok": True,
            "collection_errors": [],
            "phase_failed": phase_failed,
            "all_skipped": all_skipped,
            "first_skip_reason": first_skip_reason,
            "nodeid": first_fail_node or (items[0].nodeid if all_skipped else ""),
            "loc": first_fail_loc,
            "stmt": first_fail_stmt,
            "returned_hint": returned_hint,
            "exc": first_fail_exc or ("Skipped" if all_skipped else ""),
            "msg": (
                first_fail_msg
                if not all_skipped
                else f"All {len(items)} test(s) were skipped (0 executed): "
                f"{first_skip_reason or 'no reason given'}"
            ),
            "tb": first_fail_tb,
            "locals_hint": first_fail_locals,
            "also_failed": also_failed,
            "diff_cov": diff_cov,
            "diff_hit_total": diff_hit_total,
            "guard_trace": guard_trace,
            "phase": first_fail_phase or "",
            "failures": failures_copy,
            "outcomes": outcomes_copy,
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
    is_standby = init.get("mode") == "standby"
    preloaded_pkgs: list[str] = []
    if is_standby:
        nd = str(init.get("neutral_dir") or ".")
        os.makedirs(nd, exist_ok=True)
        os.chdir(nd)
        _get_pytest()
        preloaded_pkgs = sorted(
            {m.split(".", 1)[0] for m, mod in sys.modules.items() if getattr(mod, "__file__", None)}
        )
    else:
        try:
            sess = HotPytestSession(
                cwd=str(init["cwd"]),
                cache_dir=str(init["cache_dir"]),
                preload_src=list(init.get("preload_src") or ()),
                preload_tests=list(init.get("preload_tests") or ()),
            )
        except Exception as exc:
            real_out.write(
                json.dumps(
                    {
                        "ready": False,
                        "pid": os.getpid(),
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                + "\n"
            )
            real_out.flush()
            return
    boot_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    ready_payload: dict[str, Any] = {
        "ready": True,
        "pid": os.getpid(),
        "boot_ms": boot_ms,
        "bound": not is_standby,
    }
    if is_standby:
        ready_payload["preloaded_pkgs"] = preloaded_pkgs
    real_out.write(json.dumps(ready_payload) + "\n")
    real_out.flush()

    while True:
        line = real_in.readline()
        if not line:
            break
        req = json.loads(line)
        cmd = req.get("cmd", "verify")
        if cmd == "exit":
            break
        if cmd == "cold_once":
            try:
                _run_cold_once(req, real_out)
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
