# ADR-001: Remove Built-in LLM Healing State Machine, Heavy Docker Dependency & Fragile Test Auto-Merge

- **Status**: Accepted (implemented in DiffGuard v2.0; legacy implementation preserved on Git branch `v1-legacy-agent`)
- **Date**: 2026-12-20
- **Supersedes**: Portions of legacy ADR-003, ADR-004, ADR-005, ADR-006, ADR-007, and ADR-008 in `docs/ADR.md`

## Context

DiffGuard v1.x shipped a dual-mode architecture combining:

1. A deterministic verification core (hybrid RTS, incremental coverage, AST mutation testing).
2. A built-in LLM test-generation and healing state machine (`src/diffguard/agent/`, `src/diffguard/context/`), plus a fragile AST test-merging helper (`merge_generated_tests_non_destructively`).
3. A Docker-based container pool (`DockerSandboxRunner`, `src/diffguard/sandbox/env_builder.py`, `Dockerfile.sandbox`) pulling `docker` and `openai` into the core package dependencies.

Real-world ablation experiments recorded in `docs/BENCHMARK.md` exposed the structural mismatch of embedding a second LLM agent inside a verification tool:

### Measured Ablation Evidence (`docs/BENCHMARK.md`)

1. **`pallets/click` 5-commit ablation (V1.0, `deepseek-chat` / `deepseek-reasoner`)**:
   - **G1 (controlled healer, no mutation loop)**: `80.0%` gate pass (`4/5`), mean cost `$0.0360`, mean latency `49,882ms`.
   - **G2 (full system with mutation reinforcement loop)**: gate pass **dropped to `60.0%` (`3/5`)** because Test Oracle Lock false triggers blocked `0fde8db3` and `9016a2b6`.
   - Single-PR costs on `9016a2b6` spiked to **`$0.1787` (G1)** / **`$0.1182` (G2)** with latency **`140.3s` / `129.4s`**, dominated by Tier-2 `deepseek-reasoner` `ORACLE_REVIEW` calls.
   - Even after V1.1 added differential oracle checks (clearing the 3 false-positive locks), `7e2545f4` still failed from nondeterministic LLM sampling (initial draft misread existing behavior, got dismissed as `ORACLE_DISMISSED`, and left the commit at `12.5%` mutation score).

2. **`encode/httpx` 5-commit ablation (V1.2, offline Docker + real DeepSeek)**:
   - On `cabd1c0`, G0 and G1 had already reached **`PASS`** (`100.0%` line coverage, `80.0%` mutation score `4/5`, **`$0.0000`**). Entering G2 spent **`36,909` tokens / `$0.1182`** (`77,025ms`) attempting to kill the 1 remaining surviving mutant and **downgraded the gate from `PASS` to `WARN`**.
   - On `12be5c4`, G2 spent **`37,553` tokens / `$0.1265`** (`130,333ms`) to kill just 1 additional mutant (`50.0% -> 66.7%`).

3. **Architectural redundancy with host Coding Agents**:
   - Developers now run DiffGuard from inside capable host Coding Agents (Claude Code, Cursor, Antigravity) that already hold full repository context, build state, and native file-editing tools.
   - Embedding a nested `openai` state machine inside DiffGuard duplicates LLM billing, introduces nondeterministic test-merge bugs (`merge_generated_tests_non_destructively`), bloats core install footprint (`openai`, `docker`), and requires brittle multi-container Docker orchestration for local workflows.

## Decision

In DiffGuard v2.0 (preserving the complete v1.x history on branch `v1-legacy-agent`):

1. **Remove `src/diffguard/agent/`, `src/diffguard/context/`, `src/diffguard/sandbox/env_builder.py`, `Dockerfile.sandbox`, and legacy LLM/Docker verification scripts from `main`.**
2. **Remove `openai` and `docker` from `[project.dependencies]` in `pyproject.toml`.** Add the official `mcp` Python SDK (lazy-imported only inside `diffguard mcp` to preserve fast CLI startup).
3. **Remove `merge_generated_tests_non_destructively` from `src/diffguard/utils.py`.** The host Coding Agent edits existing test files directly using DiffGuard's structured `kill_hint` output and normalized `exemplars`.
4. **Harden local zero-copy execution via `sys.addaudithook` (`audit-ro`)** with optional `--policy=worktree` (`git worktree add --detach`) isolation instead of requiring a Docker daemon.
5. **Focus the core package strictly on deterministic verification**: `DiffContext`, SQLite WAL `IndexStore` + `CallGraphEngine`, hybrid RTS + `DeletionAudit`, byte-offset line-preserving AST mutation testing with 7-level exit-code adjudication, CLI (`check`, `select`, `index`, `run`, `init`, `mcp`), and async MCP Server.

## Consequences

### Positive
- **Deterministic & zero LLM cost inside DiffGuard**: Every verdict (`PASS` / `WARN` / `PARTIAL` / `FAIL`) is reproducible and free of API key setup, prompt drift, or runaway Tier-2 bills.
- **Smaller dependency footprint & cleaner maintenance**: No `openai` or `docker` client dependencies; local `audit-ro` sandbox works identically across Windows and POSIX without Docker Desktop.
- **Better separation of concerns**: Host Coding Agents own reasoning and file editing; DiffGuard owns ground-truth execution, incremental coverage, mutation hints, and `exemplars`.

### Negative / Trade-offs
- Users who previously invoked `diffguard fix` for standalone CI-side AI test generation must either run a host Coding Agent over MCP or use the archived `v1-legacy-agent` branch.
- `audit-ro` runs in Python's user space rather than a Linux kernel namespace; tests that spawn arbitrary binaries or legitimately write inside the repo must opt into `--policy=worktree` (or `--fallback-worktree`).
