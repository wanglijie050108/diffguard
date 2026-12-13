"""Unit tests for V2.0 FastAPI backend, SQLite RunStore, HTML dashboard, and GitHub webhook."""

import hashlib
import hmac
import json
import sqlite3
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from typer.testing import CliRunner

from diffguard.cli.main import app as cli_app
from diffguard.config import DiffGuardConfig
from diffguard.models.mutation import Mutant, MutantStatus, MutationSummary
from diffguard.models.pipeline import AgentStepTrace, GateStatus, GateVerdict, ImpactResult
from diffguard.reporters.patch_exporter import render_test_patch
from diffguard.server import RunStore, create_app, is_git_repo, verify_github_signature


def _sample_verdict(run_id: str = "run_demo", with_patch: bool = True) -> GateVerdict:
    patch_text = (
        "diff --git a/tests/test_ai.py b/tests/test_ai.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/tests/test_ai.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+def test_ai():\n"
        "+    assert True\n"
        if with_patch
        else None
    )
    return GateVerdict(
        run_id=run_id,
        status=GateStatus.WARN,
        impact=ImpactResult(
            selected_tests=["tests/test_a.py::test_1"],
            selection_reasons=[],
            total_tests_in_repo=10,
            reduction_ratio=0.9,
        ),
        incremental_line_coverage=0.85,
        incremental_branch_coverage=0.75,
        mutation_summary=MutationSummary(
            total_generated=2,
            killed=1,
            survived=1,
            timeout_killed=0,
            skipped=0,
            mutation_score=0.5,
            survived_mutants=[
                Mutant(
                    mutant_id="m1",
                    file_path="src/a.py",
                    line_no=12,
                    operator_name="BoundaryCompareSwap_GtToGtE",
                    original_code="x > 0",
                    mutated_code="x >= 0",
                    status=MutantStatus.SURVIVED,
                    suspected_equivalent_reason="Domain guarantees x != 0.",
                )
            ],
        ),
        generated_patch_content=patch_text,
        total_tokens=1500,
        total_cost_usd=0.0123,
        traces=[
            AgentStepTrace(
                step_index=1,
                state="GENERATE_DRAFT",
                model_used="deepseek-chat",
                prompt_tokens=1000,
                completion_tokens=500,
                estimated_cost_usd=0.0123,
                note="Generated boundary tests",
            )
        ],
        summary_reasons=["Mutation score 50.0% is below pass threshold 75.0%."],
    )


class _FakeOrchestrator:
    def __init__(self, verdict: GateVerdict, should_fail: bool = False) -> None:
        self._verdict = verdict
        self._should_fail = should_fail

    async def run(self, run_config: Any) -> GateVerdict:
        if self._should_fail:
            raise RuntimeError("Simulated pipeline failure")
        return self._verdict


def test_run_store_lifecycle_and_stats(tmp_path: Path) -> None:
    db_file = tmp_path / "diffguard.db"
    store = RunStore(db_file)

    queued = store.create_queued_run("r1", str(tmp_path), "HEAD~1", "HEAD", pr_number=42)
    assert queued["job_status"] == "QUEUED"
    assert queued["pr_number"] == 42

    store.mark_running("r1")
    running = store.get_run("r1")
    assert running is not None
    assert running["job_status"] == "RUNNING"

    verdict = _sample_verdict("r1")
    store.save_completed_verdict(
        verdict=verdict,
        repo_path=str(tmp_path),
        base_ref="HEAD~1",
        head_ref="HEAD",
        report_markdown="# Report",
        pr_number=42,
    )

    detail = store.get_run("r1")
    assert detail is not None
    assert detail["job_status"] == "COMPLETED"
    assert detail["gate_status"] == "WARN"
    assert detail["report_markdown"] == "# Report"
    assert detail["has_patch"] is True
    assert "diff --git a/tests/test_ai.py" in (detail["patch_content"] or "")
    assert store.get_patch("r1") == detail["patch_content"]
    assert store.get_patch("missing") is None
    assert detail["verdict"]["run_id"] == "r1"

    traces = store.get_traces("r1")
    assert len(traces) == 1
    assert traces[0]["state"] == "GENERATE_DRAFT"

    mutants = store.get_mutants("r1")
    assert len(mutants) == 1
    assert mutants[0]["suspected_equivalent_reason"] == "Domain guarantees x != 0."

    store.create_queued_run("r2", str(tmp_path), "HEAD~2", "HEAD~1")
    store.mark_failed("r2", "boom")
    failed = store.get_run("r2")
    assert failed is not None
    assert failed["job_status"] == "FAILED"
    assert failed["error_message"] == "boom"

    runs = store.list_runs(limit=10)
    assert [r["run_id"] for r in runs] == ["r2", "r1"]
    assert runs[0]["has_patch"] is False
    assert runs[1]["has_patch"] is True
    assert store.get_patch("r2") is None

    stats = store.get_summary_stats()
    assert stats["total_runs"] == 2
    assert stats["completed_runs"] == 1
    assert stats["warn_runs"] == 1
    assert stats["total_cost_usd"] == 0.0123


def test_run_store_migrates_legacy_schema_without_patch_content(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute(
        """
        CREATE TABLE pipeline_runs (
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
            created_at TEXT NOT NULL,
            finished_at TEXT
        )
        """
    )
    conn.close()

    store = RunStore(db_file)
    store.save_completed_verdict(
        verdict=_sample_verdict("legacy_run"),
        repo_path=str(tmp_path),
        base_ref="HEAD~1",
        head_ref="HEAD",
        report_markdown="# Legacy",
    )
    assert store.get_patch("legacy_run") is not None


def test_render_test_patch_empty_and_non_empty() -> None:
    assert render_test_patch({}) == ""
    patch = render_test_patch({"tests/test_demo.py": "def test_ok():\n    assert 1 == 1\n"})
    assert "diff --git a/tests/test_demo.py b/tests/test_demo.py" in patch
    assert "+def test_ok():" in patch


def test_fastapi_dashboard_and_runs_api(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    (repo_root / ".git").mkdir(parents=True)
    subdir = repo_root / "pkg"
    subdir.mkdir()
    non_git_dir = tmp_path / "not_git"
    non_git_dir.mkdir()

    assert is_git_repo(repo_root) is True
    assert is_git_repo(subdir) is True
    assert is_git_repo(non_git_dir) is False
    assert is_git_repo(tmp_path / "does_not_exist") is False

    db_file = tmp_path / "web.db"
    cfg = DiffGuardConfig(sandbox_mode="local")
    verdict = _sample_verdict()

    app = create_app(
        config=cfg,
        db_path=db_file,
        orchestrator_factory=lambda _c: _FakeOrchestrator(verdict),  # type: ignore[arg-type,return-value]
    )
    client = TestClient(app)

    h = client.get("/health")
    assert h.status_code == 200
    assert h.json()["status"] == "ok"
    assert isinstance(h.json()["cwd_is_git_repo"], bool)
    assert "cwd" in h.json()

    dash = client.get("/")
    assert dash.status_code == 200
    assert "DiffGuard Quality Gate Console" in dash.text
    assert "/api/v1/runs" in dash.text
    assert "downloadPatchBtn" in dash.text
    assert "repoWarn" in dash.text

    # Invalid / non-git repo paths must be rejected with 400
    bad_missing = client.post(
        "/api/v1/runs",
        json={"repo_path": str(tmp_path / "missing_repo"), "no_ai": True},
    )
    assert bad_missing.status_code == 400
    assert "does not exist" in bad_missing.json()["detail"]

    bad_non_git = client.post(
        "/api/v1/runs",
        json={"repo_path": str(non_git_dir), "no_ai": True},
    )
    assert bad_non_git.status_code == 400
    assert "Not a Git repository" in bad_non_git.json()["detail"]

    # Subdirectory inside a git repo succeeds
    post_res = client.post(
        "/api/v1/runs",
        json={"repo_path": str(subdir), "base_ref": "HEAD~1", "head_ref": "HEAD", "no_ai": True},
    )
    assert post_res.status_code == 202
    run_id = post_res.json()["run_id"]
    assert post_res.json()["job_status"] == "QUEUED"

    get_res = client.get(f"/api/v1/runs/{run_id}")
    assert get_res.status_code == 200
    body = get_res.json()
    assert body["job_status"] == "COMPLETED"
    assert body["gate_status"] == "WARN"
    assert body["has_patch"] is True
    assert body["verdict"]["run_id"] == run_id

    patch_res = client.get(f"/api/v1/runs/{run_id}/patch")
    assert patch_res.status_code == 200
    assert f'filename="diffguard-{run_id}.patch"' in patch_res.headers["content-disposition"]
    assert "+def test_ai():" in patch_res.text

    # Run without generated patch returns 404 on /patch
    app.state.store.save_completed_verdict(
        verdict=_sample_verdict("no_patch_run", with_patch=False),
        repo_path=str(repo_root),
        base_ref="HEAD~1",
        head_ref="HEAD",
        report_markdown="# Empty patch",
    )
    assert client.get("/api/v1/runs/no_patch_run/patch").status_code == 404

    traces_res = client.get(f"/api/v1/runs/{run_id}/traces")
    assert traces_res.status_code == 200
    assert traces_res.json()[0]["state"] == "GENERATE_DRAFT"

    mutants_res = client.get(f"/api/v1/runs/{run_id}/mutants")
    assert mutants_res.status_code == 200
    assert mutants_res.json()[0]["suspected_equivalent_reason"] == "Domain guarantees x != 0."

    assert client.get("/api/v1/runs/missing").status_code == 404
    assert client.get("/api/v1/runs/missing/traces").status_code == 404
    assert client.get("/api/v1/runs/missing/mutants").status_code == 404
    assert client.get("/api/v1/runs/missing/patch").status_code == 404


def test_github_webhook_hmac_verification_and_pr_dispatch(tmp_path: Path) -> None:
    secret = "super-secret-key"
    cfg = DiffGuardConfig(
        sandbox_mode="local",
        github_webhook_secret=secret,
        webhook_default_repo_path=str(tmp_path),
    )
    app = create_app(
        config=cfg,
        db_path=tmp_path / "hook.db",
        orchestrator_factory=lambda _c: _FakeOrchestrator(_sample_verdict()),  # type: ignore[arg-type,return-value]
    )
    client = TestClient(app)

    def _sign(raw: bytes) -> str:
        return "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()

    assert verify_github_signature(secret, b"abc", _sign(b"abc")) is True
    assert verify_github_signature(secret, b"abc", "sha256=deadbeef") is False

    # Missing or bad signature -> 401
    bad = client.post(
        "/api/v1/webhooks/github",
        content=b"{}",
        headers={"X-GitHub-Event": "ping", "X-Hub-Signature-256": "sha256=bad"},
    )
    assert bad.status_code == 401

    # Valid ping -> 200 pong
    ping_raw = b'{"zen":"keep it simple"}'
    ping = client.post(
        "/api/v1/webhooks/github",
        content=ping_raw,
        headers={"X-GitHub-Event": "ping", "X-Hub-Signature-256": _sign(ping_raw)},
    )
    assert ping.status_code == 200
    assert ping.json()["status"] == "pong"

    # Ignored non-PR event -> 200 ignored
    push_raw = b"{}"
    push = client.post(
        "/api/v1/webhooks/github",
        content=push_raw,
        headers={"X-GitHub-Event": "push", "X-Hub-Signature-256": _sign(push_raw)},
    )
    assert push.status_code == 200
    assert push.json()["status"] == "ignored"

    # Valid pull_request opened -> 202 queued + persisted
    pr_payload = {
        "action": "opened",
        "number": 108,
        "pull_request": {
            "base": {"sha": "abc111"},
            "head": {"sha": "def222"},
        },
    }
    pr_raw = json.dumps(pr_payload).encode("utf-8")
    pr_res = client.post(
        "/api/v1/webhooks/github",
        content=pr_raw,
        headers={"X-GitHub-Event": "pull_request", "X-Hub-Signature-256": _sign(pr_raw)},
    )
    assert pr_res.status_code == 202
    data = pr_res.json()
    assert data["pr_number"] == 108
    detail = client.get(data["detail_url"]).json()
    assert detail["job_status"] == "COMPLETED"
    assert detail["base_ref"] == "abc111"
    assert detail["head_ref"] == "def222"


def test_cli_serve_invokes_uvicorn(tmp_path: Path, monkeypatch: Any) -> None:
    called: dict[str, Any] = {}

    def _fake_uvicorn_run(web_app: Any, host: str, port: int) -> None:
        called["host"] = host
        called["port"] = port
        called["title"] = getattr(web_app, "title", "")

    monkeypatch.setattr("diffguard.cli.main.uvicorn.run", _fake_uvicorn_run)
    res = CliRunner().invoke(
        cli_app,
        ["serve", "--host", "127.0.0.1", "--port", "9123", "--db", str(tmp_path / "cli.db")],
    )
    assert res.exit_code == 0
    assert called["host"] == "127.0.0.1"
    assert called["port"] == 9123
    assert "DiffGuard" in called["title"]


def test_create_app_db_path_default_and_override(tmp_path: Path) -> None:
    default_db = tmp_path / "default.db"
    custom_db = tmp_path / "custom.db"
    cfg = DiffGuardConfig(sandbox_mode="local", server_db_path=str(default_db))

    app_default = create_app(config=cfg)
    assert app_default.state.store.db_path == default_db.resolve()
    assert default_db.is_file()

    app_custom = create_app(config=cfg, db_path=custom_db)
    assert app_custom.state.store.db_path == custom_db.resolve()
    assert custom_db.is_file()
