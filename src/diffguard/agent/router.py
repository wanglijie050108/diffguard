"""Tiered LLM model router and hard USD budget fuse."""

from enum import StrEnum

from diffguard.agent.llm_client import BaseLLMClient, LLMResponse
from diffguard.config import DiffGuardConfig


class BudgetExceededError(RuntimeError):
    """Raised when cumulative PR LLM spending reaches `max_cost_usd_per_pr`."""


class TaskComplexity(StrEnum):
    """任务复杂度级别：决定路由至 Tier-1 轻量模型还是 Tier-2 强推理模型。"""

    DRAFT_GENERATION = "draft_generation"
    SIMPLE_REPAIR = "simple_repair"
    HARD_REPAIR = "hard_repair"
    ORACLE_REVIEW = "oracle_review"
    MUTATION_BOUNDARY = "mutation_boundary"


class ModelRouter:
    """模型分级路由器与单 PR 成本熔断器。"""

    def __init__(self, llm_client: BaseLLMClient, config: DiffGuardConfig) -> None:
        self.llm_client = llm_client
        self.config = config
        self.total_prompt_tokens: int = 0
        self.total_completion_tokens: int = 0
        self.total_cost_usd: float = 0.0

    @property
    def total_tokens(self) -> int:
        return self.total_prompt_tokens + self.total_completion_tokens

    def select_model(self, task: TaskComplexity) -> str:
        """Select Tier-1 for cheap draft/simple repair; Tier-2 for hard reasoning tasks."""
        if task in (
            TaskComplexity.HARD_REPAIR,
            TaskComplexity.ORACLE_REVIEW,
            TaskComplexity.MUTATION_BOUNDARY,
        ):
            return self.config.tier2_model
        return self.config.tier1_model

    def check_budget(self) -> None:
        if self.config.max_cost_usd_per_pr > 0 and (
            self.total_cost_usd >= self.config.max_cost_usd_per_pr
        ):
            raise BudgetExceededError(
                f"PR LLM cost fuse triggered: ${self.total_cost_usd:.4f} >= "
                f"${self.config.max_cost_usd_per_pr:.4f}"
            )

    async def invoke(
        self,
        task: TaskComplexity,
        system_prompt: str,
        user_prompt: str,
    ) -> LLMResponse:
        self.check_budget()
        model = self.select_model(task)
        resp = await self.llm_client.complete_json(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            model=model,
            temperature=0.0,
        )
        self.total_prompt_tokens += resp.prompt_tokens
        self.total_completion_tokens += resp.completion_tokens
        self.total_cost_usd = round(self.total_cost_usd + resp.estimated_cost_usd, 6)
        return resp
