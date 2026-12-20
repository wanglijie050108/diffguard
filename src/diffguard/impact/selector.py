"""Hybrid dynamic + static RTS test selector with safety fallback rules."""

import subprocess
from pathlib import Path
from typing import Literal

from diffguard.impact.call_graph import CallGraphEngine
from diffguard.impact.coverage_map import CoverageMapIndex
from diffguard.models.diff import ChangeType, FileDiff
from diffguard.models.graph import ImpactResult, SelectionReason


def _resolve_commit_sha(repo_path: Path, ref: str) -> str | None:
    if not ref or not (repo_path / ".git").exists():
        return None
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        cwd=repo_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _count_commit_lag(repo_path: Path, indexed_commit: str, head_ref: str) -> int | None:
    proc = subprocess.run(
        ["git", "rev-list", "--count", f"{indexed_commit}..{head_ref}"],
        cwd=repo_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        return None
    try:
        return int(proc.stdout.strip())
    except ValueError:
        return None


def _expand_parametrized_node_id(
    node_id: str,
    all_tests: list[str],
    all_tests_set: set[str],
    allow_uncollected: bool = False,
) -> list[str]:
    """Expand unparametrized static test node IDs to collected pytest parametrized IDs.

    When an authoritative `pytest --collect-only` list is present (`all_tests` non-empty)
    and `allow_uncollected` is False, uncollected/deselected IDs are dropped so pytest
    never exits with code 4 (`ERROR: not found`).
    """
    if node_id in all_tests_set:
        return [node_id]
    prefix = f"{node_id}["
    expanded = [t for t in all_tests if t.startswith(prefix)]
    if expanded:
        return expanded
    if allow_uncollected or not all_tests_set:
        return [node_id]
    return []


class ImpactSelector:
    """动静结合精准选测引擎：动态行级映射为主 + 静态反向 BFS 为辅 + 三条高危兜底全量回退。"""

    def __init__(
        self,
        call_graph: CallGraphEngine,
        coverage_index: CoverageMapIndex | None = None,
        max_bfs_depth: int = 4,
        max_index_commit_lag: int = 50,
    ) -> None:
        self.call_graph = call_graph
        self.coverage_index = coverage_index
        self.max_bfs_depth = max_bfs_depth
        self.max_index_commit_lag = max_index_commit_lag

    def select(
        self,
        repo_path: Path,
        file_diffs: list[FileDiff],
        head_ref: str = "HEAD",
        *,
        working_tree: bool = False,
        staged: bool = False,
        allow_static_cold_start: bool = False,
        static_only: bool = False,
    ) -> ImpactResult:
        """Select minimal regression test subset or fall back safely to full suite."""
        eff_static_only = allow_static_cold_start or static_only
        all_tests = self._gather_all_tests()
        all_tests_set = set(all_tests)
        total_tests = len(all_tests)

        lag_ref = "HEAD" if (working_tree or staged) else head_ref
        fallback_reason = self._check_fallback_conditions(
            repo_path,
            file_diffs,
            lag_ref,
            allow_static_cold_start=eff_static_only,
        )
        if fallback_reason is not None:
            reasons = [
                SelectionReason(
                    test_node_id=tid,
                    source="fallback_full_run",
                    matched_symbol=fallback_reason,
                    hop_distance=0,
                )
                for tid in all_tests
            ]
            return ImpactResult(
                selected_tests=all_tests,
                selection_reasons=reasons,
                total_tests_in_repo=total_tests,
                fallback_full_run=True,
                fallback_reason=fallback_reason,
                recall_confidence="FALLBACK_FULL",
                reduction_ratio=0.0,
            )

        reasons_by_test: dict[str, SelectionReason] = {}

        # 1. Directly modified test files/functions
        for fd in file_diffs:
            if not fd.is_test_file or fd.change_type == ChangeType.DELETED:
                continue
            matched_test_sym = False
            for sym in fd.changed_symbols:
                if sym.symbol_name.split(".")[-1].startswith("test_"):
                    qual_id = (
                        sym.symbol_name.replace(".", "::")
                        if "." in sym.symbol_name
                        else sym.symbol_name
                    )
                    node_id = f"{fd.file_path}::{qual_id}"
                    for expanded in _expand_parametrized_node_id(
                        node_id, all_tests, all_tests_set, allow_uncollected=True
                    ):
                        reasons_by_test.setdefault(
                            expanded,
                            SelectionReason(
                                test_node_id=expanded,
                                source="direct_test_diff",
                                matched_symbol=node_id,
                                hop_distance=0,
                            ),
                        )
                    matched_test_sym = True
            if not matched_test_sym:
                # Test helper or fixture inside test file changed -> include all tests in that file
                prefix = f"{fd.file_path}::"
                for tid in all_tests:
                    if tid.startswith(prefix):
                        reasons_by_test.setdefault(
                            tid,
                            SelectionReason(
                                test_node_id=tid,
                                source="direct_test_diff",
                                matched_symbol=fd.file_path,
                                hop_distance=0,
                            ),
                        )

        # 2. Dynamic coverage line-to-test lookup (hunk-mapped to base lines when needed)
        if self.coverage_index is not None:
            idx_commit = self.coverage_index.indexed_commit
            head_sha = (
                None
                if (working_tree or staged or not idx_commit)
                else _resolve_commit_sha(repo_path, head_ref)
            )
            use_base_mapping = bool(idx_commit) and (
                working_tree or staged or (head_sha is not None and head_sha != idx_commit)
            )

            for fd in file_diffs:
                if fd.is_test_file:
                    continue
                if use_base_mapping:
                    if fd.change_type == ChangeType.ADDED:
                        target_lines = []
                    elif fd.base_lookup_lines:
                        target_lines = sorted(set(fd.base_lookup_lines))
                    else:
                        target_lines = sorted(set(fd.deleted_lines) | set(fd.added_lines))
                else:
                    target_lines = sorted(set(fd.added_lines) | set(fd.deleted_lines))

                if not target_lines:
                    continue
                hits = self.coverage_index.lookup_tests(fd.file_path, target_lines)
                for tid in sorted(hits):
                    reasons_by_test.setdefault(
                        tid,
                        SelectionReason(
                            test_node_id=tid,
                            source="dynamic_coverage",
                            matched_symbol=fd.file_path,
                            hop_distance=0,
                        ),
                    )

        # 3. Static call-graph reverse BFS (essential for newly added / uncovered functions)
        seed_nodes: list[str] = []
        for fd in file_diffs:
            if fd.is_test_file:
                continue
            for sym in fd.changed_symbols:
                seed_nodes.append(f"{fd.file_path}::{sym.symbol_name}")

        bfs_hits = self.call_graph.reverse_bfs(seed_nodes, max_depth=self.max_bfs_depth)
        for tid, (matched_sym, hops) in sorted(bfs_hits.items()):
            for expanded in _expand_parametrized_node_id(tid, all_tests, all_tests_set):
                reasons_by_test.setdefault(
                    expanded,
                    SelectionReason(
                        test_node_id=expanded,
                        source="static_call_graph",
                        matched_symbol=matched_sym,
                        hop_distance=hops,
                    ),
                )

        # 4. In `--static-only` cold-start mode (no dynamic index), also include co-named unit
        # test modules (`test_<stem>.py` / `<stem>_test.py`) so indirect/fixture dispatch is caught.
        if eff_static_only and self.coverage_index is None:
            for fd in file_diffs:
                if fd.is_test_file or fd.change_type == ChangeType.DELETED:
                    continue
                stem = Path(fd.file_path).stem
                if not stem or stem == "__init__":
                    continue
                matching_names = {f"test_{stem}.py", f"{stem}_test.py"}
                for tid in all_tests:
                    test_mod = Path(tid.split("::", 1)[0]).name
                    if test_mod in matching_names:
                        reasons_by_test.setdefault(
                            tid,
                            SelectionReason(
                                test_node_id=tid,
                                source="filename_convention",
                                matched_symbol=fd.file_path,
                                hop_distance=1,
                            ),
                        )

        selected = sorted(reasons_by_test.keys())
        # Keep reduction_ratio strictly in [0.0, 1.0]
        if total_tests > 0:
            selected_in_repo = sum(1 for t in selected if t in set(all_tests))
            reduction_ratio = max(0.0, min(1.0, 1.0 - (selected_in_repo / total_tests)))
        else:
            reduction_ratio = 0.0

        recall_conf: Literal["HIGH_DYNAMIC", "FALLBACK_FULL", "LOW_STATIC_ONLY"] = (
            "LOW_STATIC_ONLY"
            if (eff_static_only and self.coverage_index is None)
            else "HIGH_DYNAMIC"
        )
        return ImpactResult(
            selected_tests=selected,
            selection_reasons=[reasons_by_test[t] for t in selected],
            total_tests_in_repo=total_tests,
            fallback_full_run=False,
            fallback_reason=None,
            recall_confidence=recall_conf,
            reduction_ratio=round(reduction_ratio, 4),
        )

    def _gather_all_tests(self) -> list[str]:
        if self.coverage_index is not None and self.coverage_index.all_tests:
            return sorted(set(self.coverage_index.all_tests))
        return sorted(set(self.call_graph.get_all_test_node_ids()))

    def _check_fallback_conditions(
        self,
        repo_path: Path,
        file_diffs: list[FileDiff],
        head_ref: str,
        *,
        allow_static_cold_start: bool = False,
    ) -> str | None:
        # Rule 1: Critical config / fixture / top-level __init__.py changed
        for fd in file_diffs:
            if fd.is_critical_config:
                return f"Critical config or shared fixture modified: {fd.file_path}"

        # Rule 2: Non-test Python file has top-level global/statement modifications
        for fd in file_diffs:
            if not fd.is_test_file and fd.has_module_level_changes:
                return f"Module-level top-level code modified: {fd.file_path}"

        if allow_static_cold_start:
            return None

        # Rule 3: Missing or stale dynamic coverage index (> max_index_commit_lag commits behind)
        if self.coverage_index is None:
            return "Dynamic coverage index missing; falling back to full test suite"

        if self.coverage_index.indexed_commit:
            lag = _count_commit_lag(repo_path, self.coverage_index.indexed_commit, head_ref)
            if lag is not None and lag > self.max_index_commit_lag:
                return (
                    f"Coverage index is stale by {lag} commits (limit={self.max_index_commit_lag})"
                )

        return None
