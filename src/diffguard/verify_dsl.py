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
    return _one_line("; ".join(items), 180)


def format_delta_dsl(result: dict[str, Any]) -> str:
    """Format a verification dict as an honest, token-minimal single-line Delta DSL."""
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
        msg = _one_line(result.get("msg") or result.get("reason"), 180)
        stmt = _one_line(result.get("stmt"), 140)
        tb = _one_line(result.get("tb"), 180)
        repair = _one_line(result.get("repair_context"), 240)

        parts: list[str] = ["FAIL", f"scope={scope}", ms_s]
        if node and loc:
            parts.append(f"{node} @ {loc}")
        elif node or loc:
            parts.append(node or loc)
        if exc and msg:
            parts.append(f"{exc}: {msg}")
        elif exc or msg:
            parts.append(exc or msg)
        if stmt:
            parts.append(f"line={stmt}")
        if tb:
            parts.append(f"tb={tb}")
        if repair:
            parts.append(f"repair={repair}")
        return " | ".join(parts)

    if verdict in ("WEAK_ORACLE", "WARN"):
        reason = _one_line(result.get("reason"))
        killed = int(result.get("killed_mutants", 0))
        total_m = int(result.get("total_mutants", 0))
        mut_part = f" | boundary={killed}/{total_m}" if total_m else ""
        surv = _format_survived_hint(result)
        surv_part = f" | survived={surv}" if surv else ""
        return f"{verdict} | scope={scope} | {ms_s} | {reason}{mut_part}{surv_part}"

    reason = _one_line(result.get("reason"))
    return f"{verdict} | scope={scope} | {ms_s} | {reason}"
