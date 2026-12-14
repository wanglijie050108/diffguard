"""Controlled self-healing finite state machine (FSM) for test generation & repair."""

from enum import StrEnum

from pydantic import BaseModel, Field

from diffguard.agent.classifier import FailureClassifier
from diffguard.agent.llm_client import extract_json_object
from diffguard.agent.prompts import (
    SYSTEM_PROMPT_TEST_GEN,
    GeneratedTestPayload,
    OracleReviewPayload,
    build_generate_prompt,
    build_mutation_reinforce_prompt,
    build_oracle_review_prompt,
    build_regenerate_after_dismiss_prompt,
    build_repair_prompt,
)
from diffguard.agent.router import BudgetExceededError, ModelRouter, TaskComplexity
from diffguard.config import DiffGuardConfig
from diffguard.context.slicer import ContextBundle
from diffguard.models.execution import FailureDiagnosis
from diffguard.models.mutation import Mutant
from diffguard.models.pipeline import AgentStepTrace
from diffguard.sandbox.runner import BaseSandboxRunner
from diffguard.utils import merge_generated_tests_non_destructively


class AgentState(StrEnum):
    """受控自愈有限状态机状态枚举。"""

    GENERATE_DRAFT = "GENERATE_DRAFT"
    SANDBOX_RUN = "SANDBOX_RUN"
    CLASSIFY_FAILURE = "CLASSIFY_FAILURE"
    REPAIR = "REPAIR"
    MUTATION_GUIDED_GEN = "MUTATION_GUIDED_GEN"
    SUSPECTED_BUG_FOUND = "SUSPECTED_BUG_FOUND"
    ORACLE_DISMISSED = "ORACLE_DISMISSED"
    REGENERATE_AFTER_DISMISS = "REGENERATE_AFTER_DISMISS"
    ACCEPTED = "ACCEPTED"
    FAILED_TERMINATE = "FAILED_TERMINATE"


class AgentOutcome(BaseModel):
    """单文件受控自愈或变异补强的最终输出。"""

    accepted: bool
    test_file_path: str
    test_code: str | None = None
    suspected_bugs: list[FailureDiagnosis] = Field(default_factory=list)
    equivalent_claims: dict[str, str] = Field(default_factory=dict)
    traces: list[AgentStepTrace] = Field(default_factory=list)
    termination_reason: str = ""


class ControlledHealingAgent:
    """受控 AI 自愈状态机：最多 3 轮测试侧修复 + 严禁改断言的 Test Oracle 隔离保护。"""

    def __init__(
        self,
        router: ModelRouter,
        config: DiffGuardConfig,
        classifier: FailureClassifier | None = None,
    ) -> None:
        self.router = router
        self.config = config
        self.classifier = classifier or FailureClassifier()
        self._oracle_reviews_used = 0

    async def generate_and_heal(
        self,
        context: ContextBundle,
        test_file_path: str,
        sandbox: BaseSandboxRunner,
        base_file_overrides: dict[str, str] | None = None,
        existing_test_code: str = "",
    ) -> AgentOutcome:
        """Run `GENERATE_DRAFT -> SANDBOX_RUN -> CLASSIFY_FAILURE -> REPAIR` loop."""
        traces: list[AgentStepTrace] = []
        step_idx = 1

        # Step 1: Generate initial draft
        try:
            resp = await self.router.invoke(
                task=TaskComplexity.DRAFT_GENERATION,
                system_prompt=SYSTEM_PROMPT_TEST_GEN,
                user_prompt=build_generate_prompt(context, existing_test_code=existing_test_code),
            )
            payload = GeneratedTestPayload.model_validate_json(extract_json_object(resp.content))
            current_code = (
                merge_generated_tests_non_destructively(existing_test_code, payload.test_code)
                if existing_test_code.strip()
                else payload.test_code
            )
        except BudgetExceededError as exc:
            traces.append(
                AgentStepTrace(
                    step_index=step_idx,
                    state=AgentState.FAILED_TERMINATE.value,
                    model_used=self.config.tier1_model,
                    note=str(exc),
                )
            )
            return AgentOutcome(
                accepted=False,
                test_file_path=test_file_path,
                traces=traces,
                termination_reason=str(exc),
            )
        except Exception as exc:
            traces.append(
                AgentStepTrace(
                    step_index=step_idx,
                    state=AgentState.FAILED_TERMINATE.value,
                    model_used=self.config.tier1_model,
                    note=f"Draft generation parse/API error: {exc}",
                )
            )
            return AgentOutcome(
                accepted=False,
                test_file_path=test_file_path,
                traces=traces,
                termination_reason=f"Draft generation error: {exc}",
            )

        traces.append(
            AgentStepTrace(
                step_index=step_idx,
                state=AgentState.GENERATE_DRAFT.value,
                model_used=resp.model,
                prompt_tokens=resp.prompt_tokens,
                completion_tokens=resp.completion_tokens,
                estimated_cost_usd=resp.estimated_cost_usd,
                note=payload.explanation[:160],
            )
        )

        # Iterative sandbox execution + controlled repair loop
        repair_round = 0
        regen_after_dismiss_used = 0
        while True:
            step_idx += 1
            exec_out = sandbox.run_pytest(
                tests=[test_file_path],
                extra_files={test_file_path: current_code},
            )
            sb_res = exec_out.result

            if sb_res.exit_code == 0 and not sb_res.timed_out:
                traces.append(
                    AgentStepTrace(
                        step_index=step_idx,
                        state=AgentState.ACCEPTED.value,
                        model_used="sandbox",
                        sandbox_exit_code=sb_res.exit_code,
                        note=f"Passed {sb_res.passed_count} test(s) in {sb_res.duration_ms}ms",
                    )
                )
                return AgentOutcome(
                    accepted=True,
                    test_file_path=test_file_path,
                    test_code=current_code,
                    traces=traces,
                    termination_reason="All generated tests passed in sandbox",
                )

            diagnoses = self.classifier.classify(sb_res, test_file_path, exec_out.raw_failures)
            non_repairable = [d for d in diagnoses if not d.repairable]
            if non_repairable:
                # Test Oracle isolation: halt auto-repair immediately, then grade via base diff
                bug_notes = "; ".join(
                    f"{d.category.value}: {d.error_summary}" for d in non_repairable
                )
                graded_bugs, dismissed_reason = await self._grade_non_repairable_failures(
                    context=context,
                    test_code=current_code,
                    test_file_path=test_file_path,
                    non_repairable=non_repairable,
                    sandbox=sandbox,
                    base_file_overrides=base_file_overrides,
                    traces=traces,
                    step_index=step_idx,
                    timed_out=sb_res.timed_out,
                )
                can_regen = (
                    not graded_bugs
                    and dismissed_reason is not None
                    and regen_after_dismiss_used < self.config.max_regen_after_dismiss
                )
                if not can_regen:
                    return AgentOutcome(
                        accepted=False,
                        test_file_path=test_file_path,
                        test_code=current_code,
                        suspected_bugs=graded_bugs,
                        traces=traces,
                        termination_reason=f"Halted by Test Oracle isolation: {bug_notes}",
                    )

                assert dismissed_reason is not None
                regen_after_dismiss_used += 1
                step_idx += 1
                try:
                    regen_resp = await self.router.invoke(
                        task=TaskComplexity.DRAFT_GENERATION,
                        system_prompt=SYSTEM_PROMPT_TEST_GEN,
                        user_prompt=build_regenerate_after_dismiss_prompt(
                            context=context,
                            dismissed_reason=dismissed_reason,
                        ),
                    )
                    regen_payload = GeneratedTestPayload.model_validate_json(
                        extract_json_object(regen_resp.content)
                    )
                    current_code = (
                        merge_generated_tests_non_destructively(
                            existing_test_code, regen_payload.test_code
                        )
                        if existing_test_code.strip()
                        else regen_payload.test_code
                    )
                    repair_round = 0
                    traces.append(
                        AgentStepTrace(
                            step_index=step_idx,
                            state=AgentState.REGENERATE_AFTER_DISMISS.value,
                            model_used=regen_resp.model,
                            prompt_tokens=regen_resp.prompt_tokens,
                            completion_tokens=regen_resp.completion_tokens,
                            estimated_cost_usd=regen_resp.estimated_cost_usd,
                            note=f"Regenerated after ORACLE_DISMISSED: {dismissed_reason[:120]}",
                        )
                    )
                    continue
                except BudgetExceededError as exc:
                    traces.append(
                        AgentStepTrace(
                            step_index=step_idx,
                            state=AgentState.FAILED_TERMINATE.value,
                            model_used=self.config.tier1_model,
                            sandbox_exit_code=sb_res.exit_code,
                            note=str(exc),
                        )
                    )
                    return AgentOutcome(
                        accepted=False,
                        test_file_path=test_file_path,
                        test_code=current_code,
                        traces=traces,
                        termination_reason=str(exc),
                    )
                except Exception as exc:
                    traces.append(
                        AgentStepTrace(
                            step_index=step_idx,
                            state=AgentState.FAILED_TERMINATE.value,
                            model_used=self.config.tier1_model,
                            sandbox_exit_code=sb_res.exit_code,
                            note=f"Regeneration error: {exc}",
                        )
                    )
                    return AgentOutcome(
                        accepted=False,
                        test_file_path=test_file_path,
                        test_code=current_code,
                        traces=traces,
                        termination_reason=f"Regeneration error: {exc}",
                    )

            if repair_round >= self.config.max_repair_rounds:
                traces.append(
                    AgentStepTrace(
                        step_index=step_idx,
                        state=AgentState.FAILED_TERMINATE.value,
                        model_used="sandbox",
                        sandbox_exit_code=sb_res.exit_code,
                        note=f"Exceeded max repair rounds ({self.config.max_repair_rounds})",
                    )
                )
                return AgentOutcome(
                    accepted=False,
                    test_file_path=test_file_path,
                    test_code=current_code,
                    traces=traces,
                    termination_reason=(
                        f"Exceeded max repair rounds ({self.config.max_repair_rounds})"
                    ),
                )

            # Tier-1 for round 0 repair; escalate to Tier-2 if Tier-1 repair failed once
            task = TaskComplexity.SIMPLE_REPAIR if repair_round == 0 else TaskComplexity.HARD_REPAIR
            try:
                repair_resp = await self.router.invoke(
                    task=task,
                    system_prompt=SYSTEM_PROMPT_TEST_GEN,
                    user_prompt=build_repair_prompt(context, current_code, diagnoses),
                )
                repair_payload = GeneratedTestPayload.model_validate_json(
                    extract_json_object(repair_resp.content)
                )
                current_code = (
                    merge_generated_tests_non_destructively(
                        existing_test_code, repair_payload.test_code
                    )
                    if existing_test_code.strip()
                    else repair_payload.test_code
                )
                traces.append(
                    AgentStepTrace(
                        step_index=step_idx,
                        state=AgentState.REPAIR.value,
                        model_used=repair_resp.model,
                        prompt_tokens=repair_resp.prompt_tokens,
                        completion_tokens=repair_resp.completion_tokens,
                        estimated_cost_usd=repair_resp.estimated_cost_usd,
                        sandbox_exit_code=sb_res.exit_code,
                        note=f"Repair round {repair_round + 1}: {diagnoses[0].category.value}",
                    )
                )
                repair_round += 1
            except BudgetExceededError as exc:
                traces.append(
                    AgentStepTrace(
                        step_index=step_idx,
                        state=AgentState.FAILED_TERMINATE.value,
                        model_used=self.router.select_model(task),
                        sandbox_exit_code=sb_res.exit_code,
                        note=str(exc),
                    )
                )
                return AgentOutcome(
                    accepted=False,
                    test_file_path=test_file_path,
                    test_code=current_code,
                    traces=traces,
                    termination_reason=str(exc),
                )
            except Exception as exc:
                traces.append(
                    AgentStepTrace(
                        step_index=step_idx,
                        state=AgentState.FAILED_TERMINATE.value,
                        model_used=self.router.select_model(task),
                        sandbox_exit_code=sb_res.exit_code,
                        note=f"Repair error: {exc}",
                    )
                )
                return AgentOutcome(
                    accepted=False,
                    test_file_path=test_file_path,
                    test_code=current_code,
                    traces=traces,
                    termination_reason=f"Repair error: {exc}",
                )

    async def reinforce_for_mutants(
        self,
        context: ContextBundle,
        current_test_code: str,
        test_file_path: str,
        survived_mutants: list[Mutant],
        sandbox: BaseSandboxRunner,
        base_file_overrides: dict[str, str] | None = None,
        original_disk_test_code: str = "",
    ) -> AgentOutcome:
        """Ask Tier-2 model to add boundary assertions targeting survived AST mutants."""
        traces: list[AgentStepTrace] = []
        if not survived_mutants:
            return AgentOutcome(
                accepted=True,
                test_file_path=test_file_path,
                test_code=current_test_code,
                traces=traces,
                termination_reason="No survived mutants to reinforce",
            )

        try:
            resp = await self.router.invoke(
                task=TaskComplexity.MUTATION_BOUNDARY,
                system_prompt=SYSTEM_PROMPT_TEST_GEN,
                user_prompt=build_mutation_reinforce_prompt(
                    context=context,
                    current_test_code=current_test_code,
                    survived_mutants=survived_mutants,
                ),
            )
            payload = GeneratedTestPayload.model_validate_json(extract_json_object(resp.content))
            candidate_code = payload.test_code
            eq_claims = {
                c.mutant_id.strip(): c.reason.strip()
                for c in payload.equivalent_mutants
                if c.mutant_id.strip() and c.reason.strip()
            }
        except BudgetExceededError as exc:
            traces.append(
                AgentStepTrace(
                    step_index=1,
                    state=AgentState.FAILED_TERMINATE.value,
                    model_used=self.config.tier2_model,
                    note=str(exc),
                )
            )
            return AgentOutcome(
                accepted=False,
                test_file_path=test_file_path,
                test_code=current_test_code,
                traces=traces,
                termination_reason=str(exc),
            )
        except Exception as exc:
            traces.append(
                AgentStepTrace(
                    step_index=1,
                    state=AgentState.FAILED_TERMINATE.value,
                    model_used=self.config.tier2_model,
                    note=f"Mutation reinforcement parse/API error: {exc}",
                )
            )
            return AgentOutcome(
                accepted=False,
                test_file_path=test_file_path,
                test_code=current_test_code,
                traces=traces,
                termination_reason=f"Mutation reinforcement error: {exc}",
            )

        if eq_claims and (
            not candidate_code.strip() or candidate_code.strip() == current_test_code.strip()
        ):
            traces.append(
                AgentStepTrace(
                    step_index=1,
                    state=AgentState.MUTATION_GUIDED_GEN.value,
                    model_used=resp.model,
                    prompt_tokens=resp.prompt_tokens,
                    completion_tokens=resp.completion_tokens,
                    estimated_cost_usd=resp.estimated_cost_usd,
                    sandbox_exit_code=None,
                    note=(
                        f"Reported {len(eq_claims)} suspected equivalent mutant(s) for human review"
                    ),
                )
            )
            return AgentOutcome(
                accepted=False,
                test_file_path=test_file_path,
                test_code=current_test_code,
                equivalent_claims=eq_claims,
                traces=traces,
                termination_reason="Reported suspected equivalent mutants without test changes",
            )

        if original_disk_test_code.strip():
            candidate_code = merge_generated_tests_non_destructively(
                original_disk_test_code, candidate_code
            )

        exec_out = sandbox.run_pytest(
            tests=[test_file_path],
            extra_files={test_file_path: candidate_code},
        )
        sb_res = exec_out.result
        traces.append(
            AgentStepTrace(
                step_index=1,
                state=AgentState.MUTATION_GUIDED_GEN.value,
                model_used=resp.model,
                prompt_tokens=resp.prompt_tokens,
                completion_tokens=resp.completion_tokens,
                estimated_cost_usd=resp.estimated_cost_usd,
                sandbox_exit_code=sb_res.exit_code,
                note=f"Targeted {len(survived_mutants)} survived mutant(s)",
            )
        )

        if sb_res.exit_code == 0 and not sb_res.timed_out:
            return AgentOutcome(
                accepted=True,
                test_file_path=test_file_path,
                test_code=candidate_code,
                equivalent_claims=eq_claims,
                traces=traces,
                termination_reason="Mutation-reinforced tests passed in sandbox",
            )

        diagnoses = self.classifier.classify(sb_res, test_file_path, exec_out.raw_failures)
        non_repairable = [d for d in diagnoses if not d.repairable]
        if non_repairable:
            graded_bugs, _ = await self._grade_non_repairable_failures(
                context=context,
                test_code=candidate_code,
                test_file_path=test_file_path,
                non_repairable=non_repairable,
                sandbox=sandbox,
                base_file_overrides=base_file_overrides,
                traces=traces,
                step_index=len(traces) + 1,
                timed_out=sb_res.timed_out,
            )
            return AgentOutcome(
                accepted=False,
                test_file_path=test_file_path,
                test_code=current_test_code,
                suspected_bugs=graded_bugs,
                equivalent_claims=eq_claims,
                traces=traces,
                termination_reason="Reinforced test failed in sandbox; kept previous passing test",
            )
        return AgentOutcome(
            accepted=False,
            test_file_path=test_file_path,
            test_code=current_test_code,
            suspected_bugs=[],
            equivalent_claims=eq_claims,
            traces=traces,
            termination_reason="Reinforced test failed in sandbox; kept previous passing test",
        )

    def _run_differential_base_check(
        self,
        test_file_path: str,
        test_code: str,
        sandbox: BaseSandboxRunner,
        base_file_overrides: dict[str, str] | None,
        timed_out: bool,
    ) -> bool | None:
        if timed_out or not base_file_overrides:
            return None
        base_out = sandbox.run_pytest(
            tests=[test_file_path],
            extra_files={test_file_path: test_code},
            file_overrides=base_file_overrides,
        )
        base_res = base_out.result
        if base_res.exit_code == 0 and not base_res.timed_out:
            return True

        combined = "\n".join(
            [
                base_res.stdout_tail,
                base_res.stderr_tail,
                *(
                    f.get("message", "") + "\n" + f.get("traceback", "")
                    for f in base_out.raw_failures
                ),
            ]
        )
        # Missing symbol / signature changed in PR -> inconclusive differential signal
        if any(
            marker in combined
            for marker in (
                "ImportError",
                "ModuleNotFoundError",
                "NameError",
                "AttributeError",
                "positional argument",
                "keyword argument",
                "unexpected keyword",
            )
        ):
            return None
        return False

    async def _grade_non_repairable_failures(
        self,
        context: ContextBundle,
        test_code: str,
        test_file_path: str,
        non_repairable: list[FailureDiagnosis],
        sandbox: BaseSandboxRunner,
        base_file_overrides: dict[str, str] | None,
        traces: list[AgentStepTrace],
        step_index: int,
        timed_out: bool,
    ) -> tuple[list[FailureDiagnosis], str | None]:
        """Grade Test Oracle conflicts via base-ref differential check and Tier-2 review."""
        diff_verified = self._run_differential_base_check(
            test_file_path=test_file_path,
            test_code=test_code,
            sandbox=sandbox,
            base_file_overrides=base_file_overrides,
            timed_out=timed_out,
        )
        raw_suspected = [d for d in non_repairable if d.suspected_source_bug]
        if not raw_suspected:
            return [], None

        has_explicit_diff = bool(context.p0_diff_and_targets.strip())
        if diff_verified is True and not has_explicit_diff:
            graded = [
                d.model_copy(
                    update={
                        "differential_verified": True,
                        "behavioral_delta": True,
                        "oracle_confidence": 1.0,
                    }
                )
                for d in raw_suspected
            ]
            traces.append(
                AgentStepTrace(
                    step_index=step_index,
                    state=AgentState.SUSPECTED_BUG_FOUND.value,
                    model_used="differential_oracle",
                    sandbox_exit_code=1,
                    note=(
                        "Differential check confirmed regression: "
                        "test passed on base_ref and failed on head_ref"
                    ),
                )
            )
            return graded, None

        review: OracleReviewPayload | None = None
        review_model = "oracle_guard"
        p_tok = 0
        c_tok = 0
        cost = 0.0
        review_capped = self._oracle_reviews_used >= self.config.max_oracle_reviews_per_pr

        if not review_capped:
            try:
                self.router.check_budget()
                self._oracle_reviews_used += 1
                resp = await self.router.invoke(
                    task=TaskComplexity.ORACLE_REVIEW,
                    system_prompt=SYSTEM_PROMPT_TEST_GEN,
                    user_prompt=build_oracle_review_prompt(
                        context,
                        test_code,
                        non_repairable,
                        diff_verified=diff_verified,
                    ),
                )
                review = OracleReviewPayload.model_validate_json(extract_json_object(resp.content))
                review_model = resp.model
                p_tok = resp.prompt_tokens
                c_tok = resp.completion_tokens
                cost = resp.estimated_cost_usd
            except Exception:
                review = None

        if review is not None:
            dismiss = (
                not review.likely_source_bug
                or (
                    diff_verified is False
                    and review.confidence < self.config.oracle_fail_confidence
                )
                or review.confidence < self.config.oracle_warn_confidence
            )
            if dismiss:
                dismissed_reason = (
                    review.analysis.strip()
                    or "AI test asserted obsolete pre-PR or misunderstood interface contract."
                )
                traces.append(
                    AgentStepTrace(
                        step_index=step_index,
                        state=AgentState.ORACLE_DISMISSED.value,
                        model_used=review_model,
                        prompt_tokens=p_tok,
                        completion_tokens=c_tok,
                        estimated_cost_usd=cost,
                        sandbox_exit_code=1,
                        note=(
                            "Dismissed AI assumption/obsolete-contract mismatch "
                            f"(likely_bug={review.likely_source_bug}, "
                            f"conf={review.confidence:.2f}, diff={diff_verified}): "
                            f"{review.analysis[:120]}"
                        ),
                    )
                )
                return [], dismissed_reason

            eff_conf = (
                min(
                    review.confidence,
                    max(
                        self.config.oracle_warn_confidence,
                        self.config.oracle_fail_confidence - 0.05,
                    ),
                )
                if diff_verified is False
                else review.confidence
            )
            graded = [
                d.model_copy(
                    update={
                        "differential_verified": diff_verified,
                        "behavioral_delta": diff_verified is True,
                        "oracle_confidence": eff_conf,
                    }
                )
                for d in raw_suspected
            ]
            traces.append(
                AgentStepTrace(
                    step_index=step_index,
                    state=AgentState.SUSPECTED_BUG_FOUND.value,
                    model_used=review_model,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    estimated_cost_usd=cost,
                    sandbox_exit_code=1,
                    note=(
                        f"Oracle review (likely_bug={review.likely_source_bug}, "
                        f"conf={eff_conf:.2f}, diff={diff_verified}): {review.analysis[:120]}"
                    ),
                )
            )
            return graded, None

        # Tier-2 review skipped (budget/cap) or failed
        if diff_verified is False:
            dismissed_reason = (
                "Test failed identically on base_ref (pre-existing interface behavior, "
                "not a PR regression)."
            )
            traces.append(
                AgentStepTrace(
                    step_index=step_index,
                    state=AgentState.ORACLE_DISMISSED.value,
                    model_used="differential_oracle",
                    sandbox_exit_code=1,
                    note=(
                        "Dismissed: test also failed identically on base_ref "
                        "(pre-existing behavior)"
                    ),
                )
            )
            return [], dismissed_reason

        # When diff_verified is True on an explicit diff without Tier-2 review, treat as a
        # medium-confidence behavioral delta (WARN) rather than hard FAIL to avoid blocking
        # intentional feature/bugfix PRs when budget/review cap is exhausted.
        fallback_conf: float | None
        if diff_verified is True and has_explicit_diff:
            fallback_conf = 0.70
        elif review_capped:
            fallback_conf = 0.70
        else:
            fallback_conf = None

        graded = [
            d.model_copy(
                update={
                    "differential_verified": diff_verified,
                    "behavioral_delta": diff_verified is True,
                    "oracle_confidence": fallback_conf,
                }
            )
            for d in raw_suspected
        ]
        traces.append(
            AgentStepTrace(
                step_index=step_index,
                state=AgentState.SUSPECTED_BUG_FOUND.value,
                model_used=review_model,
                sandbox_exit_code=1,
                note=(
                    "Test Oracle lock capped at WARN without review"
                    if review_capped
                    else "Test Oracle lock: halted auto-repair on assertion/runtime failure"
                ),
            )
        )
        return graded, None
