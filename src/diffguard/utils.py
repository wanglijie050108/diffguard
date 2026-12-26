"""Minimal stdlib-only cross-platform utilities for DiffGuard v3.0."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

_PYTHON_PROBE_CACHE: dict[str, bool] = {}

_NON_PACKAGE_TOP_DIRS = frozenset(
    {
        ".git",
        ".github",
        ".venv",
        "venv",
        ".diffguard",
        "tests",
        "test",
        "docs",
        "doc",
        "benchmarks",
        "benchmark",
        "scripts",
        "examples",
        "build",
        "dist",
        "node_modules",
    }
)


def kill_process_tree(proc: subprocess.Popen[Any]) -> None:
    """Terminate `proc` and all descendant processes cleanly on Windows and POSIX."""
    pid = proc.pid
    if pid is not None:
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    check=False,
                    capture_output=True,
                    timeout=5,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except (OSError, subprocess.SubprocessError):
                pass
        else:
            killpg_fn = getattr(os, "killpg", None)
            getpgid_fn = getattr(os, "getpgid", None)
            sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
            if killpg_fn is not None:
                try:
                    pgid = getpgid_fn(pid) if getpgid_fn is not None else pid
                    killpg_fn(pgid, sigkill)
                except OSError:
                    try:
                        killpg_fn(pid, sigkill)
                    except OSError:
                        pass

    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass

    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass

    try:
        proc.wait(timeout=2)
    except (OSError, subprocess.SubprocessError):
        pass


def _probe_python_interpreter(python_exe: str) -> bool:
    cached = _PYTHON_PROBE_CACHE.get(python_exe)
    if cached is not None:
        return cached
    kwargs: dict[str, Any] = {"capture_output": True, "timeout": 5}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run([python_exe, "-c", "import pytest"], **kwargs)
        ok = proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    _PYTHON_PROBE_CACHE[python_exe] = ok
    return ok


def resolve_target_python(repo_root: Path, configured_python: str = "") -> str:
    """Resolve the Python interpreter used to execute pytest inside `repo_root`."""
    explicit = (configured_python or os.environ.get("DIFFGUARD_TARGET_PYTHON", "")).strip()
    if explicit:
        return explicit

    resolved_root = repo_root.resolve()
    candidates = [
        resolved_root / ".venv" / "Scripts" / "python.exe",
        resolved_root / ".venv" / "bin" / "python",
        resolved_root / "venv" / "Scripts" / "python.exe",
        resolved_root / "venv" / "bin" / "python",
    ]
    active_venv = os.environ.get("VIRTUAL_ENV", "").strip()
    if active_venv:
        vp = Path(active_venv)
        candidates.extend([vp / "Scripts" / "python.exe", vp / "bin" / "python"])

    current_exe = Path(sys.executable).resolve()
    for cand in candidates:
        if not cand.is_file():
            continue
        try:
            if cand.resolve() == current_exe:
                return sys.executable
        except OSError:
            pass
        if _probe_python_interpreter(str(cand)):
            return str(cand)

    return sys.executable


def _has_src_token(value: object, *, allow_prefix: bool = False) -> bool:
    items = [value] if isinstance(value, str) else (value if isinstance(value, list) else [])
    for item in items:
        if isinstance(item, str):
            norm = item.strip().replace("\\", "/").lstrip("./").rstrip("/")
            if norm == "src" or (allow_prefix and norm.startswith("src/")):
                return True
    return False


def is_src_layout_root(repo_root: Path) -> bool:
    """Return True when `repo_root/src` is a packaging layout root rather than an import pkg."""
    resolved = repo_root.resolve()
    if not (resolved / "src").is_dir():
        return False
    if not (resolved / "src" / "__init__.py").is_file():
        return True
    pyproject = resolved / "pyproject.toml"
    if pyproject.is_file():
        import tomllib

        try:
            tool = tomllib.loads(pyproject.read_text(encoding="utf-8", errors="replace")).get(
                "tool"
            )
        except (OSError, tomllib.TOMLDecodeError):
            tool = None
        if isinstance(tool, dict):
            pt = tool.get("pytest")
            st = tool.get("setuptools")
            ht = tool.get("hatch")
            po = tool.get("poetry")
            pt_d: dict[str, Any] = pt if isinstance(pt, dict) else {}
            st_d: dict[str, Any] = st if isinstance(st, dict) else {}
            ht_d: dict[str, Any] = ht if isinstance(ht, dict) else {}
            po_d: dict[str, Any] = po if isinstance(po, dict) else {}
            if (
                _has_src_token(pt_d.get("pythonpath"))
                or _has_src_token((pt_d.get("ini_options") or {}).get("pythonpath"))
                or _has_src_token(((st_d.get("packages") or {}).get("find") or {}).get("where"))
                or any(_has_src_token(v) for v in (st_d.get("package-dir") or {}).values())
                or _has_src_token(
                    (((ht_d.get("build") or {}).get("targets") or {}).get("wheel") or {}).get(
                        "packages"
                    ),
                    allow_prefix=True,
                )
                or any(
                    isinstance(e, dict) and _has_src_token(e.get("from"))
                    for e in (po_d.get("packages") or [])
                )
            ):
                return True
    for cfg_name in ("pytest.ini", "setup.cfg"):
        cfg_file = resolved / cfg_name
        if cfg_file.is_file():
            txt = cfg_file.read_text(encoding="utf-8", errors="replace")
            if re.search(r"^\s*pythonpath\s*=\s*.*\bsrc\b", txt, re.MULTILINE) or (
                cfg_name == "setup.cfg" and re.search(r"^\s*=\s*src\s*$", txt, re.MULTILINE)
            ):
                return True
    return False


def detect_repo_src_dir(repo_root: Path, configured_src_dir: str = "src") -> str:
    """Auto-detect the primary Python source dir (`src/` or flat package layout)."""
    resolved = repo_root.resolve()
    clean_cfg = configured_src_dir.strip()
    if clean_cfg and clean_cfg != "src":
        return clean_cfg
    if (resolved / "src").is_dir():
        return "src"

    pyproject = resolved / "pyproject.toml"
    if pyproject.is_file():
        import tomllib

        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8", errors="replace"))
        except (OSError, tomllib.TOMLDecodeError):
            data = {}

        tool = data.get("tool") or {}
        if isinstance(tool, dict):
            cov_src = ((tool.get("coverage") or {}).get("run") or {}).get("source")
            if isinstance(cov_src, list):
                for item in cov_src:
                    s = str(item).strip().strip("/")
                    if s and s not in {"tests", "test", "."} and (resolved / s).is_dir():
                        return s

            hatch_pkgs = (
                (((tool.get("hatch") or {}).get("build") or {}).get("targets") or {})
                .get("wheel", {})
                .get("packages")
            )
            if isinstance(hatch_pkgs, list):
                for item in hatch_pkgs:
                    s = str(item).strip().strip("/")
                    if s and (resolved / s).is_dir():
                        return s

        proj_name = (data.get("project") or {}).get("name")
        if isinstance(proj_name, str) and proj_name.strip():
            norm_pkg = re.sub(r"[-_.]+", "_", proj_name.strip()).lower()
            for child in resolved.iterdir():
                if (
                    child.is_dir()
                    and re.sub(r"[-_.]+", "_", child.name).lower() == norm_pkg
                    and (child / "__init__.py").is_file()
                ):
                    return child.name

    pkg_dirs = [
        child.name
        for child in sorted(resolved.iterdir(), key=lambda p: p.name)
        if child.is_dir()
        and not child.name.startswith(".")
        and not child.name.endswith(".egg-info")
        and child.name.lower() not in _NON_PACKAGE_TOP_DIRS
        and (child / "__init__.py").is_file()
    ]
    if len(pkg_dirs) == 1:
        return pkg_dirs[0]

    return clean_cfg or "src"


def normalize_repo_path(path: str | Path, repo_root: Path | None = None) -> str:
    """Normalize a file path to a POSIX-style repository-relative path."""
    raw = str(path).strip()
    if len(raw) > 2 and raw[1] == "/" and raw[0] in ("a", "b"):
        raw = raw[2:]

    if repo_root is not None:
        resolved_root = repo_root.resolve()
        candidate = Path(raw)
        if candidate.is_absolute():
            resolved_cand = candidate.resolve()
            root_norm = os.path.normcase(str(resolved_root))
            cand_norm = os.path.normcase(str(resolved_cand))
            if cand_norm.startswith(root_norm + os.sep) or cand_norm == root_norm:
                return Path(os.path.relpath(str(resolved_cand), str(resolved_root))).as_posix()
        else:
            posix = Path(raw).as_posix()
            while posix.startswith("./"):
                posix = posix[2:]
            return posix.lstrip("/")

    posix = raw.replace("\\", "/")
    while posix.startswith("./"):
        posix = posix[2:]
    return posix.lstrip("/")


def build_generated_test_path(file_path: str, src_dir: str = "src") -> str:
    """Build a collision-free generated pytest module path from a source file path."""
    norm = normalize_repo_path(file_path)
    stem_path = norm[:-3] if norm.endswith(".py") else norm
    norm_src = normalize_repo_path(src_dir).strip("/")
    rel = stem_path
    if norm_src and norm_src != "." and stem_path.startswith(f"{norm_src}/"):
        rel = stem_path[len(norm_src) + 1 :]
    elif norm_src != "src" and stem_path.startswith("src/"):
        rel = stem_path[4:]
    slug = re.sub(r"[^0-9a-zA-Z_]+", "_", rel).strip("_") or "module"
    return f"tests/test_diffguard_{slug}.py"


def resolve_target_test_path(
    repo_root: Path,
    source_file_path: str,
    src_dir: str = "src",
    selected_tests: list[str] | None = None,
    max_existing_chars: int = 28_000,
) -> str:
    """Locate the best existing test file to evolve, or fall back to a collision-free path."""
    resolved_root = repo_root.resolve()
    fallback_gen = build_generated_test_path(source_file_path, src_dir)
    if (resolved_root / fallback_gen).is_file():
        return fallback_gen

    norm_src_file = normalize_repo_path(source_file_path)
    stem = Path(norm_src_file).stem
    if not stem or stem == "__init__":
        return fallback_gen

    expected_names = {f"test_{stem}.py", f"{stem}_test.py"}
    candidates: list[str] = []
    if selected_tests:
        for node_id in selected_tests:
            test_file = normalize_repo_path(node_id.split("::", 1)[0])
            if Path(test_file).name in expected_names and test_file not in candidates:
                candidates.append(test_file)

    norm_src_dir = normalize_repo_path(src_dir).strip("/")
    rel_inside_src = norm_src_file
    if norm_src_dir and norm_src_dir != "." and norm_src_file.startswith(f"{norm_src_dir}/"):
        rel_inside_src = norm_src_file[len(norm_src_dir) + 1 :]
    elif norm_src_file.startswith("src/"):
        rel_inside_src = norm_src_file[4:]

    rel_parent = Path(rel_inside_src).parent.as_posix()
    sub_dirs = [rel_parent] if rel_parent != "." else []
    if rel_parent != "." and "/" in rel_parent:
        sub_dirs.append(rel_parent.split("/", 1)[1])

    for sub in sub_dirs:
        candidates.append(f"tests/{sub}/test_{stem}.py")
        candidates.append(f"tests/unit/{sub}/test_{stem}.py")
    candidates.extend([f"tests/test_{stem}.py", f"tests/unit/test_{stem}.py"])

    seen: set[str] = set()
    for cand in candidates:
        norm_cand = normalize_repo_path(cand)
        if norm_cand in seen:
            continue
        seen.add(norm_cand)
        abs_cand = resolved_root / norm_cand
        if abs_cand.is_file():
            try:
                size = abs_cand.stat().st_size
            except OSError:
                continue
            if size <= max_existing_chars:
                return norm_cand

    return fallback_gen
