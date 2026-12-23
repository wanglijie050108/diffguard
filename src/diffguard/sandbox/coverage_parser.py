"""Incremental line and branch coverage calculator for PR changed lines."""

from pathlib import Path

from coverage import CoverageData
from coverage.exceptions import CoverageException
from coverage.parser import PythonParser
from pydantic import BaseModel, Field

from diffguard.models.diff import ChangeType, FileDiff
from diffguard.utils import clean_coverage_context_test_id, normalize_repo_path


class IncrementalCoverageResult(BaseModel):
    """PR 变更行级别的增量行覆盖率、分支覆盖率与行级精确测试映射。"""

    line_coverage: float | None = Field(default=None, ge=0.0, le=1.0)
    branch_coverage: float | None = Field(default=None, ge=0.0, le=1.0)
    total_executable_changed_lines: int = 0
    covered_changed_lines: int = 0
    uncovered_lines_by_file: dict[str, list[int]] = Field(default_factory=dict)
    covered_lines_by_file: dict[str, list[int]] = Field(default_factory=dict)
    line_to_tests_by_file: dict[str, dict[int, list[str]]] = Field(default_factory=dict)


def compute_incremental_coverage(
    cov_file: Path,
    repo_root: Path,
    file_diffs: list[FileDiff],
) -> IncrementalCoverageResult:
    """Compute line & branch coverage restricted to PR added/modified lines."""
    target_diffs = [
        fd
        for fd in file_diffs
        if not fd.is_test_file
        and fd.change_type != ChangeType.DELETED
        and fd.file_path.endswith(".py")
        and fd.added_lines
    ]
    if not target_diffs:
        return IncrementalCoverageResult(line_coverage=None, branch_coverage=None)

    if not cov_file.is_file():
        uncovered = {fd.file_path: list(fd.added_lines) for fd in target_diffs}
        total = sum(len(v) for v in uncovered.values())
        return IncrementalCoverageResult(
            line_coverage=0.0,
            branch_coverage=None,
            total_executable_changed_lines=total,
            covered_changed_lines=0,
            uncovered_lines_by_file=uncovered,
        )

    cov_data = CoverageData(basename=str(cov_file))
    cov_data.read()

    resolved_root = repo_root.resolve()
    measured_by_rel: dict[str, str] = {
        normalize_repo_path(mf, resolved_root): mf for mf in cov_data.measured_files()
    }
    measured_entries = list(measured_by_rel.items())

    total_exec_lines = 0
    covered_exec_lines = 0
    total_branches = 0
    taken_branches = 0
    uncovered_by_file: dict[str, list[int]] = {}
    covered_by_file: dict[str, list[int]] = {}
    line_tests_by_file: dict[str, dict[int, list[str]]] = {}

    for fd in target_diffs:
        rel = normalize_repo_path(fd.file_path)
        matched_measured = measured_by_rel.get(rel)
        if matched_measured is None:
            for m_rel, m_abs in measured_entries:
                norm_m = m_rel.replace("\\", "/")
                if norm_m == rel or norm_m.endswith("/" + rel):
                    matched_measured = m_abs
                    break

        changed_set = set(fd.added_lines)
        host_source_file = resolved_root / rel
        if not host_source_file.is_file():
            continue

        source_text = host_source_file.read_text(encoding="utf-8", errors="replace")
        try:
            parser = PythonParser(text=source_text, filename=str(host_source_file))
            parser.parse_source()
            statements = set(parser.statements)
            all_possible_arcs = set(parser.arcs())
        except CoverageException:
            statements = set(_fallback_executable_lines(host_source_file, changed_set))
            all_possible_arcs = set()

        exec_changed = sorted(statements & changed_set)
        if not exec_changed:
            continue

        if matched_measured is None:
            total_exec_lines += len(exec_changed)
            uncovered_by_file[rel] = exec_changed
            arcs_by_src_unmeasured: dict[int, set[tuple[int, int]]] = {}
            for arc in all_possible_arcs:
                arcs_by_src_unmeasured.setdefault(arc[0], set()).add(arc)
            for src_ln, outgoing in arcs_by_src_unmeasured.items():
                if src_ln in changed_set and len(outgoing) > 1:
                    total_branches += len(outgoing)
            continue

        executed_lines = set(cov_data.lines(matched_measured) or [])
        # When branch coverage is active, coverage.py stores arcs instead of/as well as lines
        executed_arcs = set(cov_data.arcs(matched_measured) or [])
        if executed_arcs and not executed_lines:
            for src_ln, dst_ln in executed_arcs:
                if src_ln > 0:
                    executed_lines.add(src_ln)
                if dst_ln > 0:
                    executed_lines.add(dst_ln)

        missing_changed = sorted(ln for ln in exec_changed if ln not in executed_lines)
        present_changed = sorted(ln for ln in exec_changed if ln in executed_lines)
        covered_count = len(present_changed)

        total_exec_lines += len(exec_changed)
        covered_exec_lines += covered_count
        if missing_changed:
            uncovered_by_file[rel] = missing_changed
        if present_changed:
            covered_by_file[rel] = present_changed
            contexts_by_line = cov_data.contexts_by_lineno(matched_measured)
            if contexts_by_line:
                per_line: dict[int, list[str]] = {}
                for ln in present_changed:
                    raw_ctxs = contexts_by_line.get(ln) or ()
                    cleaned = sorted(
                        {
                            tid
                            for raw_c in raw_ctxs
                            if (tid := clean_coverage_context_test_id(raw_c)) is not None
                        }
                    )
                    if cleaned:
                        per_line[ln] = cleaned
                if per_line:
                    line_tests_by_file[rel] = per_line

        # Calculate branch coverage on changed branch points (lines with >1 outgoing arc)
        arcs_by_src: dict[int, set[tuple[int, int]]] = {}
        for arc in all_possible_arcs:
            arcs_by_src.setdefault(arc[0], set()).add(arc)

        for src_ln, outgoing in arcs_by_src.items():
            if src_ln in changed_set and len(outgoing) > 1:
                total_branches += len(outgoing)
                taken_branches += len(outgoing & executed_arcs)

    if total_exec_lines <= 0:
        return IncrementalCoverageResult(
            line_coverage=None,
            branch_coverage=None,
            total_executable_changed_lines=0,
            covered_changed_lines=0,
            uncovered_lines_by_file=uncovered_by_file,
            covered_lines_by_file=covered_by_file,
            line_to_tests_by_file=line_tests_by_file,
        )

    line_cov = covered_exec_lines / total_exec_lines
    branch_cov: float | None = (taken_branches / total_branches) if total_branches > 0 else None

    return IncrementalCoverageResult(
        line_coverage=round(min(1.0, max(0.0, line_cov)), 4),
        branch_coverage=(
            round(min(1.0, max(0.0, branch_cov)), 4) if branch_cov is not None else None
        ),
        total_executable_changed_lines=total_exec_lines,
        covered_changed_lines=covered_exec_lines,
        uncovered_lines_by_file=uncovered_by_file,
        covered_lines_by_file=covered_by_file,
        line_to_tests_by_file=line_tests_by_file,
    )


def get_executable_changed_lines(host_source_file: Path, added_lines: list[int]) -> list[int]:
    """Return sorted executable changed lines using coverage.py's PythonParser."""
    changed_set = set(added_lines)
    if not changed_set or not host_source_file.is_file():
        return []
    source_text = host_source_file.read_text(encoding="utf-8", errors="replace")
    try:
        parser = PythonParser(text=source_text, filename=str(host_source_file))
        parser.parse_source()
        statements = set(parser.statements)
    except CoverageException:
        statements = set(_fallback_executable_lines(host_source_file, changed_set))
    return sorted(statements & changed_set)


def _fallback_executable_lines(file_path: Path, changed_set: set[int]) -> list[int]:
    if not file_path.is_file():
        return sorted(changed_set)
    lines = file_path.read_text(encoding="utf-8", errors="replace").splitlines()
    out: list[int] = []
    for ln in sorted(changed_set):
        if 1 <= ln <= len(lines):
            text = lines[ln - 1].strip()
            if text and not text.startswith("#") and not text.startswith(('"""', "'''")):
                out.append(ln)
    return out
