"""Root ADK module for FocusPulse (exports `root_agent`, `triage_workflow`, and `app`).

Standard ADK entrypoint compatible with `adk web`, `adk api_server`, `adk eval`,
and the FastAPI Focus Dashboard server.
"""

from __future__ import annotations

from typing import Any

from google.adk.agents import Agent
from google.adk.agents.callback_context import CallbackContext
from google.adk.apps import App, ResumabilityConfig
from google.adk.apps.app import EventsCompactionConfig
from google.adk.models import Gemini
from google.adk.tools.preload_memory_tool import PreloadMemoryTool
from google.genai import types as genai_types

from focus_agent.agents.executor import create_executor_agent
from focus_agent.agents.pipeline import build_triage_workflow, run_triage_pipeline
from focus_agent.config import get_settings
from focus_agent.guardrails import FocusGuardrailPlugin
from focus_agent.storage.memory import FocusMemoryManager, create_memory_service
from focus_agent.telemetry import FocusObservabilityPlugin, setup_telemetry
from focus_agent.tools import get_focus_store, get_signal_dossier, list_focus_signals

setup_telemetry()


async def run_delta_triage_tool() -> dict[str, Any]:
    """Run the 3-agent Scanning -> Rating -> Commit delta triage workflow right now."""
    settings = get_settings()
    memory_manager = FocusMemoryManager(create_memory_service(settings.memory_db_path))
    summary = await run_triage_pipeline(memory_manager=memory_manager)
    return {"status": "ok", "summary": summary.model_dump()}


async def _init_coordinator_state(callback_context: CallbackContext) -> None:
    """Initializes instruction template keys on first turn so templates never raise KeyError."""
    store = get_focus_store()
    if "owner_name" not in callback_context.state:
        callback_context.state["owner_name"] = store.owner_name
    if "timezone" not in callback_context.state:
        callback_context.state["timezone"] = store.timezone
    if "agent_resources" not in callback_context.state:
        callback_context.state["agent_resources"] = store.load_agent_resources()
    if "signal_dossier" not in callback_context.state:
        callback_context.state["signal_dossier"] = "(Select a signal or call list_focus_signals)"
    return None


COORDINATOR_STATIC_INSTRUCTION = """You are FocusPulse Coordinator, the orchestrator for a 3-agent productivity system:
1. Scanning & Rating Pipeline (`run_delta_triage_tool`): runs the ADK 2.x Graph Workflow
   (Parallel Email+Chat Scanners -> 0-Delta Fast-Exit -> Policy Rating Agent -> Critic Loop -> Atomic Commit).
2. Dashboard Inspection (`list_focus_signals`, `get_signal_dossier`): summarizes P0/P1/P2/DIGEST items.
3. Grounded Execution (`focus_executor_agent` sub-agent): delegates deep thread investigation,
   knowledge-base grounding, drafting, and HITL-confirmed reply/task execution.

Always keep answers concise, actionable, and strictly grounded in tool outputs.
"""

_settings = get_settings()

# Exported ADK artifacts
triage_workflow = build_triage_workflow()
executor_agent = create_executor_agent()

root_agent = Agent(
    name="focus_coordinator",
    model=Gemini(model=_settings.coordinator_model),
    description=(
        "FocusPulse 3-Agent Coordinator managing incremental Email/Chat delta triage, "
        "priority review, and HITL-confirmed grounded execution."
    ),
    static_instruction=COORDINATOR_STATIC_INSTRUCTION,
    instruction=(
        "Assisting {owner_name?} (timezone: {timezone?}). "
        "Delegate signal drafting or external actions to `focus_executor_agent`."
    ),
    tools=[
        PreloadMemoryTool(),
        run_delta_triage_tool,
        list_focus_signals,
        get_signal_dossier,
    ],
    sub_agents=[executor_agent],
    before_agent_callback=_init_coordinator_state,
    generate_content_config=genai_types.GenerateContentConfig(temperature=0.2),
)

app = App(
    name="focus_agent",
    root_agent=root_agent,
    resumability_config=ResumabilityConfig(is_resumable=True),
    events_compaction_config=EventsCompactionConfig(
        compaction_interval=8,
        overlap_size=2,
    ),
    plugins=[
        FocusObservabilityPlugin(),
        FocusGuardrailPlugin(),
    ],
)
