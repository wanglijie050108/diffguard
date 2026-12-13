"""PR quality gate evaluator combining coverage, mutation score, and suspected bugs."""

from diffguard.config import DiffGuardConfig
from diffguard.models.execution import FailureDiagnosis
from diffguard.models.mutation import MutationSummary
from diffguard.models.pipeline import GateStatus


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
    ) -> tuple[GateStatus, list[str]]:
        reasons: list[str] = []
        status = GateStatus.PASS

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

        if incremental_line_coverage < self.config.min_line_coverage_fail:
            status = GateStatus.FAIL
            reasons.append(
                f"Incremental line coverage {incremental_line_coverage:.1%} is below "
                f"fail threshold {self.config.min_line_coverage_fail:.1%}."
            )
        elif incremental_line_coverage < self.config.min_line_coverage_pass:
            if status != GateStatus.FAIL:
                status = GateStatus.WARN
            reasons.append(
                f"Incremental line coverage {incremental_line_coverage:.1%} is below "
                f"pass threshold {self.config.min_line_coverage_pass:.1%}."
            )

        if mutation_summary is not None:
            valid = (
                mutation_summary.killed
                + mutation_summary.timeout_killed
                + mutation_summary.survived
            )
            if valid > 0:
                score = mutation_summary.mutation_score
                if score < self.config.min_mutation_score_fail:
                    status = GateStatus.FAIL
                    reasons.append(
                        f"Mutation score {score:.1%} is below fail threshold "
                        f"{self.config.min_mutation_score_fail:.1%}."
                    )
                elif score < self.config.min_mutation_score_pass:
                    if status != GateStatus.FAIL:
                        status = GateStatus.WARN
                    reasons.append(
                        f"Mutation score {score:.1%} is below pass threshold "
                        f"{self.config.min_mutation_score_pass:.1%}."
                    )

        if not reasons:
            reasons.append(
                f"All quality gates passed (inc_line_cov={incremental_line_coverage:.1%}, "
                f"inc_branch_cov={incremental_branch_coverage:.1%})."
            )

        return status, reasons
