"""Module 3: Controlled self-healing agent, failure classifier, and LLM router."""

from diffguard.agent.classifier import FailureClassifier
from diffguard.agent.llm_client import BaseLLMClient, LLMResponse, OpenAILLMClient
from diffguard.agent.prompts import GeneratedTestPayload, OracleReviewPayload
from diffguard.agent.router import BudgetExceededError, ModelRouter, TaskComplexity
from diffguard.agent.state_machine import AgentOutcome, AgentState, ControlledHealingAgent

__all__ = [
    "AgentOutcome",
    "AgentState",
    "BaseLLMClient",
    "BudgetExceededError",
    "ControlledHealingAgent",
    "FailureClassifier",
    "GeneratedTestPayload",
    "LLMResponse",
    "ModelRouter",
    "OpenAILLMClient",
    "OracleReviewPayload",
    "TaskComplexity",
]
