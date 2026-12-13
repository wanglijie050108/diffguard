"""Unit tests for V2.0 FastAPI backend, SQLite RunStore, HTML dashboard, and GitHub webhook."""

import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from typer.testing import CliRunner

from diffguard.cli.main import app as cli_app
from diffguard.config import DiffGuardConfig
from diffguard.models.mutation import Mutant, MutantStatus, MutationSummary
from diffguard.models.pipeline import AgentStepTrace, GateStatus, GateVerdict, ImpactResult
from diffguard.server import RunStore, create_app, verify_github_signature


def _sample_verdict(run_id: str = "run_demo") -> GateVerdict:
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

    stats = store.get_summary_stats()
    assert stats["total_runs"] == 2
    assert stats["completed_runs"] == 1
    assert stats["warn_runs"] == 1
    assert stats["total_cost_usd"] == 0.0123


def test_fastapi_dashboard_and_runs_api(tmp_path: Path) -> None:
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

    dash = client.get("/")
    assert dash.status_code == 200
    assert "DiffGuard Quality Gate Console" in dash.text
    assert "/api/v1/runs" in dash.text

    post_res = client.post(
        "/api/v1/runs",
        json={"repo_path": str(tmp_path), "base_ref": "HEAD~1", "head_ref": "HEAD", "no_ai": True},
    )
    assert post_res.status_code == 202
    run_id = post_res.json()["run_id"]
    assert post_res.json()["job_status"] == "QUEUED"

    get_res = client.get(f"/api/v1/runs/{run_id}")
    assert get_res.status_code == 200
    body = get_res.json()
    assert body["job_status"] == "COMPLETED"
    assert body["gate_status"] == "WARN"
    assert body["verdict"]["run_id"] == run_id

    traces_res = client.get(f"/api/v1/runs/{run_id}/traces")
    assert traces_res.status_code == 200
    assert traces_res.json()[0]["state"] == "GENERATE_DRAFT"

    mutants_res = client.get(f"/api/v1/runs/{run_id}/mutants")
    assert mutants_res.status_code == 200
    assert mutants_res.json()[0]["suspected_equivalent_reason"] == "Domain guarantees x != 0."

    assert client.get("/api/v1/runs/missing").status_code == 404
    assert client.get("/api/v1/runs/missing/traces").status_code == 404
    assert client.get("/api/v1/runs/missing/mutants").status_code == 404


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
