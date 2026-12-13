"""SQLite WAL persistence store for V2.0 DiffGuard runs, traces, and mutants."""

import contextlib
import json
import sqlite3
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from diffguard.models.pipeline import GateVerdict


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class RunStore:
    """Thread-safe SQLite store (WAL mode) for pipeline runs, FSM traces, and mutants."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path.resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS pipeline_runs (
                    run_id TEXT PRIMARY KEY,
                    repo_path TEXT NOT NULL,
                    base_ref TEXT NOT NULL,
                    head_ref TEXT NOT NULL,
                    pr_number INTEGER,
                    job_status TEXT NOT NULL,
                    gate_status TEXT,
                    selected_tests INTEGER NOT NULL DEFAULT 0,
                    total_tests INTEGER NOT NULL DEFAULT 0,
                    reduction_ratio REAL NOT NULL DEFAULT 0.0,
                    inc_line_cov REAL NOT NULL DEFAULT 0.0,
                    inc_branch_cov REAL NOT NULL DEFAULT 0.0,
                    mutation_score REAL,
                    flaky_rejected_count INTEGER NOT NULL DEFAULT 0,
                    suspected_bugs_count INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    total_cost_usd REAL NOT NULL DEFAULT 0.0,
                    error_message TEXT,
                    verdict_json TEXT,
                    report_markdown TEXT,
                    patch_content TEXT,
                    created_at TEXT NOT NULL,
                    finished_at TEXT
                );

                CREATE TABLE IF NOT EXISTS agent_traces (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL REFERENCES pipeline_runs(run_id) ON DELETE CASCADE,
                    step_index INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    model_used TEXT NOT NULL,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
                    sandbox_exit_code INTEGER,
                    note TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS mutants (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL REFERENCES pipeline_runs(run_id) ON DELETE CASCADE,
                    mutant_id TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    line_no INTEGER NOT NULL,
                    operator_name TEXT NOT NULL,
                    original_code TEXT NOT NULL,
                    mutated_code TEXT NOT NULL,
                    status TEXT NOT NULL,
                    killing_test TEXT,
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    suspected_equivalent_reason TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_runs_created ON pipeline_runs(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_traces_run_id ON agent_traces(run_id);
                CREATE INDEX IF NOT EXISTS idx_mutants_run_id ON mutants(run_id);
                """
            )
            existing_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(pipeline_runs)").fetchall()
            }
            if "patch_content" not in existing_cols:
                conn.execute("ALTER TABLE pipeline_runs ADD COLUMN patch_content TEXT")

    def create_queued_run(
        self,
        run_id: str,
        repo_path: str,
        base_ref: str,
        head_ref: str,
        pr_number: int | None = None,
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO pipeline_runs (
                    run_id, repo_path, base_ref, head_ref, pr_number, job_status, created_at
                ) VALUES (?, ?, ?, ?, ?, 'QUEUED', ?)
                """,
                (run_id, repo_path, base_ref, head_ref, pr_number, now),
            )
            row = conn.execute("SELECT * FROM pipeline_runs WHERE run_id = ?", (run_id,)).fetchone()
        assert row is not None
        return self._row_to_run_dict(row, include_blobs=False)

    def mark_running(self, run_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE pipeline_runs SET job_status = 'RUNNING' WHERE run_id = ?",
                (run_id,),
            )

    def mark_failed(self, run_id: str, error_message: str) -> None:
        now = _utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE pipeline_runs
                SET job_status = 'FAILED', error_message = ?, finished_at = ?
                WHERE run_id = ?
                """,
                (error_message[:2000], now, run_id),
            )

    def save_completed_verdict(
        self,
        verdict: GateVerdict,
        repo_path: str,
        base_ref: str,
        head_ref: str,
        report_markdown: str,
        pr_number: int | None = None,
        patch_content: str | None = None,
    ) -> None:
        now = _utc_now_iso()
        verdict_json = json.dumps(verdict.model_dump(mode="json"), ensure_ascii=False)
        mut_score = (
            verdict.mutation_summary.mutation_score
            if verdict.mutation_summary is not None
            else None
        )
        raw_patch = patch_content if patch_content is not None else verdict.generated_patch_content
        resolved_patch = raw_patch if raw_patch else None

        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO pipeline_runs (
                    run_id, repo_path, base_ref, head_ref, pr_number,
                    job_status, gate_status, selected_tests, total_tests, reduction_ratio,
                    inc_line_cov, inc_branch_cov, mutation_score, flaky_rejected_count,
                    suspected_bugs_count, total_tokens, total_cost_usd,
                    error_message, verdict_json, report_markdown, patch_content,
                    created_at, finished_at
                ) VALUES (
                    ?, ?, ?, ?, ?,
                    'COMPLETED', ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    NULL, ?, ?, ?,
                    ?, ?
                )
                ON CONFLICT(run_id) DO UPDATE SET
                    job_status = 'COMPLETED',
                    gate_status = excluded.gate_status,
                    selected_tests = excluded.selected_tests,
                    total_tests = excluded.total_tests,
                    reduction_ratio = excluded.reduction_ratio,
                    inc_line_cov = excluded.inc_line_cov,
                    inc_branch_cov = excluded.inc_branch_cov,
                    mutation_score = excluded.mutation_score,
                    flaky_rejected_count = excluded.flaky_rejected_count,
                    suspected_bugs_count = excluded.suspected_bugs_count,
                    total_tokens = excluded.total_tokens,
                    total_cost_usd = excluded.total_cost_usd,
                    error_message = NULL,
                    verdict_json = excluded.verdict_json,
                    report_markdown = excluded.report_markdown,
                    patch_content = excluded.patch_content,
                    finished_at = excluded.finished_at
                """,
                (
                    verdict.run_id,
                    repo_path,
                    base_ref,
                    head_ref,
                    pr_number,
                    verdict.status.value,
                    len(verdict.impact.selected_tests),
                    verdict.impact.total_tests_in_repo,
                    verdict.impact.reduction_ratio,
                    verdict.incremental_line_coverage,
                    verdict.incremental_branch_coverage,
                    mut_score,
                    verdict.flaky_rejected_count,
                    len(verdict.suspected_bugs),
                    verdict.total_tokens,
                    verdict.total_cost_usd,
                    verdict_json,
                    report_markdown,
                    resolved_patch,
                    now,
                    now,
                ),
            )

            conn.execute("DELETE FROM agent_traces WHERE run_id = ?", (verdict.run_id,))
            for trace in verdict.traces:
                conn.execute(
                    """
                    INSERT INTO agent_traces (
                        run_id, step_index, state, model_used, prompt_tokens,
                        completion_tokens, estimated_cost_usd, sandbox_exit_code, note
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        verdict.run_id,
                        trace.step_index,
                        trace.state,
                        trace.model_used,
                        trace.prompt_tokens,
                        trace.completion_tokens,
                        trace.estimated_cost_usd,
                        trace.sandbox_exit_code,
                        trace.note,
                    ),
                )

            conn.execute("DELETE FROM mutants WHERE run_id = ?", (verdict.run_id,))
            if verdict.mutation_summary is not None:
                for m in verdict.mutation_summary.survived_mutants:
                    conn.execute(
                        """
                        INSERT INTO mutants (
                            run_id, mutant_id, file_path, line_no, operator_name,
                            original_code, mutated_code, status, killing_test,
                            duration_ms, suspected_equivalent_reason
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            verdict.run_id,
                            m.mutant_id,
                            m.file_path,
                            m.line_no,
                            m.operator_name,
                            m.original_code,
                            m.mutated_code,
                            m.status.value,
                            m.killing_test,
                            m.duration_ms,
                            m.suspected_equivalent_reason,
                        ),
                    )

    def list_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM pipeline_runs ORDER BY rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._row_to_run_dict(r, include_blobs=False) for r in rows]

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM pipeline_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_run_dict(row, include_blobs=True)

    def get_traces(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM agent_traces WHERE run_id = ? ORDER BY id ASC",
                (run_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_mutants(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM mutants WHERE run_id = ? ORDER BY id ASC",
                (run_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_patch(self, run_id: str) -> str | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT patch_content FROM pipeline_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        patch_val = row["patch_content"]
        return str(patch_val) if patch_val else None

    def get_summary_stats(self) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_runs,
                    SUM(CASE WHEN job_status = 'COMPLETED' THEN 1 ELSE 0 END) AS completed_runs,
                    SUM(CASE WHEN gate_status = 'PASS' THEN 1 ELSE 0 END) AS pass_runs,
                    SUM(CASE WHEN gate_status = 'WARN' THEN 1 ELSE 0 END) AS warn_runs,
                    SUM(CASE WHEN gate_status = 'FAIL' THEN 1 ELSE 0 END) AS fail_runs,
                    AVG(CASE WHEN job_status = 'COMPLETED' THEN inc_line_cov END) AS avg_line_cov,
                    AVG(
                        CASE WHEN job_status = 'COMPLETED' AND mutation_score IS NOT NULL
                        THEN mutation_score END
                    ) AS avg_mutation_score,
                    COALESCE(SUM(total_cost_usd), 0.0) AS total_cost_usd
                FROM pipeline_runs
                """
            ).fetchone()
        assert row is not None
        completed = int(row["completed_runs"] or 0)
        passed = int(row["pass_runs"] or 0)
        return {
            "total_runs": int(row["total_runs"] or 0),
            "completed_runs": completed,
            "pass_runs": passed,
            "warn_runs": int(row["warn_runs"] or 0),
            "fail_runs": int(row["fail_runs"] or 0),
            "pass_rate": round(passed / completed, 4) if completed > 0 else 0.0,
            "avg_line_coverage": round(float(row["avg_line_cov"] or 0.0), 4),
            "avg_mutation_score": round(float(row["avg_mutation_score"] or 0.0), 4),
            "total_cost_usd": round(float(row["total_cost_usd"] or 0.0), 6),
        }

    def _row_to_run_dict(self, row: sqlite3.Row, include_blobs: bool) -> dict[str, Any]:
        data: dict[str, Any] = {
            "run_id": row["run_id"],
            "repo_path": row["repo_path"],
            "base_ref": row["base_ref"],
            "head_ref": row["head_ref"],
            "pr_number": row["pr_number"],
            "job_status": row["job_status"],
            "gate_status": row["gate_status"],
            "selected_tests": row["selected_tests"],
            "total_tests": row["total_tests"],
            "reduction_ratio": row["reduction_ratio"],
            "incremental_line_coverage": row["inc_line_cov"],
            "incremental_branch_coverage": row["inc_branch_cov"],
            "mutation_score": row["mutation_score"],
            "flaky_rejected_count": row["flaky_rejected_count"],
            "suspected_bugs_count": row["suspected_bugs_count"],
            "total_tokens": row["total_tokens"],
            "total_cost_usd": row["total_cost_usd"],
            "error_message": row["error_message"],
            "has_patch": bool(row["patch_content"]),
            "created_at": row["created_at"],
            "finished_at": row["finished_at"],
        }
        if include_blobs:
            raw_verdict = row["verdict_json"]
            data["verdict"] = json.loads(raw_verdict) if raw_verdict else None
            data["report_markdown"] = row["report_markdown"]
            data["patch_content"] = row["patch_content"]
        return data
