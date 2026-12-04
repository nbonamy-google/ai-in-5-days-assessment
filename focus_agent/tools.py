"""ADK FunctionTools and McpToolset factory for FocusPulse agents.

Cleanly separates:
  - Read tools (safe, idempotent workspace & dashboard queries)
  - Draft tools (non-destructive email draft creation)
  - HITL-gated external write tools wrapped in FunctionTool(..., require_confirmation=True)
  - Standard MCP client connection via ADK McpToolset over stdio
"""

from __future__ import annotations

import os
import sys
from typing import Any

from google.adk.tools import FunctionTool, ToolContext
from google.adk.tools.mcp_tool import McpToolset
from google.adk.tools.mcp_tool.mcp_session_manager import StdioConnectionParams
from mcp import StdioServerParameters

from focus_agent.config import get_settings
from focus_agent.storage.focus_db import FocusStore
from focus_agent.synthetic.workspace_store import SyntheticWorkspaceStore


def get_workspace_store() -> SyntheticWorkspaceStore:
    settings = get_settings()
    return SyntheticWorkspaceStore(settings.workspace_db_path)


def get_focus_store() -> FocusStore:
    settings = get_settings()
    return FocusStore(
        settings.resolved_data_dir,
        owner_name=settings.owner_name,
        owner_email=settings.owner_email,
        timezone=settings.timezone,
        monitored_spaces=settings.monitored_spaces,
    )


def build_workspace_mcp_toolset(tool_filter: list[str] | None = None) -> McpToolset:
    """Creates an ADK McpToolset connected to the local synthetic Workspace MCP server."""
    settings = get_settings()
    env = dict(os.environ)
    env["FOCUS_DATA_DIR"] = str(settings.resolved_data_dir)
    return McpToolset(
        connection_params=StdioConnectionParams(
            server_params=StdioServerParameters(
                command=sys.executable,
                args=["-m", "focus_agent.mcp_server.server"],
                env=env,
            )
        ),
        tool_filter=tool_filter,
    )


# ------------------------------------------------------------------
# Read Tools (safe, non-destructive)
# ------------------------------------------------------------------
def fetch_email_thread(thread_id: str, tool_context: ToolContext | None = None) -> dict[str, Any]:
    """Fetch the complete synthetic email thread history by thread_id."""
    if not thread_id.strip():
        return {"status": "error", "message": "thread_id must be a non-empty string."}
    thread = get_workspace_store().get_email_thread(thread_id.strip())
    if not thread:
        return {"status": "not_found", "message": f"Email thread '{thread_id}' not found."}
    if tool_context is not None:
        sources = list(tool_context.state.get("grounded_sources", []))
        label = f"Email thread: {thread['subject']} ({thread_id})"
        if label not in sources:
            sources.append(label)
            tool_context.state["grounded_sources"] = sources
    return {"status": "ok", "thread": thread}


def fetch_chat_thread(thread_id: str, tool_context: ToolContext | None = None) -> dict[str, Any]:
    """Fetch all messages in a synthetic chat thread by thread_id."""
    if not thread_id.strip():
        return {"status": "error", "message": "thread_id must be a non-empty string."}
    messages = get_workspace_store().get_chat_thread(thread_id.strip())
    if not messages:
        return {"status": "not_found", "message": f"Chat thread '{thread_id}' not found."}
    if tool_context is not None:
        sources = list(tool_context.state.get("grounded_sources", []))
        label = f"Chat thread: {messages[0]['space']} ({thread_id})"
        if label not in sources:
            sources.append(label)
            tool_context.state["grounded_sources"] = sources
    return {"status": "ok", "count": len(messages), "messages": messages}


def search_knowledge_base(
    query: str, limit: int = 3, tool_context: ToolContext | None = None
) -> dict[str, Any]:
    """Search the synthetic Northstar Labs knowledge base for runbooks, policies, and ADRs."""
    if not query.strip():
        return {"status": "error", "message": "query must be a non-empty string."}
    docs = get_workspace_store().search_knowledge_base(query.strip(), limit=limit)
    if not docs:
        return {
            "status": "no_match",
            "message": f"No knowledge base document matched '{query}'.",
            "documents": [],
        }
    if tool_context is not None:
        sources = list(tool_context.state.get("grounded_sources", []))
        for doc in docs:
            label = f"{doc['doc_id']}: {doc['title']}"
            if label not in sources:
                sources.append(label)
        tool_context.state["grounded_sources"] = sources
    return {"status": "ok", "count": len(docs), "documents": docs}


def list_focus_signals(bucket: str = "all") -> dict[str, Any]:
    """List currently active FocusPulse signals filtered by bucket ('action', 'inbox', or 'all')."""
    payload = get_focus_store().get_dashboard_payload()
    signals = [
        s
        for s in payload["signals"]
        if s["status"] in ("active", "resurfaced") and (bucket == "all" or s["bucket"] == bucket)
    ]
    return {
        "status": "ok",
        "count": len(signals),
        "signals": [
            {
                "id": s["id"],
                "bucket": s["bucket"],
                "tier": s["tier"],
                "status": s["status"],
                "title": s["title"],
                "dueDate": s["dueDate"],
                "source": s["source"],
                "sourceThreadId": s["sourceThreadId"],
                "channel": s["channel"],
                "senders": s["senders"],
            }
            for s in signals
        ],
    }


def get_signal_dossier(signal_id: str) -> dict[str, Any]:
    """Return the complete FocusPulse dossier for a specific signal_id."""
    if not signal_id.strip():
        return {"status": "error", "message": "signal_id is required."}
    try:
        signal = get_focus_store().get_signal(signal_id.strip())
    except KeyError:
        return {"status": "not_found", "message": f"Signal '{signal_id}' not found."}
    return {"status": "ok", "signal": signal}


# ------------------------------------------------------------------
# Safe Non-Destructive Write Tool
# ------------------------------------------------------------------
def create_email_draft(thread_id: str, to_email: str, subject: str, body: str) -> dict[str, Any]:
    """Save a non-destructive email reply draft for human review (never sends)."""
    if not thread_id.strip() or not to_email.strip() or not body.strip():
        return {"status": "error", "message": "thread_id, to_email, and body are required."}
    return get_workspace_store().create_email_draft(
        thread_id=thread_id.strip(),
        to_email=to_email.strip(),
        subject=subject.strip() or "Re: Follow-up",
        body=body.strip(),
    )


# ------------------------------------------------------------------
# HITL-Gated Write Tools (require explicit user confirmation!)
# ------------------------------------------------------------------
def send_email_reply(thread_id: str, to_email: str, body: str) -> dict[str, Any]:
    """Send an email reply into a synthetic email thread. Requires explicit human confirmation."""
    if not thread_id.strip() or not to_email.strip() or not body.strip():
        return {"status": "error", "message": "thread_id, to_email, and body are required."}
    return get_workspace_store().send_email_reply(
        thread_id=thread_id.strip(),
        to_email=to_email.strip(),
        body=body.strip(),
    )


def post_chat_reply(space: str, thread_id: str, body: str) -> dict[str, Any]:
    """Post a chat reply to a synthetic space or DM. Requires explicit human confirmation."""
    if not space.strip() or not thread_id.strip() or not body.strip():
        return {"status": "error", "message": "space, thread_id, and body are required."}
    return get_workspace_store().post_chat_reply(
        space=space.strip(),
        thread_id=thread_id.strip(),
        body=body.strip(),
    )


def create_action_task(
    signal_id: str, title: str, due_date: str = "", priority: str = "P1"
) -> dict[str, Any]:
    """Create a tracked follow-up task linked to a signal. Requires explicit human confirmation."""
    if not signal_id.strip() or not title.strip():
        return {"status": "error", "message": "signal_id and title are required."}
    return get_workspace_store().create_action_task(
        signal_id=signal_id.strip(),
        title=title.strip(),
        due_date=due_date.strip() or None,
        priority=priority.strip() or "P1",
    )


# ADK FunctionTool instances with native HITL confirmation pausing
send_email_reply_tool = FunctionTool(send_email_reply, require_confirmation=True)
post_chat_reply_tool = FunctionTool(post_chat_reply, require_confirmation=True)
create_action_task_tool = FunctionTool(create_action_task, require_confirmation=True)
