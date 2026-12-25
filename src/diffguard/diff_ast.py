"""Minimal git diff + AST tier classifier + environment fingerprint for DiffGuard v3.0."""

from __future__ import annotations

import ast
import hashlib
import re
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

ReplacementTier = Literal["A", "B", "C", "NONE"]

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
_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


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
        }


@dataclass
class RepoDiffAnalysis:
    repo_path: Path
    base_ref: str
    tier: ReplacementTier
    env_fingerprint: str
    patches: list[FilePatchPlan] = field(default_factory=list)
    changed_src_files: list[str] = field(default_factory=list)
    changed_test_files: list[str] = field(default_factory=list)
    added_test_nodeids: list[str] = field(default_factory=list)
    added_symbols: list[str] = field(default_factory=list)
    added_params: list[str] = field(default_factory=list)
    added_modules: list[str] = field(default_factory=list)
    runtime_config_changed: bool = False
    reasons: list[str] = field(default_factory=list)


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


def _git_show(repo_path: Path, ref: str, rel_path: str) -> str | None:
    proc = _git(repo_path, "show", f"{ref}:{rel_path}")
    return proc.stdout if proc.returncode == 0 else None


def _is_test_file(rel_path: str) -> bool:
    name = Path(rel_path.replace("\\", "/")).name
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _is_leaf_test_module(rel_path: str) -> bool:
    name = Path(rel_path.replace("\\", "/")).name
    return name != "conftest.py" and _is_test_file(rel_path)


def _runtime_pyproject_digest(text: str) -> str:
    try:
        data = tomllib.loads(text)
    except Exception:
        return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()
    relevant = {
        "project": data.get("project"),
        "pytest": (data.get("tool") or {}).get("pytest")
        if isinstance(data.get("tool"), dict)
        else None,
    }
    return hashlib.sha256(repr(relevant).encode("utf-8")).hexdigest()


def compute_env_fingerprint(repo_path: Path, base_ref: str = "HEAD") -> str:
    """Hash HEAD + base_ref + dirty/untracked non-leaf-test Python files + runtime pyproject."""
    resolved = repo_path.resolve()
    digest = hashlib.sha256()
    head_proc = _git(resolved, "rev-parse", "--verify", "--quiet", "HEAD")
    base_proc = _git(resolved, "rev-parse", "--verify", "--quiet", base_ref)
    digest.update(head_proc.stdout.strip().encode("utf-8"))
    digest.update(b"\x00")
    digest.update(base_proc.stdout.strip().encode("utf-8"))
    digest.update(b"\x00")

    status_proc = _git(resolved, "status", "--porcelain", "-z", "--untracked-files=all")
    entries = [e for e in status_proc.stdout.split("\x00") if e]
    paths: set[str] = set()
    for entry in entries:
        if len(entry) < 4:
            continue
        raw_path = entry[3:]
        if " -> " in raw_path:
            raw_path = raw_path.split(" -> ", 1)[1]
        norm = raw_path.replace("\\", "/").lstrip("./")
        if _is_leaf_test_module(norm):
            continue
        if norm.endswith(".py") or norm in ("pyproject.toml", "uv.lock"):
            paths.add(norm)

    for norm in sorted(paths):
        abs_p = resolved / norm
        if not abs_p.is_file():
            digest.update(norm.encode("utf-8"))
            digest.update(b"\x1fDELETED\x00")
            continue
        raw_bytes = abs_p.read_bytes()
        if norm == "pyproject.toml":
            old_cfg = _git_show(resolved, base_ref, norm) or ""
            old_h = _runtime_pyproject_digest(old_cfg)
            new_h = _runtime_pyproject_digest(raw_bytes.decode("utf-8", errors="replace"))
            if new_h == old_h:
                continue
            digest.update(norm.encode("utf-8"))
            digest.update(b"\x1f")
            digest.update(new_h.encode("utf-8"))
            digest.update(b"\x00")
            continue
        digest.update(norm.encode("utf-8"))
        digest.update(b"\x1f")
        digest.update(hashlib.sha256(raw_bytes).hexdigest().encode("utf-8"))
        digest.update(b"\x00")
    return digest.hexdigest()[:24]


def _parse_module_parts(
    src: str, filename: str
) -> tuple[
    list[tuple[str, str]],
    dict[str, tuple[list[str], list[str], list[str], list[str]]],
    dict[tuple[str | None, str], ast.FunctionDef | ast.AsyncFunctionDef],
]:
    tree = ast.parse(src, filename=filename)
    top_stmts: list[tuple[str, str]] = []
    classes: dict[str, tuple[list[str], list[str], list[str], list[str]]] = {}
    funcs: dict[tuple[str | None, str], ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for stmt in tree.body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            top_stmts.append(("import", ast.unparse(stmt)))
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs[(None, stmt.name)] = stmt
        elif isinstance(stmt, ast.ClassDef):
            non_method: list[str] = []
            for sub in stmt.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    funcs[(stmt.name, sub.name)] = sub
                elif not (
                    isinstance(sub, ast.Expr)
                    and isinstance(sub.value, ast.Constant)
                    and isinstance(sub.value.value, str)
                ):
                    non_method.append(ast.unparse(sub))
            classes[stmt.name] = (
                [ast.unparse(b) for b in stmt.bases],
                [ast.unparse(k) for k in stmt.keywords],
                [ast.unparse(d) for d in stmt.decorator_list],
                non_method,
            )
        elif not (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            top_stmts.append((type(stmt).__name__, ast.unparse(stmt)))
    return top_stmts, classes, funcs


def _compile_fn_code_info(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    cls_name: str | None,
    filename: str,
) -> tuple[tuple[str, ...], int]:
    fn_ast = ast.parse(ast.unparse(node), filename=filename).body[0]
    mod_body: list[ast.stmt]
    if cls_name is not None:
        mod_body = [
            ast.ClassDef(
                name=cls_name,
                bases=[],
                keywords=[],
                body=[fn_ast],
                decorator_list=[],
                type_params=[],
            )
        ]
    else:
        mod_body = [fn_ast]
    wrap = ast.fix_missing_locations(ast.Module(body=mod_body, type_ignores=[]))
    code = compile(wrap, filename, "exec")
    if cls_name is not None:
        cls_code = next(
            c for c in code.co_consts if isinstance(c, type(code)) and c.co_name == cls_name
        )
        fn_code = next(
            c for c in cls_code.co_consts if isinstance(c, type(code)) and c.co_name == node.name
        )
    else:
        fn_code = next(
            c for c in code.co_consts if isinstance(c, type(code)) and c.co_name == node.name
        )
    return fn_code.co_freevars, fn_code.co_flags & _ASYNC_GEN_CORO_MASK


def _has_zero_arg_super(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if (
            isinstance(sub, ast.Call)
            and isinstance(sub.func, ast.Name)
            and sub.func.id == "super"
            and len(sub.args) == 0
        ):
            return True
    return False


def _added_lines_for_file(repo_path: Path, base_ref: str, rel_path: str, staged: bool) -> list[int]:
    args = ["diff", "-U0"]
    if staged:
        args.append("--cached")
    args.extend([base_ref, "--", rel_path])
    proc = _git(repo_path, *args)
    lines: list[int] = []
    for match in _HUNK_HEADER_RE.finditer(proc.stdout):
        start = int(match.group(1))
        count = int(match.group(2)) if match.group(2) is not None else 1
        if count > 0:
            lines.extend(range(start, start + count))
    return lines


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
            start = min((d.lineno for d in stmt.decorator_list), default=stmt.lineno)
            spans.append((start, int(stmt.end_lineno or stmt.lineno), f"{norm_path}::{stmt.name}"))
        elif isinstance(stmt, ast.ClassDef):
            for sub in stmt.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub.name.startswith(
                    "test_"
                ):
                    start = min((d.lineno for d in sub.decorator_list), default=sub.lineno)
                    end = int(sub.end_lineno or sub.lineno)
                    spans.append((start, end, f"{norm_path}::{stmt.name}::{sub.name}"))
    return spans


def _extract_added_test_nodeids(
    repo_path: Path, base_ref: str, test_files: list[str], staged: bool
) -> list[str]:
    nodeids: list[str] = []
    seen: set[str] = set()
    for tf in test_files:
        abs_tf = repo_path / tf
        if not abs_tf.is_file():
            continue
        src = abs_tf.read_text(encoding="utf-8", errors="replace")
        spans = _extract_test_func_spans(src, tf)
        if _git(repo_path, "cat-file", "-e", f"{base_ref}:{tf}").returncode != 0:
            for _, _, nid in spans:
                if nid not in seen:
                    seen.add(nid)
                    nodeids.append(nid)
            continue
        added = _added_lines_for_file(repo_path, base_ref, tf, staged=staged)
        for ln in added:
            for start, end, nid in spans:
                if start <= ln <= end and nid not in seen:
                    seen.add(nid)
                    nodeids.append(nid)
    return nodeids


def _module_identifiers(rel_path: str, repo_path: Path) -> set[str]:
    norm = rel_path.replace("\\", "/")
    mod_rel = norm[:-3] if norm.endswith(".py") else norm
    parts = mod_rel.split("/")
    if parts and parts[0] == "src" and (repo_path / "src").is_dir():
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    out: set[str] = set()
    if parts:
        out.add(".".join(parts))
        out.add(parts[-1])
        out.add(parts[0])
    return {x for x in out if x}


def analyze_repo_diff(
    repo_path: Path,
    *,
    base_ref: str = "HEAD",
    staged: bool = False,
) -> RepoDiffAnalysis:
    """Classify working-tree/staged changes into Tier A / B / C under Ruling 4."""
    resolved = repo_path.resolve()
    env_fp = compute_env_fingerprint(resolved, base_ref=base_ref)
    diff_args = ["diff", "--no-renames", "--name-status"]
    if staged:
        diff_args.append("--cached")
    diff_args.append(base_ref)
    proc = _git(resolved, *diff_args)

    changed_src: list[str] = []
    changed_tests: list[str] = []
    runtime_cfg_changed = False
    reasons: list[str] = []

    for raw_line in proc.stdout.splitlines():
        parts = raw_line.split("\t")
        if len(parts) < 2:
            continue
        rel = parts[-1].replace("\\", "/")
        if rel == "uv.lock":
            runtime_cfg_changed = True
            reasons.append("uv.lock changed")
            continue
        if rel == "pyproject.toml":
            old_cfg = _git_show(resolved, base_ref, rel) or ""
            abs_cfg = resolved / rel
            new_cfg = (
                abs_cfg.read_text(encoding="utf-8", errors="replace") if abs_cfg.is_file() else ""
            )
            if _runtime_pyproject_digest(old_cfg) != _runtime_pyproject_digest(new_cfg):
                runtime_cfg_changed = True
                reasons.append("pyproject.toml runtime section changed")
            continue
        if not rel.endswith(".py"):
            continue
        if _is_leaf_test_module(rel):
            if rel not in changed_tests:
                changed_tests.append(rel)
        elif not rel.endswith("conftest.py") and "/tests/" not in f"/{rel}":
            if rel not in changed_src:
                changed_src.append(rel)

    if not staged:
        untracked = _git(resolved, "ls-files", "--others", "--exclude-standard", "--", "*.py")
        for raw_u in untracked.stdout.splitlines():
            norm_u = raw_u.replace("\\", "/")
            if _is_leaf_test_module(norm_u) and norm_u not in changed_tests:
                changed_tests.append(norm_u)
            elif norm_u.endswith(".py") and norm_u not in changed_src and not _is_test_file(norm_u):
                changed_src.append(norm_u)

    changed_src.sort()
    changed_tests.sort()
    added_nodeids = _extract_added_test_nodeids(resolved, base_ref, changed_tests, staged=staged)

    if not changed_src and not runtime_cfg_changed:
        return RepoDiffAnalysis(
            repo_path=resolved,
            base_ref=base_ref,
            tier="NONE",
            env_fingerprint=env_fp,
            changed_src_files=[],
            changed_test_files=changed_tests,
            added_test_nodeids=added_nodeids,
            reasons=reasons or ["NO_SOURCE_DIFF"],
        )

    patches: list[FilePatchPlan] = []
    added_symbols: set[str] = set()
    added_params: set[str] = set()
    added_modules: set[str] = set()
    overall_tier: ReplacementTier = "C" if runtime_cfg_changed else "A"

    for sf in changed_src:
        old_s = _git_show(resolved, base_ref, sf)
        abs_sf = resolved / sf
        new_s = abs_sf.read_text(encoding="utf-8", errors="replace") if abs_sf.is_file() else None
        old_exists = old_s is not None
        new_exists = new_s is not None
        ch_lines = _added_lines_for_file(resolved, base_ref, sf, staged=staged)

        if not old_exists or not new_exists:
            overall_tier = "C"
            mut_targets_new: list[dict[str, str | None]] = []
            if not old_exists and new_s is not None:
                added_modules.update(_module_identifiers(sf, resolved))
                ch_lines = list(range(1, len(new_s.splitlines()) + 1))
                try:
                    _, cls_new, fn_new = _parse_module_parts(new_s, sf)
                except SyntaxError:
                    cls_new, fn_new = {}, {}
                added_symbols.update(cls_new.keys())
                for c_new, f_new in sorted(fn_new.keys(), key=lambda x: (x[0] or "", x[1])):
                    added_symbols.add(f_new)
                    mut_targets_new.append({"cls": c_new, "name": f_new})
            reasons.append(f"{sf}:NEW_OR_DELETED_MODULE")
            patches.append(
                FilePatchPlan(
                    src_file=sf,
                    tier="C",
                    old_src=old_s or "",
                    new_src=new_s or "",
                    old_exists=old_exists,
                    new_exists=new_exists,
                    changed_lines=ch_lines,
                    mutant_targets=mut_targets_new,
                    reasons=["NEW_OR_DELETED_MODULE"],
                )
            )
            continue

        assert old_s is not None and new_s is not None
        try:
            top_o, cls_o, fn_o = _parse_module_parts(old_s, sf)
            top_n, cls_n, fn_n = _parse_module_parts(new_s, sf)
        except SyntaxError as exc:
            overall_tier = "C"
            reasons.append(f"{sf}:SYNTAX_ERROR({exc.msg})")
            patches.append(
                FilePatchPlan(
                    src_file=sf,
                    tier="C",
                    old_src=old_s,
                    new_src=new_s,
                    old_exists=True,
                    new_exists=True,
                    changed_lines=ch_lines,
                    reasons=[f"SYNTAX_ERROR({exc.msg})"],
                )
            )
            continue

        file_tier: Literal["A", "B", "C"] = "A"
        file_reasons: list[str] = []
        old_imps = [s for k, s in top_o if k == "import" and (k, s) not in set(top_n)]

        if top_o != top_n:
            sym_diff = set(top_o) ^ set(top_n)
            non_imp = sorted({k for k, _ in sym_diff if k != "import"})
            if non_imp:
                file_tier = "C"
                file_reasons.append(f"TOP_EXEC({','.join(non_imp)})")
            else:
                file_tier = "B"
                file_reasons.append("TOP_IMPORT_CHANGED")

        for cname in sorted(set(cls_o) | set(cls_n)):
            if cls_o.get(cname) != cls_n.get(cname):
                file_tier = "C"
                file_reasons.append(f"CLASS_BODY_OR_HEADER({cname})")
                if cname not in cls_o:
                    added_symbols.add(cname)

        funcs_a: list[dict[str, str | None]] = []
        items_b: list[dict[str, str | None]] = []
        mut_targets: list[dict[str, str | None]] = []

        for fk in sorted(set(fn_o) | set(fn_n), key=lambda x: (x[0] or "", x[1])):
            cls_name, fn_name = fk
            label = f"{cls_name}.{fn_name}" if cls_name else fn_name
            if fk not in fn_o:
                decs_n = [ast.unparse(d) for d in fn_n[fk].decorator_list]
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
            elif fk not in fn_n:
                if file_tier == "A":
                    file_tier = "B"
                items_b.append({"cls": cls_name, "name": fn_name, "action": "set"})
                file_reasons.append(f"DEL_FN({label})")
            elif ast.unparse(fn_o[fk]) != ast.unparse(fn_n[fk]):
                no, nn = fn_o[fk], fn_n[fk]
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

        reasons.extend(f"{sf}:{r}" for r in file_reasons)
        patches.append(
            FilePatchPlan(
                src_file=sf,
                tier=file_tier,
                old_src=old_s,
                new_src=new_s,
                old_exists=True,
                new_exists=True,
                changed_lines=ch_lines,
                tier_a_funcs=funcs_a,
                tier_b_items=items_b,
                old_added_imports=old_imps,
                mutant_targets=mut_targets,
                reasons=file_reasons,
            )
        )

    return RepoDiffAnalysis(
        repo_path=resolved,
        base_ref=base_ref,
        tier=overall_tier,
        env_fingerprint=env_fp,
        patches=patches,
        changed_src_files=changed_src,
        changed_test_files=changed_tests,
        added_test_nodeids=added_nodeids,
        added_symbols=sorted(added_symbols),
        added_params=sorted(added_params),
        added_modules=sorted(added_modules),
        runtime_config_changed=runtime_cfg_changed,
        reasons=reasons,
    )
