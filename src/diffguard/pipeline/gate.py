"""PR quality gate evaluator combining coverage, mutation score, and honest warnings."""

import fnmatch
from pathlib import PurePosixPath

from diffguard.config import DiffGuardConfig
from diffguard.models.execution import FailureDiagnosis
from diffguard.models.mutation import MutationSummary
from diffguard.models.pipeline import GateStatus

NO_APPLICABLE_MUTANTS_HINT = (
    "NO_APPLICABLE_MUTANTS: Current AST mutation operators generated 0 candidates for this diff "
    "(e.g., kwargs-only, container/order refactor, or call-structure change). Add direct "
    "behavioral boundary assertions for the changed behavior."
)


def _match_critical_files(changed_files: list[str], patterns: list[str]) -> list[str]:
    """Return sorted unique changed source paths matching any critical glob pattern."""
    if not changed_files or not patterns:
        return []
    matched: set[str] = set()
    for path in changed_files:
        norm = path.replace("\\", "/").lstrip("./")
        posix = PurePosixPath(norm)
        for raw_pat in patterns:
            pat = raw_pat.replace("\\", "/").lstrip("./")
            if not pat:
                continue
            candidates = [pat]
            if pat.startswith("**/") and len(pat) > 3:
                candidates.append(pat[3:])
            if any(fnmatch.fnmatch(norm, c) or posix.match(c) for c in candidates):
                matched.add(norm)
                break
    return sorted(matched)


class GateEvaluator:
    """门禁决策器：综合基线通过率、增量覆盖率、变异得分、DeletionAudit 与诚实置信度输出裁决。"""

    def __init__(self, config: DiffGuardConfig | None = None) -> None:
        self.config = config or DiffGuardConfig()

    def evaluate(
        self,
        baseline_passed: bool,
        incremental_line_coverage: float | None,
        incremental_branch_coverage: float | None,
        mutation_summary: MutationSummary | None,
        suspected_bugs: list[FailureDiagnosis],
        changed_files: list[str] | None = None,
        untracked_non_py_files: list[str] | None = None,
        executed_tests_count: int | None = None,
        recall_confidence: str = "HIGH_DYNAMIC",
        deletion_audit_warnings: list[str] | None = None,
        truncated: bool = False,
        scope_degradation_reason: str | None = None,
        truncation_reason: str | None = None,
        fast_scope_reason: str | None = None,
    ) -> tuple[GateStatus, list[str]]:
        reasons: list[str] = []
        status = GateStatus.PASS

        critical_hits = _match_critical_files(
            changed_files or [], self.config.critical_path_patterns
        )
        if critical_hits:
            line_cov_pass = max(
                self.config.min_line_coverage_pass, self.config.critical_min_line_coverage_pass
            )
            line_cov_fail = max(
                self.config.min_line_coverage_fail, self.config.critical_min_line_coverage_fail
            )
            mut_pass = max(
                self.config.min_mutation_score_pass,
                self.config.critical_min_mutation_score_pass,
            )
            mut_fail = max(
                self.config.min_mutation_score_fail,
                self.config.critical_min_mutation_score_fail,
            )
            critical_tag = f" [critical module: {', '.join(critical_hits)}]"
        else:
            line_cov_pass = self.config.min_line_coverage_pass
            line_cov_fail = self.config.min_line_coverage_fail
            mut_pass = self.config.min_mutation_score_pass
            mut_fail = self.config.min_mutation_score_fail
            critical_tag = ""

        if not baseline_passed:
            status = GateStatus.FAIL
            reasons.append("Baseline regression tests failed.")

        if suspected_bugs:
            status = GateStatus.FAIL
            reasons.append(f"Detected {len(suspected_bugs)} failing baseline regression test(s).")

        if incremental_line_coverage is not None:
            if incremental_line_coverage < line_cov_fail:
                status = GateStatus.FAIL
                reasons.append(
                    f"Incremental line coverage {incremental_line_coverage:.1%} is below "
                    f"fail threshold {line_cov_fail:.1%}.{critical_tag}"
                )
            elif incremental_line_coverage < line_cov_pass:
                if status != GateStatus.FAIL:
                    status = GateStatus.WARN
                reasons.append(
                    f"Incremental line coverage {incremental_line_coverage:.1%} is below "
                    f"pass threshold {line_cov_pass:.1%}.{critical_tag}"
                )

        if mutation_summary is not None and mutation_summary.mutation_score is not None:
            valid = (
                mutation_summary.killed + mutation_summary.survived + mutation_summary.no_coverage
            )
            if valid > 0:
                score = mutation_summary.mutation_score
                if score < mut_fail:
                    status = GateStatus.FAIL
                    reasons.append(
                        f"Mutation score {score:.1%} is below fail threshold "
                        f"{mut_fail:.1%}.{critical_tag}"
                    )
                elif score < mut_pass:
                    if status != GateStatus.FAIL:
                        status = GateStatus.WARN
                    reasons.append(
                        f"Mutation score {score:.1%} is below pass threshold "
                        f"{mut_pass:.1%}.{critical_tag}"
                    )

        if untracked_non_py_files:
            py_changed = [p for p in (changed_files or []) if p.endswith(".py")]
            no_py_src_verified = executed_tests_count == 0 or (
                not py_changed and incremental_line_coverage is None
            )
            if no_py_src_verified and status == GateStatus.PASS:
                status = GateStatus.WARN
            reasons.append(
                "UNTRACKED_NON_PY_CHANGES: non-Python file(s) changed outside coverage/mutation "
                f"tracking ({', '.join(untracked_non_py_files)})."
            )

        if deletion_audit_warnings:
            if status == GateStatus.PASS:
                status = GateStatus.WARN
            reasons.extend(deletion_audit_warnings)

        if truncated:
            if status == GateStatus.PASS:
                status = GateStatus.PARTIAL
            reasons.append(
                truncation_reason
                or "TIME_BUDGET_TRUNCATED: mutation testing reached time budget before "
                "evaluating all mutants."
            )

        if scope_degradation_reason:
            if status == GateStatus.PASS:
                status = GateStatus.PARTIAL
            reasons.append(f"PARTIAL_LOCAL_SCOPE: {scope_degradation_reason}")

        if fast_scope_reason:
            if status == GateStatus.PASS:
                status = GateStatus.PARTIAL
            reasons.append(f"PARTIAL_FAST_NODEID_SCOPE: {fast_scope_reason}")

        if (
            mutation_summary is None
            and baseline_passed
            and not truncated
            and any(p.endswith(".py") for p in (changed_files or []))
        ):
            reasons.append(NO_APPLICABLE_MUTANTS_HINT)

        if recall_confidence == "LOW_STATIC_ONLY" and status != GateStatus.FAIL:
            status = GateStatus.PARTIAL
            reasons.append(
                "STATIC_ONLY_PARTIAL: no dynamic coverage index available "
                "(recall_confidence=LOW_STATIC_ONLY); run `diffguard index` for full verification."
            )

        if recall_confidence == "NO_COVERAGE":
            if status == GateStatus.PASS:
                status = GateStatus.PARTIAL
            reasons.append(
                "NO_COVERAGE: no related test files matched (changed_test_files, "
                "test_<stem>.py, IndexStore, and CallGraph were all empty); skipped full-repo "
                "fallback. Add/edit a related test file or run `diffguard index`."
            )

        if not reasons:
            line_str = (
                f"{incremental_line_coverage:.1%}"
                if incremental_line_coverage is not None
                else "N/A"
            )
            branch_str = (
                f"{incremental_branch_coverage:.1%}"
                if incremental_branch_coverage is not None
                else "N/A"
            )
            reasons.append(
                f"All quality gates passed (inc_line_cov={line_str}, "
                f"inc_branch_cov={branch_str}).{critical_tag}"
            )

        return status, reasons
