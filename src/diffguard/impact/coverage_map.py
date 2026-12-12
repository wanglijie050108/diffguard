"""Dynamic line-to-test mapping index powered by `coverage.py` official API."""

import json
import shlex
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

from coverage import CoverageData

from diffguard.utils import normalize_repo_path


def _clean_context_test_id(raw_context: str) -> str | None:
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


def _get_head_commit(repo_root: Path) -> str | None:
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode == 0:
        return proc.stdout.strip()
    return None


class CoverageMapIndex:
    """动态覆盖率行-测试反向索引 `(file_path, line_no) -> set[test_node_id]`。"""

    def __init__(
        self,
        line_to_tests: dict[str, dict[int, list[str]]] | None = None,
        all_tests: list[str] | None = None,
        indexed_commit: str | None = None,
    ) -> None:
        self.line_to_tests: dict[str, dict[int, list[str]]] = line_to_tests or {}
        self.all_tests: list[str] = sorted(set(all_tests or []))
        self.indexed_commit: str | None = indexed_commit

    @staticmethod
    def default_cache_path(repo_path: Path) -> Path:
        return repo_path / ".diffguard" / "cache" / "coverage_map.json"

    @classmethod
    def build_from_coverage_file(
        cls,
        cov_file: Path,
        repo_root: Path,
        all_tests: list[str] | None = None,
        indexed_commit: str | None = None,
    ) -> "CoverageMapIndex":
        """Build index using public `coverage.CoverageData.contexts_by_lineno` API."""
        cov_data = CoverageData(basename=str(cov_file))
        cov_data.read()

        resolved_root = repo_root.resolve()
        line_map: dict[str, dict[int, list[str]]] = {}
        discovered_tests: set[str] = set(all_tests or [])

        for measured_file in cov_data.measured_files():
            rel_path = normalize_repo_path(measured_file, resolved_root)
            contexts_by_line = cov_data.contexts_by_lineno(measured_file)
            if not contexts_by_line:
                continue

            per_file: dict[int, list[str]] = {}
            for line_no, raw_contexts in contexts_by_line.items():
                cleaned: set[str] = set()
                for raw_ctx in raw_contexts:
                    node_id = _clean_context_test_id(raw_ctx)
                    if node_id:
                        cleaned.add(node_id)
                        discovered_tests.add(node_id)
                if cleaned:
                    per_file[int(line_no)] = sorted(cleaned)

            if per_file:
                line_map[rel_path] = per_file

        return cls(
            line_to_tests=line_map,
            all_tests=sorted(discovered_tests),
            indexed_commit=indexed_commit,
        )

    @classmethod
    def run_and_build(
        cls,
        repo_root: Path,
        src_dir: str = "src",
        test_cmd: str = "pytest",
        cache_path: Path | None = None,
    ) -> "CoverageMapIndex":
        """Execute pytest with `--cov-context=test` and persist the line-to-test index."""
        resolved_root = repo_root.resolve()
        cov_file = resolved_root / ".diffguard" / "cache" / ".coverage.index"
        cov_file.parent.mkdir(parents=True, exist_ok=True)
        if cov_file.exists():
            cov_file.unlink()

        base_parts = shlex.split(test_cmd) if test_cmd.strip() else ["pytest"]
        if base_parts[0] == "pytest":
            cmd_prefix = [sys.executable, "-m", "pytest", *base_parts[1:]]
        else:
            cmd_prefix = base_parts

        cov_target = src_dir if (resolved_root / src_dir).exists() else "."
        cmd = [
            *cmd_prefix,
            "-p",
            "no:randomly",
            "-W",
            "ignore::pytest.PytestDeprecationWarning",
            f"--cov={cov_target}",
            "--cov-branch",
            "--cov-context=test",
            "-q",
        ]
        env = {"COVERAGE_FILE": str(cov_file)}
        import os

        full_env = {**os.environ, **env}
        # Ensure temp repo's top-level `src/` (never a package subdir like `src/click`
        # which could shadow stdlib modules like `types.py`) comes first on PYTHONPATH.
        pp_entries = [str(resolved_root)]
        top_src = resolved_root / "src"
        if top_src.is_dir():
            pp_entries.insert(0, str(top_src))
        elif "/" not in src_dir and "\\" not in src_dir and src_dir not in (".", ""):
            src_path = resolved_root / src_dir
            if src_path.is_dir() and str(src_path) not in pp_entries:
                pp_entries.insert(0, str(src_path))
        if full_env.get("PYTHONPATH"):
            pp_entries.append(full_env["PYTHONPATH"])
        full_env["PYTHONPATH"] = os.pathsep.join(pp_entries)

        proc = subprocess.run(
            cmd,
            cwd=resolved_root,
            env=full_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if not cov_file.exists():
            raise RuntimeError(
                f"Coverage indexing failed (exit={proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
            )

        collected_tests = _collect_pytest_node_ids(resolved_root, full_env)
        head_commit = _get_head_commit(resolved_root)
        index = cls.build_from_coverage_file(
            cov_file=cov_file,
            repo_root=resolved_root,
            all_tests=collected_tests,
            indexed_commit=head_commit,
        )
        target_cache = cache_path or cls.default_cache_path(resolved_root)
        index.save(target_cache)
        return index

    def lookup_tests(self, file_path: str, lines: Iterable[int]) -> set[str]:
        """Return all test node IDs that previously executed any of `lines` in `file_path`."""
        norm = normalize_repo_path(file_path)
        file_map = self.line_to_tests.get(norm, {})
        hits: set[str] = set()
        for ln in lines:
            hits.update(file_map.get(ln, []))
        return hits

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "indexed_commit": self.indexed_commit,
            "all_tests": self.all_tests,
            "line_to_tests": {
                fp: {str(ln): tests for ln, tests in lines.items()}
                for fp, lines in self.line_to_tests.items()
            },
        }
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "CoverageMapIndex":
        raw = json.loads(path.read_text(encoding="utf-8"))
        line_map = {
            fp: {int(ln): list(tests) for ln, tests in lines.items()}
            for fp, lines in raw.get("line_to_tests", {}).items()
        }
        return cls(
            line_to_tests=line_map,
            all_tests=list(raw.get("all_tests", [])),
            indexed_commit=raw.get("indexed_commit"),
        )


def _collect_pytest_node_ids(repo_root: Path, env: dict[str, str]) -> list[str]:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:randomly",
            "-W",
            "ignore::pytest.PytestDeprecationWarning",
            "--collect-only",
            "-q",
        ],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode not in (0, 5):
        return []
    node_ids: list[str] = []
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if "::" in line and not line.startswith("<"):
            parts = line.split("::", 1)
            node_ids.append(f"{normalize_repo_path(parts[0])}::{parts[1]}")
    return sorted(set(node_ids))
