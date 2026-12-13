"""FastAPI web platform, dashboard endpoints, and GitHub PR webhook handler (V2.0)."""

import asyncio
import hashlib
import hmac
import json
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from diffguard.config import DiffGuardConfig
from diffguard.models.pipeline import RunConfig
from diffguard.pipeline.orchestrator import PipelineOrchestrator
from diffguard.reporters.markdown import render_markdown_report
from diffguard.server.dashboard import render_dashboard_html
from diffguard.server.db import RunStore


class TriggerRunRequest(BaseModel):
    """触发 DiffGuard 门禁流水线的请求体。"""

    repo_path: str = "."
    base_ref: str = "HEAD~1"
    head_ref: str = "HEAD"
    budget_usd: float = Field(default=0.50, ge=0.0)
    no_ai: bool = False
    pr_number: int | None = None


class RunAcceptedResponse(BaseModel):
    """异步受理门禁任务的 `202 Accepted` 响应。"""

    run_id: str
    job_status: str
    detail_url: str


def is_git_repo(path: Path) -> bool:
    """Return True if `path` is a directory inside a Git working tree."""
    if not path.is_dir():
        return False
    return any((candidate / ".git").exists() for candidate in (path, *path.parents))


def validate_git_repo_path(repo_path: str) -> Path:
    """Resolve `repo_path` and verify it exists and lies inside a Git repository."""
    resolved = Path(repo_path).resolve()
    if not resolved.is_dir():
        raise ValueError(f"Repository path does not exist or is not a directory: {resolved}")
    if not is_git_repo(resolved):
        raise ValueError(
            f"Not a Git repository (no .git found at or above {resolved}). "
            "Start `diffguard serve` inside your Git repo or provide a valid repository path."
        )
    return resolved


def verify_github_signature(secret: str, body: bytes, signature_header: str | None) -> bool:
    """Verify GitHub `X-Hub-Signature-256` HMAC digest in constant time."""
    if not secret:
        return True
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def create_app(
    config: DiffGuardConfig | None = None,
    db_path: Path | None = None,
    orchestrator_factory: Callable[[DiffGuardConfig], PipelineOrchestrator] | None = None,
) -> FastAPI:
    """Create configured FastAPI application for DiffGuard V2.0."""
    cfg = config or DiffGuardConfig()
    resolved_db = (db_path or Path(cfg.server_db_path)).resolve()
    store = RunStore(resolved_db)
    factory = orchestrator_factory or (lambda c: PipelineOrchestrator(config=c))
    run_semaphore = asyncio.Semaphore(2)

    app = FastAPI(
        title="DiffGuard Quality Gate API",
        version="2.0.0",
        description="Diff-Aware Precision Testing & Agentic Mutation-Gated CI Platform",
    )
    app.state.store = store
    app.state.config = cfg

    async def _execute_run(run_id: str, req: TriggerRunRequest) -> None:
        async with run_semaphore:
            store.mark_running(run_id)
            try:
                repo_path = Path(req.repo_path).resolve()
                run_cfg = RunConfig(
                    repo_path=repo_path,
                    base_ref=req.base_ref,
                    head_ref=req.head_ref,
                    budget_usd=req.budget_usd,
                    no_ai=req.no_ai,
                )
                verdict = await factory(cfg).run(run_cfg)
                verdict_with_id = verdict.model_copy(update={"run_id": run_id})
                report_md = render_markdown_report(verdict_with_id)
                store.save_completed_verdict(
                    verdict=verdict_with_id,
                    repo_path=str(repo_path),
                    base_ref=req.base_ref,
                    head_ref=req.head_ref,
                    report_markdown=report_md,
                    pr_number=req.pr_number,
                )
            except Exception as exc:
                store.mark_failed(run_id, str(exc))

    @app.get("/health")
    def health() -> dict[str, Any]:
        cwd = Path.cwd().resolve()
        return {
            "status": "ok",
            "db_path": str(resolved_db),
            "cwd": str(cwd),
            "cwd_is_git_repo": is_git_repo(cwd),
        }

    @app.get("/", response_class=HTMLResponse)
    def dashboard() -> HTMLResponse:
        return HTMLResponse(content=render_dashboard_html())

    @app.get("/api/v1/stats")
    def get_stats() -> dict[str, Any]:
        return store.get_summary_stats()

    @app.get("/api/v1/runs")
    def list_runs(limit: int = Query(default=50, ge=1, le=200)) -> list[dict[str, Any]]:
        return store.list_runs(limit=limit)

    async def _queue_run(
        req: TriggerRunRequest,
        background_tasks: BackgroundTasks,
    ) -> str:
        run_id = uuid.uuid4().hex[:12]
        store.create_queued_run(
            run_id=run_id,
            repo_path=str(Path(req.repo_path).resolve()),
            base_ref=req.base_ref,
            head_ref=req.head_ref,
            pr_number=req.pr_number,
        )
        background_tasks.add_task(_execute_run, run_id, req)
        return run_id

    @app.post(
        "/api/v1/runs",
        status_code=status.HTTP_202_ACCEPTED,
        response_model=RunAcceptedResponse,
    )
    async def trigger_run(
        req: TriggerRunRequest,
        background_tasks: BackgroundTasks,
    ) -> RunAcceptedResponse:
        try:
            validate_git_repo_path(req.repo_path)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        run_id = await _queue_run(req, background_tasks)
        return RunAcceptedResponse(
            run_id=run_id,
            job_status="QUEUED",
            detail_url=f"/api/v1/runs/{run_id}",
        )

    @app.get("/api/v1/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        row = store.get_run(run_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
        return row

    @app.get("/api/v1/runs/{run_id}/traces")
    def get_run_traces(run_id: str) -> list[dict[str, Any]]:
        if store.get_run(run_id) is None:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
        return store.get_traces(run_id)

    @app.get("/api/v1/runs/{run_id}/mutants")
    def get_run_mutants(run_id: str) -> list[dict[str, Any]]:
        if store.get_run(run_id) is None:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
        return store.get_mutants(run_id)

    @app.get("/api/v1/runs/{run_id}/patch")
    def download_run_patch(run_id: str) -> PlainTextResponse:
        if store.get_run(run_id) is None:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
        patch_text = store.get_patch(run_id)
        if not patch_text:
            raise HTTPException(
                status_code=404,
                detail=f"No AI test patch available for run '{run_id}'",
            )
        return PlainTextResponse(
            content=patch_text,
            media_type="text/x-diff; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="diffguard-{run_id}.patch"'},
        )

    @app.post("/api/v1/webhooks/github")
    async def github_webhook(
        request: Request,
        background_tasks: BackgroundTasks,
        x_github_event: str = Header(default=""),
        x_hub_signature_256: str | None = Header(default=None),
    ) -> JSONResponse:
        raw_body = await request.body()
        if not verify_github_signature(cfg.github_webhook_secret, raw_body, x_hub_signature_256):
            raise HTTPException(status_code=401, detail="Invalid GitHub webhook signature")

        if x_github_event == "ping":
            return JSONResponse(status_code=status.HTTP_200_OK, content={"status": "pong"})

        if x_github_event != "pull_request":
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={"status": "ignored", "event": x_github_event},
            )

        payload = json.loads(raw_body.decode("utf-8") or "{}")
        action = str(payload.get("action", ""))
        if action not in {"opened", "synchronize", "reopened"}:
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={"status": "ignored", "action": action},
            )

        pr = payload.get("pull_request") or {}
        base_sha = str((pr.get("base") or {}).get("sha") or "HEAD~1")
        head_sha = str((pr.get("head") or {}).get("sha") or "HEAD")
        pr_number = payload.get("number")
        req = TriggerRunRequest(
            repo_path=cfg.webhook_default_repo_path,
            base_ref=base_sha,
            head_ref=head_sha,
            budget_usd=cfg.max_cost_usd_per_pr,
            no_ai=not bool(cfg.llm_api_key),
            pr_number=int(pr_number) if pr_number is not None else None,
        )
        run_id = await _queue_run(req, background_tasks)
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={
                "status": "queued",
                "run_id": run_id,
                "pr_number": req.pr_number,
                "detail_url": f"/api/v1/runs/{run_id}",
            },
        )

    return app
