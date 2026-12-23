"""GitHub PR structured Markdown quality report generator."""

from diffguard.models.pipeline import GateStatus, GateVerdict

_STATUS_BADGES = {
    GateStatus.PASS: "✅ PASS",
    GateStatus.WARN: "⚠️ WARN",
    GateStatus.PARTIAL: "⚠️ PARTIAL",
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
        f"| **Recall Confidence** | `{verdict.recall_confidence}` |",
        f"| **Execution Scope** | `{verdict.execution_scope}` |",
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
        trunc_note = ", Truncated: true" if (ms.truncated or verdict.truncated) else ""
        cov_only = _fmt_pct(ms.covered_mutation_score)
        lines.append(
            f"| **Mutation Score** | `{ms.mutation_score:.1%}` "
            f"(Covered-Only: `{cov_only}`, Killed: {ms.killed}, "
            f"Survived: {ms.survived}, No-Coverage: {ms.no_coverage}, "
            f"No-Tests: {ms.no_tests}, Invalid: {ms.invalid}, "
            f"Unsafe-Local: {ms.unsafe_local}, Unsafe-Skipped: {ms.unsafe_skipped}, "
            f"Hook-Missed: {ms.hook_missed}, Timeout: {ms.timeout_count}, "
            f"Skipped: {ms.skipped}{sample_note}{trunc_note}) |"
        )
    elif any("NO_APPLICABLE_MUTANTS" in r for r in verdict.summary_reasons):
        lines.append(
            "| **Mutation Score** | "
            "`NO_APPLICABLE_MUTANTS (0 AST candidates; add behavioral boundary assertions)` |"
        )
    else:
        lines.append("| **Mutation Score** | `N/A (no executable mutants on diff)` |")

    lines.append("")

    if verdict.summary_reasons:
        lines.append("### Gate Decision Reasons")
        for reason in verdict.summary_reasons:
            lines.append(f"- {reason}")
        lines.append("")

    if verdict.unrun_scope_note:
        lines.append(f"> [!NOTE]\n> **Execution Scope:** {verdict.unrun_scope_note}\n")

    if verdict.impact.fallback_full_run:
        lines.append(
            f"> [!WARNING]\n> **RTS Full-Run Fallback Triggered:** "
            f"{verdict.impact.fallback_reason}\n"
        )

    if verdict.deletion_audit_warnings:
        bullets = "\n".join(f"> - {w}" for w in verdict.deletion_audit_warnings)
        lines.append(f"> [!WARNING]\n> **DeletionAudit:**\n{bullets}\n")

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
                "### 🚨 Failing Baseline Regression Tests",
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

    if verdict.repair_context:
        lines.extend(
            [
                "### 🔧 Minimal Repair Context",
                "",
                "```text",
                verdict.repair_context,
                "```",
                "",
            ]
        )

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

    return "\n".join(lines)
