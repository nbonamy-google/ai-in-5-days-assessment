"""ADK 2.x Graph Workflow orchestrating Agent 1 (Scanning) and Agent 2 (Rating + Critic Loop).

Graph topology:
    START
      └─> load_context_node
            ├─> scan_emails_node ──┐
            └─> scan_chats_node  ──┴─> join_scans (JoinNode)
                                         └─> merge_and_route_delta_node
                                               ├─["noop"]─> noop_exit_node
                                               └─["rate"]─> rate_candidates_node
                                                              └─> validate_patch_node
                                                                    ├─["retry"]──> rate_candidates_node
                                                                    └─["commit"]─> commit_patch_node
"""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any

from google.adk.agents.context import Context
from google.adk.apps import App
from google.adk.events.event import Event
from google.adk.runners import InMemoryRunner
from google.adk.workflow import START, JoinNode, RetryConfig, Workflow
from google.genai import types as genai_types

from focus_agent.agents.rater import (
    commit_patch_node,
    noop_exit_node,
    rate_candidates_node,
    validate_patch_node,
)
from focus_agent.agents.scanner import (
    merge_and_route_delta_node,
    scan_chats_node,
    scan_emails_node,
)
from focus_agent.guardrails import FocusGuardrailPlugin
from focus_agent.schemas import TelemetryRunSummary
from focus_agent.storage.focus_db import iso_utc, utc_now
from focus_agent.storage.memory import FocusMemoryManager
from focus_agent.telemetry import FocusObservabilityPlugin, current_trace_id, get_tracer
from focus_agent.tools import get_focus_store

logger = logging.getLogger("focus_agent.agents.pipeline")


def load_context_node(ctx: Context, node_input: Any) -> Event:
    """Initial workflow node: loads compact SQLite watermarks, triage rules, and feedback."""
    tracer = get_tracer()
    run_id = str(ctx.state.get("run_id") or f"run-{uuid.uuid4().hex[:8]}")
    with tracer.start_as_current_span("focus.triage.load_context") as span:
        store = get_focus_store()
        delta_ctx = store.build_begin_context()
        span.set_attribute("focus.run_id", run_id)
        span.set_attribute("focus.context.active_signals", len(delta_ctx["activeSignals"]))
        span.set_attribute("focus.context.noise_ids", len(delta_ctx["noiseSignalIds"]))
        event_kwargs: dict[str, Any] = {
            "output": delta_ctx,
            "state": {
                "run_id": run_id,
                "now_utc": delta_ctx["nowUtc"],
                "delta_context": delta_ctx,
            },
        }
        return Event(**event_kwargs)


def build_triage_workflow() -> Workflow:
    """Constructs the ADK 2.x Graph Workflow for FocusPulse delta triage."""
    join_scans = JoinNode(name="join_scans")
    retry_policy = RetryConfig(max_attempts=3, initial_delay=0.25, backoff_factor=2.0)

    return Workflow(
        name="focus_triage_workflow",
        description=(
            "Parallel incremental Email+Chat Scanner -> 0-Delta Fast-Exit Router -> "
            "Policy-Guided Rating Agent -> Critic Validation Loop -> Atomic Commit."
        ),
        retry_config=retry_policy,
        edges=[
            (START, load_context_node),
            (load_context_node, (scan_emails_node, scan_chats_node)),
            ((scan_emails_node, scan_chats_node), join_scans),
            (join_scans, merge_and_route_delta_node),
            (
                merge_and_route_delta_node,
                {"noop": noop_exit_node, "rate": rate_candidates_node},
            ),
            (rate_candidates_node, validate_patch_node),
            (
                validate_patch_node,
                {"retry": rate_candidates_node, "commit": commit_patch_node},
            ),
        ],
    )


async def run_triage_pipeline(
    *,
    memory_manager: FocusMemoryManager | None = None,
    force_deterministic: bool = False,
) -> TelemetryRunSummary:
    """Executes the ADK 2.x triage_workflow inside an OTel trace and records telemetry."""
    tracer = get_tracer()
    run_id = f"run-{uuid.uuid4().hex[:8]}"
    started_at = iso_utc(utc_now())
    t0 = time.perf_counter()

    with tracer.start_as_current_span("focus.triage.workflow") as root_span:
        root_span.set_attribute("focus.run_id", run_id)
        trace_id = current_trace_id()

        recalled_memories: list[str] = []
        if memory_manager is not None:
            recalled_memories = await memory_manager.recall_preferences(
                "flagged noise promoted actions triage preferences", limit=10
            )

        workflow = build_triage_workflow()
        workflow_app = App(
            name="focus_triage",
            root_agent=workflow,
            plugins=[
                FocusObservabilityPlugin("triage_obs"),
                FocusGuardrailPlugin("triage_guard"),
            ],
        )
        runner = InMemoryRunner(app=workflow_app)
        session = await runner.session_service.create_session(
            app_name="focus_triage",
            user_id="system-scheduler",
            state={
                "run_id": run_id,
                "recalled_memories": recalled_memories,
                "force_deterministic": force_deterministic,
                "rater_retries": 0,
                "guardrail_blocks": 0,
            },
        )

        trigger_msg = genai_types.Content(
            role="user",
            parts=[genai_types.Part(text=f"Execute incremental delta triage run {run_id}")],
        )
        final_output: dict[str, Any] = {}
        try:
            async for event in runner.run_async(
                user_id="system-scheduler",
                session_id=session.id,
                new_message=trigger_msg,
            ):
                if isinstance(event.output, dict) and "outcome" in event.output:
                    final_output = event.output

            if not final_output:
                updated = await runner.session_service.get_session(
                    app_name="focus_triage",
                    user_id="system-scheduler",
                    session_id=session.id,
                )
                if updated and isinstance(updated.state.get("run_summary"), dict):
                    final_output = updated.state["run_summary"]

            duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            summary = TelemetryRunSummary(
                run_id=run_id,
                trace_id=trace_id,
                started_at=started_at,
                duration_ms=duration_ms,
                pipeline_mode=str(final_output.get("pipeline_mode", "deterministic")),
                outcome=final_output.get("outcome", "committed"),
                scanned_emails=int(final_output.get("scanned_emails", 0)),
                scanned_chats=int(final_output.get("scanned_chats", 0)),
                upserted_signals=int(final_output.get("upserted_signals", 0)),
                noise_filtered=int(final_output.get("noise_filtered", 0)),
                rater_retries=int(final_output.get("rater_retries", 0)),
                guardrail_blocks=int(final_output.get("guardrail_blocks", 0)),
                estimated_tokens_saved=int(final_output.get("estimated_tokens_saved", 0)),
            )
            root_span.set_attribute("focus.triage.outcome", summary.outcome)
            root_span.set_attribute("focus.triage.duration_ms", duration_ms)
            root_span.set_attribute("focus.triage.noise_filtered", summary.noise_filtered)
            root_span.set_attribute(
                "focus.triage.estimated_tokens_saved", summary.estimated_tokens_saved
            )

            store = get_focus_store()
            store.record_telemetry_run(summary.model_dump())
            store.record_audit_event(
                event_type=f"triage_{summary.outcome}",
                trace_id=trace_id,
                actor="triage_workflow",
                details=summary.model_dump(),
            )
            return summary
        except Exception as exc:
            duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            root_span.record_exception(exc)
            err_summary = TelemetryRunSummary(
                run_id=run_id,
                trace_id=trace_id,
                started_at=started_at,
                duration_ms=duration_ms,
                pipeline_mode="error",
                outcome="error",
            )
            get_focus_store().record_telemetry_run(err_summary.model_dump())
            raise
