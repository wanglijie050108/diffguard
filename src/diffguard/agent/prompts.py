"""Structured Pydantic output schemas and prompt templates for the healing agent."""

from pydantic import BaseModel, Field

from diffguard.context.slicer import ContextBundle
from diffguard.models.execution import FailureDiagnosis
from diffguard.models.mutation import Mutant


class EquivalentMutantClaim(BaseModel):
    """LLM 对某个幸存变异体提出的疑似等价逻辑证明（仅作人工展示，不自动豁免门禁）。"""

    mutant_id: str
    reason: str


class GeneratedTestPayload(BaseModel):
    """LLM 必须严格遵守的测试用例输出 JSON 契约。"""

    test_code: str = Field(description="Complete, runnable pytest module source code")
    explanation: str = Field(default="", description="Brief explanation of covered cases")
    equivalent_mutants: list[EquivalentMutantClaim] = Field(
        default_factory=list,
        description="Optional claims of provably equivalent survived mutants for human review",
    )


class OracleReviewPayload(BaseModel):
    """Tier-2 强模型对 AssertionError 的辅助语义研判输出（仅作置信度标注，不改断言）。"""

    likely_source_bug: bool
    confidence: float = Field(ge=0.0, le=1.0)
    analysis: str


SYSTEM_PROMPT_TEST_GEN = """You are DiffGuard, an expert Python software test engineer.
Your job is to write clean, deterministic, high-signal pytest unit tests targeting PR changes.

Strict engineering rules:
1. Return ONLY a JSON object matching the schema: {"test_code": "...", "explanation": "..."}.
2. Never use wall-clock time (`datetime.now()`), unseeded randomness, or external network calls.
3. Match the repository's existing fixture and mock conventions shown in the context.
4. Assert exact expected values, types, and exception paths (no weak `assert res is not None`).
5. Never alter assertions to hide bugs; report real discrepancies honestly."""


def _build_runtime_constraints(context: ContextBundle) -> str:
    """Build mandatory sandbox offline, async runner, and external I/O mock constraints."""
    rules: list[str] = [
        "### Sandbox Runtime Constraints",
        "- The sandbox executes with `network_disabled=True` (completely offline). "
        "NEVER perform live external network, DNS, or socket connections.",
    ]
    if context.has_async_code:
        if context.style.async_marker:
            rules.append(
                f"- Target code uses `async/await`. Write `async def test_*` functions decorated "
                f"with `{context.style.async_marker}` matching the repository's "
                f"`{context.style.async_framework}` convention, and `await` all coroutines / "
                "`async with` context managers."
            )
        else:
            rules.append(
                "- Target code uses `async/await` and no pytest async plugin marker was detected. "
                "Drive coroutines synchronously via `asyncio.run(...)` inside `def test_*` "
                "(or use the repository's existing async runner helper) so pytest executes cleanly."
            )
    if context.external_io_libs:
        libs_str = ", ".join(context.external_io_libs)
        idiom_hint = (
            f" Preferred repository I/O mock idioms: {', '.join(context.style.io_mock_idioms)}."
            if context.style.io_mock_idioms
            else ""
        )
        httpx_hint = (
            " For `httpx`, prefer in-memory `httpx.MockTransport(handler)` instead of live URLs."
            if "httpx" in context.external_io_libs
            else ""
        )
        rules.append(
            f"- External I/O libraries detected ({libs_str}). Stub or mock ALL network/DB/I-O "
            f"boundaries with deterministic in-memory doubles (e.g., `unittest.mock.AsyncMock`, "
            f"`monkeypatch`, or transport stubs).{httpx_hint}{idiom_hint}"
        )
    return "\n".join(rules)


def build_generate_prompt(context: ContextBundle, existing_test_code: str = "") -> str:
    constraints = _build_runtime_constraints(context)
    existing_section = ""
    if existing_test_code.strip():
        preview = existing_test_code.strip()
        if len(preview) > 3500:
            preview = preview[:3500].rstrip() + "\n# ... [existing tests truncated]"
        existing_section = (
            "### Existing Target Test File (Additive Evolution Mode)\n"
            "An existing test module already covers parts of this component. Write ONLY new, "
            "non-duplicate `test_*` functions (plus necessary imports) covering the uncovered "
            "PR lines/branches. Existing tests will be preserved automatically; do NOT reuse "
            "existing `def test_*` names.\n"
            f"```python\n{preview}\n```\n\n"
        )
    return (
        "Generate high-signal pytest unit tests for the PR changes described below.\n"
        "Output valid JSON with keys `test_code` and `explanation`.\n\n"
        f"{constraints}\n\n"
        f"{existing_section}"
        f"{context.prompt_text}"
    )


def build_regenerate_after_dismiss_prompt(
    context: ContextBundle,
    dismissed_reason: str,
) -> str:
    """Prompt LLM to write a fresh test after an Oracle mismatch was dismissed."""
    constraints = _build_runtime_constraints(context)
    return (
        "Your previous test draft failed in the sandbox with an assertion or runtime mismatch "
        "that was independently verified to be a misunderstanding of the pre-existing interface "
        "contract (NOT a PR source regression).\n"
        f"Review feedback on what was misunderstood: {dismissed_reason}\n\n"
        "Discard your previous assumptions, carefully re-read the exact function signatures, "
        "return types, exception behavior, and docstrings in the context below, and write a "
        "brand-new, independent pytest test file from scratch.\n"
        "Keep exact, strong assertions grounded in the real source implementation.\n"
        "Output valid JSON with keys `test_code` and `explanation`.\n\n"
        f"{constraints}\n\n"
        f"{context.prompt_text}"
    )


def build_repair_prompt(
    context: ContextBundle,
    previous_test_code: str,
    diagnoses: list[FailureDiagnosis],
) -> str:
    constraints = _build_runtime_constraints(context)
    diag_lines = [
        f"- [{d.category.value}] {d.failed_test_name}: {d.error_summary}\n{d.traceback_tail}"
        for d in diagnoses
    ]
    return (
        "The previously generated pytest file failed due to test-side setup/syntax/import/mock "
        "issues.\nFix ONLY those test-side issues while preserving exact assertions.\n"
        "Output valid JSON with keys `test_code` and `explanation`.\n\n"
        f"{constraints}\n\n"
        "### Previous Test Code\n```python\n"
        f"{previous_test_code}\n```\n\n"
        "### Sandbox Failure Diagnoses\n"
        + "\n".join(diag_lines)
        + "\n\n### Original Target Context\n"
        + context.prompt_text
    )


def build_mutation_reinforce_prompt(
    context: ContextBundle,
    current_test_code: str,
    survived_mutants: list[Mutant],
) -> str:
    constraints = _build_runtime_constraints(context)
    mutant_descriptions = [
        (
            f"- Mutant `{m.mutant_id}` in `{m.file_path}` line {m.line_no} "
            f"(operator `{m.operator_name}`):\n"
            f"  Original: `{m.original_code}`\n"
            f"  Mutated : `{m.mutated_code}`"
        )
        for m in survived_mutants
    ]
    return (
        "The following AST mutants in the PR diff SURVIVED existing tests, indicating missing "
        "boundary or branch assertions.\n"
        "Update `test_code` by adding targeted assertions that kill every killable mutant "
        "while keeping all existing tests passing.\n"
        "If any survived mutant is provably semantically equivalent across ALL valid inputs "
        "(e.g., identical boundary return values or an unreachable defensive branch already "
        "validated upstream), do NOT fabricate a broken test; report it in the optional JSON "
        'field `"equivalent_mutants": [{"mutant_id": "...", "reason": "..."}]` with concrete '
        "logical proof for human review.\n"
        "Output valid JSON with keys `test_code`, `explanation`, and optional "
        "`equivalent_mutants`.\n\n"
        f"{constraints}\n\n"
        "### Survived Mutants\n"
        + "\n".join(mutant_descriptions)
        + "\n\n### Current Test Code\n```python\n"
        + current_test_code
        + "\n```\n\n### Target Context\n"
        + context.prompt_text
    )


def build_oracle_review_prompt(
    context: ContextBundle,
    test_code: str,
    diagnoses: list[FailureDiagnosis],
    *,
    diff_verified: bool | None = None,
) -> str:
    diag_text = "\n".join(
        f"- {d.failed_test_name}: {d.error_summary}\n{d.traceback_tail}" for d in diagnoses
    )
    delta_guidance = ""
    if diff_verified is True:
        delta_guidance = (
            "### Differential Behavioral-Delta Signal\n"
            "This AI-generated test PASSED on `base_ref` and FAILED on `head_ref`.\n"
            "Carefully distinguish between:\n"
            "- **Intentional PR Behavior Change / Bugfix (`likely_source_bug: false`)**: "
            "The PR diff deliberately changed a return value, formula, validation rule, or "
            "exception contract, and the AI draft mistakenly asserted the obsolete pre-PR "
            "behavior. Explain what the new intended behavior in the diff actually is.\n"
            "- **Unintended Regression (`likely_source_bug: true`)**: "
            "The PR was a refactor or broke an invariant contrary to the diff's intent.\n\n"
        )
    return (
        "An AssertionError or runtime crash occurred during sandbox execution.\n"
        "Assess whether this likely indicates a genuine unintended bug in the PR source code or "
        "a test assumption mismatch (including asserting obsolete pre-PR behavior on an "
        "intentional feature/bugfix diff). Do NOT rewrite the test.\n"
        'Return JSON: {"likely_source_bug": bool, "confidence": 0.0..1.0, "analysis": "..."}.\n\n'
        f"{delta_guidance}"
        f"### Diagnoses\n{diag_text}\n\n"
        f"### Test Code\n```python\n{test_code}\n```\n\n"
        f"### Target Context\n{context.prompt_text}"
    )
