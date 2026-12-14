"""Async OpenAI-compatible LLM client with exponential backoff and prompt caching."""

import asyncio
import hashlib
import json
import logging
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from openai import AsyncOpenAI
from pydantic import BaseModel

from diffguard.config import DiffGuardConfig

logger = logging.getLogger(__name__)


class LLMResponse(BaseModel):
    """单次 LLM 调用响应及 Token 计费信息。"""

    content: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    estimated_cost_usd: float = 0.0
    cached: bool = False


class BaseLLMClient(ABC):
    """LLM 客户端抽象基类（方便单元测试与消融实验注入 Mock/Fake 客户端）。"""

    @abstractmethod
    async def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        model: str,
        temperature: float = 0.0,
    ) -> LLMResponse:
        """Send prompts and return JSON string content with token/cost metadata."""


# Prefix-matched (input_usd_per_1m, output_usd_per_1m) registry ordered from specific to general.
_MODEL_PRICING_PER_1M: tuple[tuple[str, float, float], ...] = (
    ("deepseek-reasoner", 0.55, 2.19),
    ("deepseek-r1", 0.55, 2.19),
    ("deepseek-chat", 0.27, 1.10),
    ("deepseek-v3", 0.27, 1.10),
    ("gpt-4.1-nano", 0.10, 0.40),
    ("gpt-4.1-mini", 0.40, 1.60),
    ("gpt-4.1", 2.00, 8.00),
    ("gpt-4o-mini", 0.15, 0.60),
    ("gpt-4o", 2.50, 10.00),
    ("o3-mini", 1.10, 4.40),
    ("o4-mini", 1.10, 4.40),
    ("claude-3-5-haiku", 0.80, 4.00),
    ("claude-haiku", 0.80, 4.00),
    ("claude-3-7-sonnet", 3.00, 15.00),
    ("claude-sonnet", 3.00, 15.00),
    ("gemini-2.5-flash", 0.15, 0.60),
    ("gemini-2.0-flash", 0.10, 0.40),
    ("gemini-2.5-pro", 1.25, 10.00),
)

_DEFAULT_T1_RATES = (0.15, 0.60)
_DEFAULT_T2_RATES = (2.50, 10.00)


def _lookup_model_rates(model: str) -> tuple[float, float] | None:
    norm = model.strip().lower()
    if "/" in norm:
        norm = norm.rsplit("/", 1)[-1]
    for prefix, in_rate, out_rate in _MODEL_PRICING_PER_1M:
        if norm.startswith(prefix):
            return (in_rate, out_rate)
    return None


def estimate_cost_usd(
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    config: DiffGuardConfig,
    cached_prompt_tokens: int = 0,
) -> float:
    if model == config.tier2_model:
        cfg_rates = (config.tier2_input_cost_per_1m, config.tier2_output_cost_per_1m)
        customized = cfg_rates != _DEFAULT_T2_RATES
    else:
        cfg_rates = (config.tier1_input_cost_per_1m, config.tier1_output_cost_per_1m)
        customized = cfg_rates != _DEFAULT_T1_RATES

    matched = None if customized else _lookup_model_rates(model)
    in_rate, out_rate = matched if matched is not None else cfg_rates

    cached_tok = max(0, min(prompt_tokens, cached_prompt_tokens))
    uncached_tok = max(0, prompt_tokens - cached_tok)
    cost = (
        (uncached_tok / 1_000_000.0) * in_rate
        + (cached_tok / 1_000_000.0) * (in_rate * 0.25)
        + (completion_tokens / 1_000_000.0) * out_rate
    )
    return round(cost, 6)


def extract_json_object(raw_text: str) -> str:
    """Strip markdown code fences if present and isolate JSON payload."""
    text = raw_text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3 and lines[-1].strip().startswith("```"):
            text = "\n".join(lines[1:-1]).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        return text[start : end + 1]
    return text


class OpenAILLMClient(BaseLLMClient):
    """OpenAI 兼容异步客户端：支持指数退避重试与基于 Prompt 哈希的本地磁盘缓存。"""

    def __init__(
        self,
        config: DiffGuardConfig | None = None,
        cache_path: Path | None = None,
        max_retries: int = 3,
    ) -> None:
        self.config = config or DiffGuardConfig()
        self.cache_path = cache_path
        self.max_retries = max_retries
        self._cache: dict[str, dict[str, Any]] = {}
        if self.cache_path and self.cache_path.is_file():
            try:
                self._cache = json.loads(self.cache_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                self._cache = {}

        self._client: AsyncOpenAI | None = None

    def _get_client(self) -> AsyncOpenAI:
        if self._client is None:
            if not self.config.llm_api_key:
                raise RuntimeError(
                    "DIFFGUARD_LLM_API_KEY is not configured. "
                    "Set it in .env / environment or run with --no-ai."
                )
            self._client = AsyncOpenAI(
                api_key=self.config.llm_api_key,
                base_url=self.config.llm_base_url,
            )
        return self._client

    def _cache_key(self, model: str, system_prompt: str, user_prompt: str) -> str:
        raw = f"{model}\n---\n{system_prompt}\n---\n{user_prompt}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _save_cache(self) -> None:
        if self.cache_path is None:
            return
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(self._cache, indent=2), encoding="utf-8")

    async def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        model: str,
        temperature: float = 0.0,
    ) -> LLMResponse:
        key = self._cache_key(model, system_prompt, user_prompt)
        if self.config.enable_prompt_cache and key in self._cache:
            cached = self._cache[key]
            return LLMResponse(
                content=str(cached["content"]),
                model=model,
                prompt_tokens=0,
                completion_tokens=0,
                estimated_cost_usd=0.0,
                cached=True,
            )

        client = self._get_client()
        last_exc: Exception | None = None

        for attempt in range(self.max_retries):
            try:
                resp = await client.chat.completions.create(
                    model=model,
                    temperature=temperature,
                    response_format={"type": "json_object"},
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                )
                raw_content = resp.choices[0].message.content or "{}"
                cleaned = extract_json_object(raw_content)
                usage = resp.usage
                p_tok = int(usage.prompt_tokens) if usage else 0
                c_tok = int(usage.completion_tokens) if usage else 0
                cached_tok = 0
                if usage is not None:
                    raw_cache_hit = getattr(usage, "prompt_cache_hit_tokens", None)
                    if isinstance(raw_cache_hit, int):
                        cached_tok = raw_cache_hit
                    else:
                        details = getattr(usage, "prompt_tokens_details", None)
                        det_cached = getattr(details, "cached_tokens", None) if details else None
                        if isinstance(det_cached, int):
                            cached_tok = det_cached
                cost = estimate_cost_usd(
                    model,
                    p_tok,
                    c_tok,
                    self.config,
                    cached_prompt_tokens=cached_tok,
                )

                if self.config.enable_prompt_cache:
                    self._cache[key] = {"content": cleaned, "model": model}
                    self._save_cache()

                return LLMResponse(
                    content=cleaned,
                    model=model,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    estimated_cost_usd=cost,
                    cached=False,
                )
            except Exception as exc:
                last_exc = exc
                if attempt + 1 < self.max_retries:
                    delay = 2**attempt
                    logger.warning(
                        "LLM call failed (attempt %d/%d): %s. Retrying in %ds...",
                        attempt + 1,
                        self.max_retries,
                        exc,
                        delay,
                    )
                    await asyncio.sleep(delay)

        raise RuntimeError(f"LLM request failed after {self.max_retries} attempts: {last_exc}")
