"""GitHub PR structured Markdown quality report generator."""

from diffguard.models.pipeline import GateStatus, GateVerdict

_STATUS_BADGES = {
    GateStatus.PASS: "✅ PASS",
    GateStatus.WARN: "⚠️ WARN",
    GateStatus.FAIL: "❌ FAIL",
}


def _fmt_pct(val: float | None) -> str:
    return f"{val:.1%}" if val is not None else "N/A"


def render_markdown_report(verdict: GateVerdict) -> str:
    """Render a `GateVerdict` into a structured Markdown report for GitHub PR comments."""
    badge = _STATUS_BADGES.get(verdict.status, verdict.status.value)
    lines: list[str] = [
        f"## 🛡️ DiffGuard Quality Gate Report — {badge}",
        "",
        f"**Run ID:** `{verdict.run_id}`",
        "",
        "### Summary Metrics",
        "| Metric | Value |",
        "| :--- | :--- |",
        f"| **Gate Status** | **{badge}** |",
        (
            f"| **RTS Selected Tests** | `{len(verdict.impact.selected_tests)}` / "
            f"`{verdict.impact.total_tests_in_repo}` "
            f"(Reduction: `{verdict.impact.reduction_ratio:.1%}`) |"
        ),
        f"| **Incremental Line Coverage** | `{_fmt_pct(verdict.incremental_line_coverage)}` |",
        f"| **Incremental Branch Coverage** | `{_fmt_pct(verdict.incremental_branch_coverage)}` |",
    ]

    if verdict.mutation_summary is not None and verdict.mutation_summary.mutation_score is not None:
        ms = verdict.mutation_summary
        sample_note = (
            f", Sampled: {ms.total_generated}/{ms.total_candidates} stratified"
            if ms.sampled and ms.total_candidates > ms.total_generated
            else ""
        )
        cov_only = _fmt_pct(ms.covered_mutation_score)
        lines.append(
            f"| **Mutation Score** | `{ms.mutation_score:.1%}` "
            f"(Covered-Only: `{cov_only}`, Killed: {ms.killed}, "
            f"Survived: {ms.survived}, No-Coverage: {ms.no_coverage}, "
            f"No-Tests: {ms.no_tests}, Invalid: {ms.invalid}, "
            f"Unsafe-Local: {ms.unsafe_local}, Unsafe-Skipped: {ms.unsafe_skipped}, "
            f"Hook-Missed: {ms.hook_missed}, Timeout: {ms.timeout_count}, "
            f"Skipped: {ms.skipped}{sample_note}) |"
        )
    else:
        lines.append("| **Mutation Score** | `N/A (no executable mutants on diff)` |")

    lines.extend(
        [
            f"| **Flaky Tests Rejected** | `{verdict.flaky_rejected_count}` |",
            f"| **LLM Tokens / Cost** | `{verdict.total_tokens}` tokens / "
            f"`${verdict.total_cost_usd:.4f}` |",
            "",
        ]
    )

    if verdict.summary_reasons:
        lines.append("### Gate Decision Reasons")
        for reason in verdict.summary_reasons:
            lines.append(f"- {reason}")
        lines.append("")

    if verdict.impact.fallback_full_run:
        lines.append(
            f"> [!WARNING]\n> **RTS Full-Run Fallback Triggered:** "
            f"{verdict.impact.fallback_reason}\n"
        )

    if verdict.untracked_non_py_files:
        files_fmt = ", ".join(f"`{p}`" for p in verdict.untracked_non_py_files)
        lines.append(
            f"> [!WARNING]\n> **UNTRACKED_NON_PY_CHANGES:** Non-Python file(s) changed outside "
            f"coverage/mutation tracking: {files_fmt}\n"
        )

    if verdict.mutation_summary and verdict.mutation_summary.unsafe_warnings:
        lines.append("### ⚠️ Unsafe Local Side-Effect Warnings")
        for warn in verdict.mutation_summary.unsafe_warnings:
            lines.append(f"- {warn}")
        lines.append("")

    if verdict.suspected_bugs:
        lines.extend(
            [
                "### 🚨 Suspected Source Bugs / Test Oracle Conflicts (Human Review Required)",
                "",
                "| Test | Category | Summary |",
                "| :--- | :--- | :--- |",
            ]
        )
        for bug in verdict.suspected_bugs:
            lines.append(
                f"| `{bug.failed_test_name}` | `{bug.category.value}` | {bug.error_summary} |"
            )
        lines.append("")

    if verdict.mutation_summary and verdict.mutation_summary.no_coverage_mutants:
        lines.extend(
            [
                "### 🕳️ No-Coverage Mutants (Add Reaching Tests First)",
                "",
                "| File | Line | Operator | Original | Mutated | Action |",
                "| :--- | :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for m in verdict.mutation_summary.no_coverage_mutants:
            hint = (m.kill_hint or "-").replace("|", "\\|").strip()
            lines.append(
                f"| `{m.file_path}` | `{m.line_no}` | `{m.operator_name}` | "
                f"`{m.original_code}` | `{m.mutated_code}` | {hint} |"
            )
        lines.append("")

    if verdict.mutation_summary and verdict.mutation_summary.survived_mutants:
        lines.extend(
            [
                "### 🧬 Survived Mutants (Assertion Blind Spots)",
                "",
                "| File | Line | Operator | Original | Mutated | How to Kill |",
                "| :--- | :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for m in verdict.mutation_summary.survived_mutants:
            hint = (m.kill_hint or "-").replace("|", "\\|").strip()
            lines.append(
                f"| `{m.file_path}` | `{m.line_no}` | `{m.operator_name}` | "
                f"`{m.original_code}` | `{m.mutated_code}` | {hint} |"
            )
        lines.append("")

        eq_mutants = [
            m for m in verdict.mutation_summary.survived_mutants if m.suspected_equivalent_reason
        ]
        if eq_mutants:
            lines.extend(
                [
                    "### 🔍 Suspected Equivalent Mutants (AI Claim — Not Excluded from Score)",
                    "",
                    "| File | Line | Mutant ID | Claimed Logical Proof |",
                    "| :--- | :--- | :--- | :--- |",
                ]
            )
            for m in eq_mutants:
                reason_safe = (m.suspected_equivalent_reason or "").replace("|", "\\|").strip()
                lines.append(
                    f"| `{m.file_path}` | `{m.line_no}` | `{m.mutant_id}` | {reason_safe} |"
                )
            lines.append("")

    if verdict.accepted_test_patches:
        lines.append("### 📦 Exported Test Patches")
        for p in verdict.accepted_test_patches:
            lines.append(f"- `{p}`")
        lines.append("")

    if verdict.traces:
        lines.extend(
            [
                "<details>",
                "<summary>Agent Execution Trace</summary>",
                "",
                "| Step | State | Model | Exit Code | Cost (USD) | Note |",
                "| :--- | :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for t in verdict.traces:
            ec = str(t.sandbox_exit_code) if t.sandbox_exit_code is not None else "-"
            lines.append(
                f"| {t.step_index} | `{t.state}` | `{t.model_used}` | {ec} | "
                f"${t.estimated_cost_usd:.4f} | {t.note} |"
            )
        lines.extend(["", "</details>", ""])

    return "\n".join(lines)
