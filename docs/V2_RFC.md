# DiffGuard v2.0 Architecture & Refactoring RFC

> **Status**: Frozen v2.0 RFC / Ready for Phase 1 Implementation  
> **Decision Summary**: Pivot from dual-mode (built-in LLM healer + heavy Docker) to a **lightweight, deterministic Diff-verification kernel (CLI + MCP)** for Coding Agents & CI.

---

## 1. Product Positioning & Scope Cut

### Core Decision
- **Remove built-in LLM healing state machine (`agent/`) and heavy `docker` / `openai` hard dependencies from the core package.**
- **Retain & harden** the deterministic verification core:
  - `DiffContext` (single source of truth for Git diff, rename detection `-M`, and `detect_repo_src_dir`).
  - Hybrid RTS + line-level test routing (repositioned as **mutation execution router** rather than "faster full pytest").
  - On-Demand Incremental Coverage (`pytest --cov-context=test` scoped to changed/related test files, avoiding full-repo warmups).
  - Byte-level CST/AST mutation engine + strict `pytest` exit-code adjudication.
  - Async MCP Server (`diffguard mcp`) + lightweight deterministic CI gate (`diffguard check --ci`).
- Archive `agent/` + `docker` rationale in `docs/adr/001-remove-internal-healer.md` backed by existing ablation evidence.

### Tiered Execution Model
| Tier | Entry | Target Latency | Scope & Behavior |
| :--- | :--- | :--- | :--- |
| **Tier 0 (Pre-test)** | MCP `diffguard_mutation_hints` | `<150ms` | Pure static `tree-sitter` scan of uncommitted diff -> boundary points & `kill_hint`s. |
| **Tier 1 (Local Check)** | MCP `diffguard_check_diff` / CLI | `5s - 15s` | Executable diff lines only; line-level routed tests; stratified sample (`max_mutants=12` MCP / `20` CLI); `pytest -x`. Never silently warm full-repo coverage in MCP; mark uncovered lines `NO_COVERAGE` in `0ms`. |
| **Tier 2 (CI Gate)** | `diffguard check --ci` | `30s - 120s` | Deterministic `origin/main...HEAD` diff coverage & mutation audit; JSON/SARIF/PR comments. |

---

## 2. P0 / P1 / P2 Engineering Specifications

### P0-1: Byte-Offset Line-Preserving Mutation Engine & Exit-Code Adjudication
1. **Replace `copy.deepcopy(tree) + ast.unparse()` with `tree-sitter` byte-offset patching**:
   - Invariant 1 (zero line drift): `mutated_bytes.count(b"\n") == original_bytes.count(b"\n")`.
   - Invariant 2 (syntax preflight): `compile(mutated_bytes, filename, "exec")`; `SyntaxError` -> `SKIPPED_SYNTAX` (discarded, not counted).
   - Multiline expressions: wrap replacement as `b"(" + expr_bytes + b"\n" * nl_count + b")"`.
   - Multiline statement blocks (e.g., `except`): replace with `b"pass" + b"\n" * nl_count`.
2. **Multiline line-range routing**:
   - Record `[start_line, end_line]` (`start_point.row + 1` to `end_point.row + 1`); route to the **union** of tests covering any line in that range.
3. **Operator precision & budget**:
   - `ArithmeticSwap` (`+` -> `-`): only when at least one operand is numeric literal/context (avoid `list + list` / `str + str` false `TypeError` kills).
   - `CollectionElementDrop`: use `tree-sitter` child list reconstruction with preserved `\n` padding:
     - `tuple`: `len >= 2`; when 1 element remains, emit trailing comma `(e,)`.
     - `set`: `len >= 2` (never reduce `{x}` to `{}` dict).
     - `list`: `len >= 1`.
     - Skip `*starred` and generator expressions.
   - Default `max_mutants_per_run`: `12` (MCP), `20` (CLI) instead of `0` (unlimited).
4. **7-Level Mutant Verdict Precedence (strict order, first match wins)**:
   1. `worker_tmp/audit_violation.jsonl` non-empty -> `UNSAFE_LOCAL` (excluded from denominator; optional `--fallback-worktree`)
   2. Timed out -> `TIMEOUT` (excluded from denominator; reported separately)
   3. `exit_code in (2, 3, 4)` -> `INVALID` (excluded from denominator; never `KILLED`)
   4. `exit_code == 5` -> `NO_TESTS` (excluded from denominator; surfaced as coverage gap)
   5. `worker_tmp/hook_hit.flag` missing -> `HOOK_MISSED` (never `SURVIVED`; optional worktree fallback)
   6. `exit_code == 1` -> `KILLED` (**numerator +1, denominator +1**)
   7. `exit_code == 0` -> `SURVIVED` (**denominator +1**, emit `kill_hint`)
   - `covered_mutation_score = KILLED / (KILLED + SURVIVED)`; report `invalid / unsafe / hook_missed / timeout / no_coverage` counts explicitly.

### P0-2: Zero-Copy Isolation via `sys.addaudithook` (`audit-ro`)
- **Subprocess-per-worker** (4-worker pool; no multi-threaded shared `cwd` in local zero-copy mode; no Schemata).
- **Zero-write pytest launch flags**:
  - Env: `PYTHONDONTWRITEBYTECODE=1`, `TMPDIR`/`TEMP`/`TMP` -> `worker_tmp/tmp`, `DIFFGUARD_AUDIT_LOG=worker_tmp/audit_violation.jsonl`.
  - Args: `--basetemp=worker_tmp/basetemp`, `-o cache_dir={worker_tmp}/pytest_cache` (never `-p no:cacheprovider`, which breaks tests using `cache` fixture).
  - Plugin-safe flags (probed once in `target_python`, not DiffGuard's own Python): pass `--no-cov` if `pytest_cov` is installed, and `--randomly-dont-reorganize` if `pytest_randomly` is installed (compatible with `pyproject.toml` `addopts`).
  - Test routing order: sort covering tests by file affinity (`test_<stem>.py`) and historical `duration_ms`, passing top 15 via `pytest -x` (skip tests with historical `duration_ms > 3000`).
  - `sitecustomize.py` must chain-load any downstream environment `sitecustomize.py` after installing `audit-ro` + import hooks.
- **Audit hook rules** (`threading.local().in_guard` re-entrancy guard; paths normalized via `os.path.normcase(os.path.realpath(...))`; write violation JSONL + `flush()` *before* raising `PermissionError`):
  - `open`: block if `mode` contains any of `wax+` OR `flags & (O_WRONLY | O_RDWR | O_CREAT | O_TRUNC | O_APPEND)` and target is inside `repo_root` outside `worker_tmp`.
  - `os.remove`, `os.unlink`, `os.rmdir`, `os.mkdir`, `os.truncate`, `os.chmod`, `shutil.rmtree`: block if `args[0]` inside protected `repo_root`.
  - `os.rename`, `os.replace`, `os.link`, `os.symlink`, `shutil.copyfile`, `shutil.move`: block if **either** `args[0]` or `args[1]` is inside protected `repo_root`.
  - `sqlite3.connect`: allow `:memory:` and `mode=ro`; block protected `repo_root` paths.
  - `subprocess.Popen`: allow `sys.executable` (inherits `sitecustomize.py`) and read-only `git` subcommands (`status`, `diff`, `rev-parse`, `ls-files`, `show`, `log`, `cat-file`, `describe`, `symbolic-ref` without `--output`/`-o`); block all others.
- Optional `--isolation=worktree` (`git worktree add --detach`) for tests that legitimately write inside `repo_root`.

### P0-3: Content-Addressed Coverage Cache & Test-Change Awareness (`.diffguard/index.db`)
- **SQLite tables** (single-writer main process only; `PRAGMA journal_mode=WAL; PRAGMA busy_timeout=3000;`, workers never write `index.db`):
  - `file_coverage(rel_path, blob_sha256, lineno, test_nodeid, test_file, updated_at)`
  - `test_file_state(test_file, test_blob_sha256, updated_at)`
  - `dirty_snapshots(rel_path PRIMARY KEY, blob_sha256, source_bytes)` (latest 1 dirty snapshot per file)
  - `test_metrics(test_nodeid PRIMARY KEY, duration_ms, updated_at)`
- **Rules**:
  1. **Test-file change detection**: hash `changed_test_files` (including untracked); if changed vs `test_file_state`, run On-Demand `--cov-context=test` on those test files first, replacing their rows in `file_coverage`.
  2. **3-tier lookup for source files**:
     - Tier 1: `(rel_path, current_blob_sha256)`
     - Tier 2: `dirty_snapshots` `(rel_path, prev_blob_sha256)` + `difflib` line reverse-mapping
     - Tier 3: `git diff -M` `(old_path, base_blob_sha256)` + hunk `base_lookup_lines`
  3. **Write rule**: always write under `(rel_path, current_blob_sha256)`; never overwrite `base_blob_sha256`; only update `commit_sha` baseline when `working_tree=False` and `git status --porcelain` is clean.
  4. **Untracked / pure new lines**: no neighbor-line guessing; run On-Demand `--cov-context=test` if related/changed tests exist, else `0ms` `NO_COVERAGE`.

### P1-1: CallGraph Speedup & Honest `--static-only`
- Enumerate files via `git ls-files --cached --others --exclude-standard -- '*.py'` (respects `.gitignore`, excludes `benchmarks/repos`, `.venv`, etc.).
- Check `(mtime_ns, st_size)` before SHA256; skip disk write entirely when 0 files changed; migrate from `5.36MB` `graph.json` to `.diffguard/index.db`.
- Rename/re-label `--fast` to `--static-only` with explicit `recall_confidence: "LOW_STATIC_ONLY"` and `verdict: "PARTIAL"` (never green `PASS` without dynamic coverage).

### P1-2: Async MCP Server & Process-Tree Cleanup
- Lazy-import official `mcp` SDK only inside `diffguard mcp` entrypoint to keep CLI cold start `<250ms` (add regression test asserting `mcp`/`starlette` not in `sys.modules` on `import diffguard.cli`).
- Run `pytest` via `asyncio.create_subprocess_exec`; emit `notifications/progress` per mutant when `progressToken` is provided; enforce `time_budget_sec=20` graceful truncation (`truncated: true`).
- Cross-platform `terminate_process_tree`:
  - Windows: `CREATE_NEW_PROCESS_GROUP` + `taskkill /F /T /PID` (`CREATE_NO_WINDOW`) + `await proc.wait()`.
  - POSIX: `start_new_session=True` + `os.killpg` (`SIGTERM` -> 1s -> `SIGKILL`) + `await proc.wait()`.
- Unify `DiffContext.build(...)` and read version via `importlib.metadata.version("diffguard")`.
- Pure-deletion diffs (`deleted_lines` non-empty and `added_lines` empty) trigger `DeletionAudit` warning + affected baseline tests instead of silent `PASS`.
- MCP output includes top-level normalized `exemplars` (stripping `|run`/`|setup`/`|teardown` suffixes via `clean_coverage_context_test_id`, plus line range / fixture hints).

### P2: Cleanup
- Move `agent/` & `docker` out of core dependencies; remove destructive/fragile `merge_generated_tests_non_destructively` from MCP flow (host Agent edits tests directly from structured `kill_hint` output).

---

## 3. Time-Travel Regression Benchmark (Post-Reset Validation)
- **Dataset (26 tasks)**: 20 post-cutoff (2026) real Bugfix commits across `click`, `httpx`, `pydantic`, `rich`, `packaging`, `typer` (with public `benchmarks/exclusion_log.csv`) + 6 private anonymized business-logic modules.
- **Equal-budget 3-Arm Design** (identical model, `temperature=0`, `max_turns=3`, `180s` cap):
  - **Arm A**: Native `pytest` + generic self-review prompt.
  - **Arm B**: `pytest --cov` diff line/branch coverage + structured boundary checklist.
  - **Arm C**: `diffguard_mutation_hints` + `diffguard_check_diff`.
- **Budget**: 26 × 3 × 1 + 6 × 3 × 2 (`k=3` variance sample) = **114 runs** (~$5–$9, ~2–3h), evaluated via two-sided exact McNemar test + P50/P90 latency & cost delta.
