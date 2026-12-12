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
    build_repair_prompt,
)
from diffguard.agent.router import BudgetExceededError, ModelRouter, TaskComplexity
from diffguard.config import DiffGuardConfig
from diffguard.context.slicer import ContextBundle
from diffguard.models.execution import FailureDiagnosis
from diffguard.models.mutation import Mutant
from diffguard.models.pipeline import AgentStepTrace
from diffguard.sandbox.runner import BaseSandboxRunner


class AgentState(StrEnum):
    """受控自愈有限状态机状态枚举。"""

    GENERATE_DRAFT = "GENERATE_DRAFT"
    SANDBOX_RUN = "SANDBOX_RUN"
    CLASSIFY_FAILURE = "CLASSIFY_FAILURE"
    REPAIR = "REPAIR"
    MUTATION_GUIDED_GEN = "MUTATION_GUIDED_GEN"
    SUSPECTED_BUG_FOUND = "SUSPECTED_BUG_FOUND"
    ACCEPTED = "ACCEPTED"
    FAILED_TERMINATE = "FAILED_TERMINATE"


class AgentOutcome(BaseModel):
    """单文件受控自愈或变异补强的最终输出。"""

    accepted: bool
    test_file_path: str
    test_code: str | None = None
    suspected_bugs: list[FailureDiagnosis] = Field(default_factory=list)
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

    async def generate_and_heal(
        self,
        context: ContextBundle,
        test_file_path: str,
        sandbox: BaseSandboxRunner,
    ) -> AgentOutcome:
        """Run `GENERATE_DRAFT -> SANDBOX_RUN -> CLASSIFY_FAILURE -> REPAIR` loop."""
        traces: list[AgentStepTrace] = []
        step_idx = 1

        # Step 1: Generate initial draft
        try:
            resp = await self.router.invoke(
                task=TaskComplexity.DRAFT_GENERATION,
                system_prompt=SYSTEM_PROMPT_TEST_GEN,
                user_prompt=build_generate_prompt(context),
            )
            payload = GeneratedTestPayload.model_validate_json(extract_json_object(resp.content))
            current_code = payload.test_code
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
        for repair_round in range(self.config.max_repair_rounds + 1):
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
                # Test Oracle isolation: halt auto-repair immediately!
                bug_notes = "; ".join(
                    f"{d.category.value}: {d.error_summary}" for d in non_repairable
                )
                await self._optional_oracle_review(
                    context=context,
                    test_code=current_code,
                    diagnoses=non_repairable,
                    traces=traces,
                    step_index=step_idx,
                )
                return AgentOutcome(
                    accepted=False,
                    test_file_path=test_file_path,
                    test_code=current_code,
                    suspected_bugs=[d for d in non_repairable if d.suspected_source_bug],
                    traces=traces,
                    termination_reason=f"Halted by Test Oracle isolation: {bug_notes}",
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
                current_code = repair_payload.test_code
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

        return AgentOutcome(
            accepted=False,
            test_file_path=test_file_path,
            test_code=current_code,
            traces=traces,
            termination_reason="Terminated without acceptance",
        )

    async def reinforce_for_mutants(
        self,
        context: ContextBundle,
        current_test_code: str,
        test_file_path: str,
        survived_mutants: list[Mutant],
        sandbox: BaseSandboxRunner,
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
                traces=traces,
                termination_reason="Mutation-reinforced tests passed in sandbox",
            )

        diagnoses = self.classifier.classify(sb_res, test_file_path, exec_out.raw_failures)
        suspected = [d for d in diagnoses if d.suspected_source_bug]
        return AgentOutcome(
            accepted=False,
            test_file_path=test_file_path,
            test_code=current_test_code,
            suspected_bugs=suspected,
            traces=traces,
            termination_reason="Reinforced test failed in sandbox; kept previous passing test",
        )

    async def _optional_oracle_review(
        self,
        context: ContextBundle,
        test_code: str,
        diagnoses: list[FailureDiagnosis],
        traces: list[AgentStepTrace],
        step_index: int,
    ) -> None:
        """Consult Tier-2 for confidence note without modifying assertions."""
        note = "Test Oracle lock: halted auto-repair on assertion/runtime failure"
        model_used = "oracle_guard"
        p_tok = 0
        c_tok = 0
        cost = 0.0

        try:
            self.router.check_budget()
            resp = await self.router.invoke(
                task=TaskComplexity.ORACLE_REVIEW,
                system_prompt=SYSTEM_PROMPT_TEST_GEN,
                user_prompt=build_oracle_review_prompt(context, test_code, diagnoses),
            )
            review = OracleReviewPayload.model_validate_json(extract_json_object(resp.content))
            model_used = resp.model
            p_tok = resp.prompt_tokens
            c_tok = resp.completion_tokens
            cost = resp.estimated_cost_usd
            note = (
                f"Oracle review (likely_bug={review.likely_source_bug}, "
                f"conf={review.confidence:.2f}): {review.analysis[:140]}"
            )
        except Exception:
            # Best-effort review; never block Oracle lock on secondary review failure
            pass

        traces.append(
            AgentStepTrace(
                step_index=step_index,
                state=AgentState.SUSPECTED_BUG_FOUND.value,
                model_used=model_used,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                estimated_cost_usd=cost,
                sandbox_exit_code=1,
                note=note,
            )
        )
