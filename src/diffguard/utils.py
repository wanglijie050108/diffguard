"""Shared path normalization and repository utilities."""

import os
import re
import subprocess
import sys
from pathlib import Path

_PYTHON_PROBE_CACHE: dict[tuple[str, bool], bool] = {}


def _probe_python_interpreter(python_exe: str, require_coverage: bool) -> bool:
    cache_key = (python_exe, require_coverage)
    cached = _PYTHON_PROBE_CACHE.get(cache_key)
    if cached is not None:
        return cached

    check_stmt = "import pytest, coverage" if require_coverage else "import pytest"
    try:
        proc = subprocess.run(
            [python_exe, "-c", check_stmt],
            capture_output=True,
            timeout=5,
        )
        ok = proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    _PYTHON_PROBE_CACHE[cache_key] = ok
    return ok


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


def detect_repo_src_dir(repo_root: Path, configured_src_dir: str = "src") -> str:
    """Auto-detect the primary Python source directory when default `'src'` does not exist.

    Supports both `src/` layout (`src/<pkg>`) and flat layout (`httpx/`, `fastapi/`, `flask/`)
    by inspecting `pyproject.toml` and top-level packages so `diffguard check` works zero-config.
    """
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


def resolve_target_python(
    repo_root: Path,
    configured_python: str = "",
    *,
    require_coverage: bool = False,
) -> str:
    """Resolve the Python interpreter to run `pytest` inside `repo_root`.

    Priority:
    1. Explicit `configured_python` (`DIFFGUARD_TARGET_PYTHON` / `--target-python`).
    2. Target repository's own `.venv` or `venv` (so external third-party dependencies resolve
       even when `diffguard` itself was installed into an isolated `uv tool` / `pipx` environment).
    3. Active `VIRTUAL_ENV` environment variable if it satisfies `pytest` (+ `coverage`).
    4. Fallback to current `sys.executable`.
    """
    explicit = configured_python.strip()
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
        venv_path = Path(active_venv)
        candidates.extend(
            [
                venv_path / "Scripts" / "python.exe",
                venv_path / "bin" / "python",
            ]
        )

    current_exe = Path(sys.executable).resolve()
    for cand in candidates:
        if not cand.is_file():
            continue
        try:
            if cand.resolve() == current_exe:
                return sys.executable
        except OSError:
            pass
        if _probe_python_interpreter(str(cand), require_coverage=require_coverage):
            return str(cand)

    return sys.executable


def clean_coverage_context_test_id(raw_context: str) -> str | None:
    """Convert coverage dynamic context string (e.g. 'tests/test_a.py::test_x|run') to node ID."""
    ctx = raw_context.strip()
    if not ctx:
        return None
    if "|" in ctx:
        head, tail = ctx.rsplit("|", 1)
        if tail in ("run", "setup", "teardown", ""):
            ctx = head
    ctx = ctx.strip()
    if "::" not in ctx:
        return None
    parts = ctx.split("::", 1)
    return f"{normalize_repo_path(parts[0])}::{parts[1]}"


def normalize_repo_path(path: str | Path, repo_root: Path | None = None) -> str:
    """Normalize a file path to a POSIX-style repository-relative path.

    Handles Windows backslashes and case-insensitive drive letters cleanly so that
    paths from `git diff`, `tree-sitter`, and `coverage.py` match reliably.
    """
    raw = str(path).strip()
    if raw.startswith("a/") or raw.startswith("b/"):
        # Handle unidiff prefixes if accidentally passed directly
        if len(raw) > 2 and raw[1] == "/":
            raw = raw[2:]

    if repo_root is not None:
        resolved_root = repo_root.resolve()
        candidate = Path(raw)
        if candidate.is_absolute():
            resolved_cand = candidate.resolve()
            root_norm = os.path.normcase(str(resolved_root))
            cand_norm = os.path.normcase(str(resolved_cand))
            if cand_norm.startswith(root_norm + os.sep) or cand_norm == root_norm:
                rel = os.path.relpath(str(resolved_cand), str(resolved_root))
                return Path(rel).as_posix()
        else:
            # Relative path: strip leading `./` or `/` without stripping dotfiles like `.diffguard`
            posix = Path(raw).as_posix()
            while posix.startswith("./"):
                posix = posix[2:]
            return posix.lstrip("/")

    posix = raw.replace("\\", "/")
    while posix.startswith("./"):
        posix = posix[2:]
    return posix.lstrip("/")


def is_test_file_path(file_path: str) -> bool:
    """Return True if the normalized path looks like a pytest test file."""
    posix = normalize_repo_path(file_path)
    parts = posix.split("/")
    filename = parts[-1]
    if not filename.endswith(".py"):
        return False
    return (
        filename.startswith("test_")
        or filename.endswith("_test.py")
        or filename == "conftest.py"
        or "tests" in parts[:-1]
    )


def build_generated_test_path(file_path: str, src_dir: str = "src") -> str:
    """Build a collision-free generated pytest module path from a source file path.

    Examples:
    - `src/pricing.py` -> `tests/test_diffguard_pricing.py`
    - `src/auth/utils.py` -> `tests/test_diffguard_auth_utils.py`
    - `src/pay/utils.py` -> `tests/test_diffguard_pay_utils.py`
    """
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
    """Locate the best existing test file to evolve, or fall back to a collision-free new path.

    Prevents `test_*_ai.py` file sprawl and second-PR `git apply` conflicts by preferring:
    1. An already-committed `test_diffguard_<slug>.py` for this module;
    2. An existing test file from `selected_tests` matching `test_<stem>.py` / `<stem>_test.py`;
    3. Conventional `tests/<subpath>/test_<stem>.py` or `tests/unit/.../test_<stem>.py`.
    """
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
        # Also try stripping top package dir (e.g. `diffguard/impact` -> `impact`)
        sub_dirs.append(rel_parent.split("/", 1)[1])

    for sub in sub_dirs:
        candidates.append(f"tests/{sub}/test_{stem}.py")
        candidates.append(f"tests/unit/{sub}/test_{stem}.py")
    candidates.extend(
        [
            f"tests/test_{stem}.py",
            f"tests/unit/test_{stem}.py",
        ]
    )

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
