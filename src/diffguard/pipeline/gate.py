"""PR quality gate evaluator combining coverage, mutation score, and suspected bugs."""

import fnmatch
from pathlib import PurePosixPath

from diffguard.config import DiffGuardConfig
from diffguard.models.execution import FailureDiagnosis
from diffguard.models.mutation import MutationSummary
from diffguard.models.pipeline import GateStatus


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
            if fnmatch.fnmatch(norm, pat) or posix.match(pat):
                matched.add(norm)
                break
    return sorted(matched)


class GateEvaluator:
    """门禁决策器：综合基线通过率、增量覆盖率、变异杀死率与疑似源码 Bug 输出 PASS/WARN/FAIL。"""

    def __init__(self, config: DiffGuardConfig | None = None) -> None:
        self.config = config or DiffGuardConfig()

    def evaluate(
        self,
        baseline_passed: bool,
        incremental_line_coverage: float,
        incremental_branch_coverage: float,
        mutation_summary: MutationSummary | None,
        suspected_bugs: list[FailureDiagnosis],
        changed_files: list[str] | None = None,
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
            high_conf_bugs = [
                b
                for b in suspected_bugs
                if b.differential_verified is True
                or b.oracle_confidence is None
                or b.oracle_confidence >= self.config.oracle_fail_confidence
            ]
            warn_conf_bugs = [
                b
                for b in suspected_bugs
                if b not in high_conf_bugs
                and (b.oracle_confidence or 0.0) >= self.config.oracle_warn_confidence
            ]
            if high_conf_bugs:
                status = GateStatus.FAIL
                reasons.append(
                    f"Test Oracle lock flagged {len(high_conf_bugs)} high-confidence suspected "
                    "source bug(s) / regression(s) for human review."
                )
            if warn_conf_bugs:
                if status != GateStatus.FAIL:
                    status = GateStatus.WARN
                reasons.append(
                    f"Test Oracle lock flagged {len(warn_conf_bugs)} medium-confidence "
                    "anomaly(ies) for manual check without blocking merge."
                )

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

        if mutation_summary is not None:
            valid = (
                mutation_summary.killed
                + mutation_summary.timeout_killed
                + mutation_summary.survived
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

        if not reasons:
            reasons.append(
                f"All quality gates passed (inc_line_cov={incremental_line_coverage:.1%}, "
                f"inc_branch_cov={incremental_branch_coverage:.1%}).{critical_tag}"
            )

        return status, reasons
