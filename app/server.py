"""FastAPI server for the FocusPulse 3-Agent Focus Dashboard, A2A Card, and Telemetry API."""

from __future__ import annotations

import logging
import pathlib
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from focus_agent.agents.executor import ExecutionOrchestrator
from focus_agent.agents.pipeline import run_triage_pipeline
from focus_agent.config import Settings, get_settings
from focus_agent.storage.focus_db import FocusStore
from focus_agent.storage.memory import FocusMemoryManager, create_memory_service
from focus_agent.synthetic.workspace_store import SyntheticWorkspaceStore
from focus_agent.telemetry import current_trace_id, get_recent_spans, setup_telemetry

logger = logging.getLogger("focus_agent.server")
_STATIC_DIR = pathlib.Path(__file__).resolve().parent / "static"


# ------------------------------------------------------------------
# Request Pydantic Models
# ------------------------------------------------------------------
class SignalIdRequest(BaseModel):
    id: str = Field(..., min_length=1)


class DoneRequest(BaseModel):
    id: str = Field(..., min_length=1)
    done: bool = True


class DismissRequest(BaseModel):
    id: str = Field(..., min_length=1)
    dismissed: bool = True
    kind: str = "read"
    note: str | None = None


class DueDateRequest(BaseModel):
    id: str = Field(..., min_length=1)
    dueDate: str | None = None


class PriorityRequest(BaseModel):
    id: str = Field(..., min_length=1)
    tier: str = Field(..., min_length=2)


class RulesRequest(BaseModel):
    rules: str


class ResourcesRequest(BaseModel):
    resources: str


class ThemeRequest(BaseModel):
    theme: str = "dark"


class ExecuteRequest(BaseModel):
    signalId: str = Field(..., min_length=1)
    instruction: str = ""
    requestedAction: str = "analyze"  # analyze | draft | send_reply | create_task


class ConfirmRequest(BaseModel):
    confirmationId: str = Field(..., min_length=1)
    approved: bool
    editedBody: str | None = None


class SimulateRequest(BaseModel):
    scenario: str = Field(..., min_length=1)
    autoRefresh: bool = True


class RefreshRequest(BaseModel):
    forceDeterministic: bool = False


class AppServices:
    """Container holding runtime stores, ADK memory manager, and Agent 3 orchestrator."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.focus_store = FocusStore(
            settings.resolved_data_dir,
            owner_name=settings.owner_name,
            owner_email=settings.owner_email,
            timezone=settings.timezone,
            monitored_spaces=settings.monitored_spaces,
        )
        self.workspace_store = SyntheticWorkspaceStore(settings.workspace_db_path)
        self.memory_service = create_memory_service(settings.memory_db_path)
        self.memory_manager = FocusMemoryManager(self.memory_service)
        self.executor = ExecutionOrchestrator(self.focus_store, self.memory_manager)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Factory creating the FocusPulse FastAPI application."""
    cfg = settings or get_settings()
    setup_telemetry(cfg)
    services = AppServices(cfg)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        # Run initial seed triage automatically if the database has never run yet.
        payload = services.focus_store.get_dashboard_payload()
        if not payload["meta"]["lastRunUtc"]:
            try:
                await run_triage_pipeline(memory_manager=services.memory_manager)
            except Exception as exc:  # pragma: no cover - defensive startup guard
                logger.warning("Initial seed triage skipped due to error: %s", exc)
        yield

    api = FastAPI(
        title="FocusPulse — 3-Agent Delta Triage & Grounded Action System",
        version="1.0.0",
        lifespan=lifespan,
    )
    api.state.services = services

    # ------------------------------------------------------------------
    # Static UI, Health & A2A Agent Card
    # ------------------------------------------------------------------
    @api.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        html = (_STATIC_DIR / "index.html").read_text(encoding="utf-8")
        return HTMLResponse(content=html, headers={"Cache-Control": "no-store"})

    @api.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": cfg.otel_service_name,
            "version": "1.0.0",
            "mode": "llm" if cfg.llm_configured else "synthetic_offline_demo",
            "models": {
                "scanner": cfg.scanner_model,
                "rater": cfg.rater_model,
                "executor": cfg.executor_model,
                "coordinator": cfg.coordinator_model,
            },
            "otelExporter": cfg.otel_exporter,
            "dataDir": str(cfg.resolved_data_dir),
        }

    @api.get("/.well-known/agent.json")
    async def agent_card(request: Request) -> dict[str, Any]:
        """Standard A2A Agent Card advertising FocusPulse's 3-agent capabilities."""
        base_url = str(request.base_url).rstrip("/")
        return {
            "name": "FocusPulse Coordinator",
            "description": (
                "3-Agent Delta Triage & Grounded Action System built with Google ADK 2.x, "
                "MCP, OpenTelemetry, and HITL safety confirmation."
            ),
            "version": "1.0.0",
            "url": base_url,
            "protocolVersion": "0.2.0",
            "capabilities": {
                "streaming": False,
                "pushNotifications": False,
                "stateTransitionHistory": True,
            },
            "defaultInputModes": ["text/plain", "application/json"],
            "defaultOutputModes": ["text/plain", "application/json"],
            "skills": [
                {
                    "id": "delta-triage",
                    "name": "Incremental Email & Chat Delta Triage",
                    "description": (
                        "Parallel Scanning Agent + Policy Rating Agent with Critic validation loop "
                        "and 0-delta fast exit."
                    ),
                    "tags": ["triage", "email", "chat", "mcp", "workflow"],
                },
                {
                    "id": "grounded-execution",
                    "name": "Grounded Signal Execution with HITL Approval",
                    "description": (
                        "Verifies live threads, searches synthetic KB + ADK Memory, creates drafts, "
                        "and gates external sends behind explicit human approval."
                    ),
                    "tags": ["execution", "rag", "hitl", "guardrails"],
                },
            ],
        }

    # ------------------------------------------------------------------
    # Dashboard State & Triage Pipeline Triggers
    # ------------------------------------------------------------------
    @api.get("/api/dashboard")
    async def get_dashboard() -> dict[str, Any]:
        payload = services.focus_store.get_dashboard_payload()
        telemetry = services.focus_store.get_telemetry_overview(limit=10)
        workspace = services.workspace_store.list_drafts_and_tasks()
        return {
            **payload,
            "telemetrySummary": telemetry["summary"],
            "workspace": workspace,
            "llmConfigured": cfg.llm_configured,
        }

    @api.post("/api/refresh")
    async def refresh_triage(body: RefreshRequest | None = None) -> dict[str, Any]:
        """Runs the ADK 2.x Scanning -> Rating -> Critic -> Commit workflow."""
        force_det = bool(body.forceDeterministic) if body else False
        summary = await run_triage_pipeline(
            memory_manager=services.memory_manager,
            force_deterministic=force_det,
        )
        return {
            "status": "ok",
            "run": summary.model_dump(),
            "dashboard": services.focus_store.get_dashboard_payload(),
        }

    @api.post("/api/simulate")
    async def simulate_event(body: SimulateRequest) -> dict[str, Any]:
        """Injects a synthetic workspace event scenario and optionally triggers delta triage."""
        try:
            sim = services.workspace_store.simulate_event(body.scenario)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        run_summary = None
        if body.autoRefresh:
            summary = await run_triage_pipeline(memory_manager=services.memory_manager)
            run_summary = summary.model_dump()
        return {
            "status": "ok",
            "simulation": sim,
            "run": run_summary,
        }

    @api.post("/api/reset")
    async def reset_demo() -> dict[str, Any]:
        """Resets synthetic workspace and Focus DB to fresh initial state and runs seed triage."""
        services.workspace_store.reset_to_seed()
        services.focus_store.reset_all()
        summary = await run_triage_pipeline(memory_manager=services.memory_manager)
        return {"status": "ok", "run": summary.model_dump()}

    # ------------------------------------------------------------------
    # Signal Mutations (synced with ADK MemoryService)
    # ------------------------------------------------------------------
    @api.post("/api/signals/done")
    async def mark_done(body: DoneRequest) -> dict[str, Any]:
        try:
            sig = services.focus_store.set_signal_done(body.id, body.done)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        services.focus_store.record_audit_event(
            event_type="signal_done" if body.done else "signal_reopened",
            signal_id=body.id,
            trace_id=current_trace_id(),
            actor="user",
            details={"done": body.done},
        )
        return {"signal": sig}

    @api.post("/api/signals/promote")
    async def promote_signal(body: SignalIdRequest) -> dict[str, Any]:
        try:
            sig = services.focus_store.set_signal_bucket(body.id, "action")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        memory_text = await services.memory_manager.record_promotion(sig)
        services.focus_store.record_audit_event(
            event_type="signal_promoted",
            signal_id=body.id,
            trace_id=current_trace_id(),
            actor="user",
            details={"memoryRecorded": memory_text},
        )
        return {"signal": sig, "memoryRecorded": memory_text}

    @api.post("/api/signals/demote")
    async def demote_signal(body: SignalIdRequest) -> dict[str, Any]:
        try:
            sig = services.focus_store.set_signal_bucket(body.id, "inbox")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"signal": sig}

    @api.post("/api/signals/dismiss")
    async def dismiss_signal(body: DismissRequest) -> dict[str, Any]:
        try:
            sig = services.focus_store.set_signal_dismissed(
                body.id, body.dismissed, kind=body.kind, note=body.note
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        memory_text = ""
        if body.dismissed and body.kind == "noise":
            memory_text = await services.memory_manager.record_noise_flag(sig, note=body.note or "")
            services.focus_store.record_audit_event(
                event_type="signal_flagged_noise",
                signal_id=body.id,
                trace_id=current_trace_id(),
                actor="user",
                details={"note": body.note or "", "memoryRecorded": memory_text},
            )
        return {"signal": sig, "memoryRecorded": memory_text}

    @api.post("/api/signals/due-date")
    async def update_due_date(body: DueDateRequest) -> dict[str, Any]:
        try:
            sig = services.focus_store.set_signal_due_date(body.id, body.dueDate)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid dueDate: {exc}") from exc
        return {"signal": sig}

    @api.post("/api/signals/priority")
    async def update_priority(body: PriorityRequest) -> dict[str, Any]:
        try:
            sig = services.focus_store.set_signal_priority(body.id, body.tier)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"signal": sig}

    # ------------------------------------------------------------------
    # Rules, Grounding Resources & Theme
    # ------------------------------------------------------------------
    @api.get("/api/triage-rules")
    async def get_triage_rules() -> dict[str, Any]:
        return {"rules": services.focus_store.load_triage_rules()}

    @api.post("/api/triage-rules")
    async def save_triage_rules(body: RulesRequest) -> dict[str, Any]:
        try:
            saved = services.focus_store.save_triage_rules(body.rules)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"rules": saved}

    @api.get("/api/agent-resources")
    async def get_agent_resources() -> dict[str, Any]:
        return {"resources": services.focus_store.load_agent_resources()}

    @api.post("/api/agent-resources")
    async def save_agent_resources(body: ResourcesRequest) -> dict[str, Any]:
        try:
            saved = services.focus_store.save_agent_resources(body.resources)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"resources": saved}

    @api.post("/api/theme")
    async def set_theme(body: ThemeRequest) -> dict[str, Any]:
        theme = "light" if body.theme == "light" else "dark"
        with services.focus_store.connect() as conn, conn:
            services.focus_store.set_meta(conn, "theme", theme)
        return {"theme": theme}

    # ------------------------------------------------------------------
    # Agent 3: Grounded Execution + HITL Confirmation Gate
    # ------------------------------------------------------------------
    @api.post("/api/execute")
    async def execute_signal(body: ExecuteRequest) -> dict[str, Any]:
        try:
            res = await services.executor.execute_signal(
                signal_id=body.signalId,
                instruction=body.instruction,
                requested_action=body.requestedAction,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return res.model_dump()

    @api.post("/api/confirm")
    async def confirm_hitl(body: ConfirmRequest) -> dict[str, Any]:
        try:
            res = await services.executor.resolve_confirmation(
                confirmation_id=body.confirmationId,
                approved=body.approved,
                edited_body=body.editedBody,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return res

    # ------------------------------------------------------------------
    # Observability & OpenTelemetry Live Inspector
    # ------------------------------------------------------------------
    @api.get("/api/telemetry")
    async def get_telemetry() -> dict[str, Any]:
        overview = services.focus_store.get_telemetry_overview(limit=25)
        return {
            **overview,
            "recentSpans": get_recent_spans(limit=50),
            "workspace": services.workspace_store.list_drafts_and_tasks(),
        }

    @api.exception_handler(Exception)
    async def global_exception_handler(_: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled server error: %s", exc)
        return JSONResponse(status_code=500, content={"error": "Internal server error"})

    return api


app = create_app()


def main() -> None:
    import uvicorn

    cfg = get_settings()
    uvicorn.run("app.server:app", host=cfg.host, port=cfg.port, reload=False)


if __name__ == "__main__":
    main()
