"""Stdlib-only helpers shared by `daemon_pool.py` and standalone `hot_worker.py`."""

from __future__ import annotations

import ast
import copy
import re
from collections.abc import Mapping, Sequence
from typing import Any

_ABSENT_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ImportError", re.compile(r"cannot import name '([^']+)'")),
    ("AttributeError", re.compile(r"has no attribute '([^']+)'")),
    ("NameError", re.compile(r"name '([^']+)' is not defined")),
)
_MOD_ERR_RE = re.compile(r"No module named '([^']+)'")
_KW_ERR_RE = re.compile(r"unexpected keyword argument '([^']+)'")
_POS_ERR_RE = re.compile(r"(takes .+ positional argument|missing \d+ required)")
_BACKTICK_RE = re.compile(r"`([^`]+)`")
_CMP_SWAPS: tuple[tuple[type[ast.cmpop], ast.cmpop, str], ...] = (
    (ast.Gt, ast.GtE(), "GtToGtE"),
    (ast.GtE, ast.Gt(), "GtEToGt"),
    (ast.Lt, ast.LtE(), "LtToLtE"),
    (ast.LtE, ast.Lt(), "LtEToLt"),
    (ast.Eq, ast.NotEq(), "EqToNotEq"),
    (ast.NotEq, ast.Eq(), "NotEqToEq"),
    (ast.IsNot, ast.Is(), "IsNotToIs"),
    (ast.Is, ast.IsNot(), "IsToIsNot"),
)


def extract_backtick_name(fake_reason: str) -> str:
    m = _BACKTICK_RE.search(fake_reason)
    return m.group(1) if m else "added symbol"


def is_absent_symbol_or_sig_error(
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
            leaf, top = mod_name.rsplit(".", 1)[-1], mod_name.split(".", 1)[0]
            if mod_name in added_modules or leaf in added_modules or top in added_modules:
                return True, f"ModuleNotFoundError missing added module `{mod_name}` on HEAD"
    for rule_exc, pat in _ABSENT_RULES:
        if exc_type == rule_exc:
            m = pat.search(exc_msg)
            if m and m.group(1) in added_symbols:
                return True, f"{rule_exc} missing added symbol `{m.group(1)}` on HEAD"
            return False, ""
    if exc_type == "TypeError":
        m = _KW_ERR_RE.search(exc_msg)
        if m and m.group(1) in added_params:
            return True, f"TypeError unexpected added kwarg `{m.group(1)}` on HEAD"
        if _POS_ERR_RE.search(exc_msg) and added_params:
            return True, f"TypeError signature mismatch on HEAD: {exc_msg[:80]}"
    return False, ""


def evaluate_old_failures(
    failures: Sequence[Mapping[str, Any]],
    added_syms: set[str],
    added_params: set[str],
    added_mods: set[str],
) -> tuple[bool, str]:
    if not failures:
        return False, ""
    for f in failures:
        if f.get("phase") == "call":
            is_fake, _ = is_absent_symbol_or_sig_error(
                str(f.get("exc") or ""),
                str(f.get("msg") or ""),
                added_syms,
                added_params,
                added_mods,
            )
            if not is_fake:
                return True, ""
    first = failures[0]
    phase, exc = str(first.get("phase") or ""), str(first.get("exc") or "")
    if phase != "call":
        return False, f"NON_CALL_PHASE_FAIL:{phase}:{exc}"
    _, fake_reason = is_absent_symbol_or_sig_error(
        exc, str(first.get("msg") or ""), added_syms, added_params, added_mods
    )
    return False, f"SIGNATURE_OR_SYMBOL_ABSENT_ON_HEAD:{fake_reason}"


def select_round_robin_mutants[T](
    patch_candidates: list[tuple[bool, str, list[T]]], max_mutants: int
) -> list[T]:
    if max_mutants <= 0:
        return []
    ordered = sorted(patch_candidates, key=lambda x: (0 if x[0] else 1, x[1]))
    queues = [list(cands) for _, _, cands in ordered if cands]
    selected: list[T] = []
    idx = 0
    while len(selected) < max_mutants and queues:
        q = queues[idx]
        selected.append(q.pop(0))
        if not q:
            queues.pop(idx)
            if queues:
                idx %= len(queues)
        else:
            idx = (idx + 1) % len(queues)
    return selected


def test_has_assertion(test_text: str, fn_name: str) -> tuple[bool, int]:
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


def _generate_mut_walk(
    tree: ast.AST,
    target_lines: set[int],
    max_mutants: int,
    start_nodes: list[tuple[ast.AST, list[tuple[str, int | None]]]] | None = None,
) -> list[tuple[str, int, str, str, str]]:
    if max_mutants <= 0:
        return []
    out: list[tuple[str, int, str, str, str]] = []

    def _follow(root: ast.AST, path: list[tuple[str, int | None]]) -> Any:
        cur: Any = root
        for fn, idx in path:
            cur = getattr(cur, fn)[idx] if idx is not None else getattr(cur, fn)
        return cur

    def _add(mt: ast.AST, ln: int, op: str, orig_s: str, mut_s: str) -> None:
        if len(out) < max_mutants:
            out.append((ast.unparse(mt), ln, op, orig_s, mut_s))

    def _walk(n: ast.AST, path: list[tuple[str, int | None]]) -> None:
        if len(out) >= max_mutants:
            return
        ln = getattr(n, "lineno", None)
        if isinstance(ln, int) and ln in target_lines:
            if isinstance(n, ast.Compare) and len(n.ops) == 1:
                for cls_t, repl_op, tag in _CMP_SWAPS:
                    if isinstance(n.ops[0], cls_t):
                        mt = copy.deepcopy(tree)
                        tgt = _follow(mt, path)
                        tgt.ops[0] = repl_op
                        _add(mt, ln, f"Compare_{tag}", ast.unparse(n), ast.unparse(tgt))
                        break
            elif isinstance(n, ast.BoolOp) and isinstance(n.op, (ast.And, ast.Or)):
                mt, tag = copy.deepcopy(tree), "AndToOr" if isinstance(n.op, ast.And) else "OrToAnd"
                tgt = _follow(mt, path)
                tgt.op = ast.Or() if isinstance(n.op, ast.And) else ast.And()
                _add(mt, ln, f"BoolOp_{tag}", ast.unparse(n), ast.unparse(tgt))
            elif isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not):
                mt, repl = copy.deepcopy(tree), copy.deepcopy(n.operand)
                parent, (fn_k, idx) = _follow(mt, path[:-1]), path[-1]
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
                _follow(mt, path).test = ast.Constant(value=True)
                _add(mt, ln, "BranchToTrue", ast.unparse(n.test), "True")
        for fn_k, val in ast.iter_fields(n):
            if isinstance(val, list):
                for i, item in enumerate(val):
                    if isinstance(item, ast.AST):
                        _walk(item, [*path, (fn_k, i)])
            elif isinstance(val, ast.AST):
                _walk(val, [*path, (fn_k, None)])

    for node, base_path in start_nodes if start_nodes is not None else [(tree, [])]:
        _walk(node, base_path)
    return out


def _is_missing_added_symbol_reason(reason: str) -> bool:
    return reason.startswith("SIGNATURE_OR_SYMBOL_ABSENT_ON_HEAD:") and (
        "missing added symbol" in reason or "missing added module" in reason
    )


def resolve_verdict(
    *,
    has_assert: bool,
    assert_map: dict[str, int],
    check_head: bool,
    refactor: bool,
    old_failed: bool,
    old_catch_valid: bool,
    head_collection_masked: bool,
    old_invalid_reason: str,
    killed: int,
    total_mut: int,
    warn_on_survived: bool = False,
    diff_kind: str = "",
) -> tuple[str, str]:
    if not has_assert:
        return "WEAK_ORACLE", f"NO_ASSERTION:{assert_map}"
    if not check_head:
        if total_mut == 0:
            return "WARN", "PURE_MUTATION_NO_APPLICABLE_MUTANTS"
        if killed == total_mut:
            return "PASS", "PURE_MUTATION_KILLED"
        return "WEAK_ORACLE", f"SURVIVED_MUTANTS:{total_mut - killed}/{total_mut}"
    if refactor:
        return (
            ("PASS", "REFACTOR_EQUIVALENT")
            if not old_failed
            else ("FAIL", "REFACTOR_BEHAVIOR_CHANGED")
        )
    if old_catch_valid:
        if warn_on_survived and killed < total_mut:
            return "WARN", f"CAUGHT_HEAD_DIFF_BUT_{total_mut - killed}_BOUNDARY_SURVIVED"
        return "PASS", "CAUGHT_HEAD_DIFF"
    if head_collection_masked:
        return "WEAK_ORACLE", old_invalid_reason
    if old_invalid_reason:
        if diff_kind == "MIXED" and _is_missing_added_symbol_reason(old_invalid_reason):
            sym = extract_backtick_name(old_invalid_reason)
            return (
                "WEAK_ORACLE",
                f"MIXED_DIFF_MODIFIED_NOT_CAUGHT ({old_invalid_reason}); "
                f"test modified existing function(s) directly without relying only on `{sym}`",
            )
        if total_mut > 0 and killed == total_mut:
            return "PASS", f"NEW_SYMBOL_MUTANTS_KILLED ({old_invalid_reason})"
        return "WEAK_ORACLE", old_invalid_reason
    return "WEAK_ORACLE", "NEW=PASS & OLD=PASS on HEAD counterfactual diff"


generate_ast_tier1_mutants = _generate_mut_walk
