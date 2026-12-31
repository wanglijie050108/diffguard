"""Single-tool MCP schema (`diffguard_verify`), opt-in context schema, and Delta DSL."""

from __future__ import annotations

import json
from typing import Any

V3_VERIFY_TOOL: dict[str, Any] = {
    "name": "diffguard_verify",
    "description": "Verify diff tests vs HEAD; returns 1-line delta.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "repo_path": {"type": "string"},
            "base_ref": {"type": "string"},
            "staged": {"type": "boolean"},
            "refactor": {"type": "boolean"},
        },
    },
}

V3_CONTEXT_TOOL: dict[str, Any] = {
    "name": "diffguard_context",
    "description": "Static AST micro-slice for diff & target test file.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "repo_path": {"type": "string"},
            "base_ref": {"type": "string"},
            "target_test_file": {"type": "string"},
            "src_files": {"type": "array", "items": {"type": "string"}},
        },
    },
}


def compact_schema_json(tool: dict[str, Any] = V3_VERIFY_TOOL) -> str:
    """Serialize an MCP tool definition without whitespace padding."""
    return json.dumps(tool, separators=(",", ":"), ensure_ascii=False)


def _one_line(value: object, limit: int = 0) -> str:
    text = " ".join(str(value or "").splitlines()).strip()
    if limit > 0 and len(text) > limit:
        return text[: limit - 3].rstrip() + "..."
    return text


def _format_survived_hint(result: dict[str, Any]) -> str:
    muts = result.get("mutants")
    if not isinstance(muts, list):
        return ""
    items: list[str] = []
    for m in muts:
        if not isinstance(m, dict) or m.get("killed"):
            continue
        ln = m.get("line", "?")
        op = _one_line(m.get("op") or "mut")
        orig_s = _one_line(m.get("orig"), 40)
        mut_s = _one_line(m.get("mut"), 40)
        if orig_s and mut_s:
            items.append(f"L{ln}:{op}({orig_s} -> {mut_s})")
        else:
            items.append(f"L{ln}:{op}")
        if len(items) >= 2:
            break
    if not items:
        return ""
    return _one_line("; ".join(items), 240)


def _cap_envelope(lines: list[str], *, max_lines: int, max_chars: int) -> str:
    kept: list[str] = []
    used = 0
    for ln in lines:
        if len(kept) >= max_lines:
            break
        sep = 1 if kept else 0
        if used + sep + len(ln) <= max_chars:
            kept.append(ln)
            used += sep + len(ln)
        else:
            rem = max_chars - used - sep
            if rem >= 12:
                kept.append(ln[: rem - 3].rstrip() + "...")
            break
    return "\n".join(kept)


def format_delta_dsl(result: dict[str, Any]) -> str:
    """Format verification result: strict 1-line on PASS; compact structured block otherwise."""
    verdict = _one_line(result.get("verdict") or "UNKNOWN")
    scope = _one_line(result.get("scope") or "UNKNOWN")
    elapsed = result.get("elapsed_ms")
    ms_s = f"{float(elapsed):.0f}ms" if elapsed is not None else "n/a"

    if verdict == "PASS":
        killed = int(result.get("killed_mutants", 0))
        total_m = int(result.get("total_mutants", 0))
        reason = _one_line(result.get("reason") or "CAUGHT_HEAD_DIFF")
        mut_part = f"boundary={killed}/{total_m}" if total_m else "boundary=0/0"
        return f"PASS | scope={scope} | {ms_s} | {reason} | {mut_part}"

    if verdict == "FAIL":
        node = _one_line(result.get("nodeid"))
        loc = _one_line(result.get("loc"))
        exc = _one_line(result.get("exc"))
        raw_msg = str(result.get("msg") or "")
        msg_raw = raw_msg if raw_msg.strip() else ("" if exc else str(result.get("reason") or ""))
        msg_lines = [ln.rstrip() for ln in msg_raw.splitlines() if ln.strip()][:6]
        stmt = _one_line(result.get("stmt"), 140)
        returned_h = _one_line(result.get("returned_hint"), 220)
        tb = _one_line(result.get("tb"), 180)
        locals_h = _one_line(result.get("locals_hint"), 280)
        diff_cov = _one_line(result.get("diff_cov"), 220)
        guard_tr = _one_line(result.get("guard_trace"), 240)
        also_failed = _one_line(result.get("also_failed"), 240)
        caller_h = _one_line(result.get("caller_hint"), 220)
        repair = _one_line(result.get("repair_context"), 480)

        head = [f"FAIL | scope={scope} | {ms_s}"]
        if node and loc:
            head.append(f"{node} @ {loc}")
        elif node or loc:
            head.append(node or loc)
        lines: list[str] = [" | ".join(head)]
        if exc and msg_lines:
            lines.append(f"{exc}: {msg_lines[0]}")
            lines.extend(f"  {ln}" for ln in msg_lines[1:])
        elif exc or msg_lines:
            lines.append(exc or msg_lines[0])
            lines.extend(f"  {ln}" for ln in msg_lines[1:])
        for key, val in (
            ("line", stmt),
            ("returned", returned_h),
            ("repair", repair),
            ("diff_cov", diff_cov),
            ("guard", guard_tr),
            ("caller", caller_h),
            ("tb", tb),
            ("locals", locals_h),
            ("also_failed", also_failed),
        ):
            if val:
                lines.append(f"{key}={val}")
        return _cap_envelope(lines, max_lines=15, max_chars=900)

    if verdict in ("WEAK_ORACLE", "WARN"):
        reason = _one_line(result.get("reason"))
        killed = int(result.get("killed_mutants", 0))
        total_m = int(result.get("total_mutants", 0))
        diff_cov = _one_line(result.get("diff_cov"), 220)
        guard_tr = _one_line(result.get("guard_trace"), 240)
        diag = _one_line(result.get("counterfactual_diff"), 320)
        caller_h = _one_line(result.get("caller_hint"), 220)
        surv = _format_survived_hint(result)
        mut_part = f" | boundary={killed}/{total_m}" if total_m else ""
        lines = [f"{verdict} | scope={scope} | {ms_s} | {reason}{mut_part}"]
        for key, val in (
            ("diff_cov", diff_cov),
            ("guard", guard_tr),
            ("diag", diag),
            ("caller", caller_h),
            ("survived", surv),
        ):
            if val:
                lines.append(f"{key}={val}")
        return _cap_envelope(lines, max_lines=12, max_chars=850)

    reason = _one_line(result.get("reason"))
    return f"{verdict} | scope={scope} | {ms_s} | {reason}"
