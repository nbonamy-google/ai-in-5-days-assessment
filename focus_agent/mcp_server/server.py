"""FastMCP Workspace Server for FocusPulse.

Exposes strictly synthetic Email, Team Chat, Knowledge Base, Draft, and Task tools
over standard Model Context Protocol (stdio or Streamable HTTP), keeping agent logic
decoupled from any proprietary workspace backend.
"""

from __future__ import annotations

import os
import pathlib
from typing import Any

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer
except ImportError:  # pragma: no cover - compatibility with mcp 1.x
    from mcp.server.fastmcp import FastMCP as _MCPServer  # type: ignore[attr-defined,no-redef]

from focus_agent.synthetic.workspace_store import SyntheticWorkspaceStore


def _get_store() -> SyntheticWorkspaceStore:
    data_dir = pathlib.Path(os.environ.get("FOCUS_DATA_DIR", "./data")).expanduser().resolve()
    return SyntheticWorkspaceStore(data_dir / "synthetic_workspace.db")


mcp = _MCPServer(
    name="focuspulse-synthetic-workspace",
    instructions=(
        "Synthetic Email, Team Chat, Knowledge Base, and Task tools for FocusPulse. "
        "All data is strictly synthetic (Northstar Labs)."
    ),
)


@mcp.tool()
def search_email_threads(
    since_utc: str = "",
    unread_only: bool = False,
    starred_only: bool = False,
    limit: int = 30,
) -> dict[str, Any]:
    """Search synthetic email thread summaries with optional delta timestamp and status filters.

    Args:
        since_utc: Optional ISO-8601 UTC watermark to return only recent/updated threads.
        unread_only: If True, return only unread threads.
        starred_only: If True, return only starred threads.
        limit: Maximum threads to return (1-100).
    """
    store = _get_store()
    threads = store.search_email_threads(
        since_utc=since_utc or None,
        unread_only=unread_only,
        starred_only=starred_only,
        limit=limit,
    )
    return {"status": "ok", "count": len(threads), "threads": threads}


@mcp.tool()
def get_email_thread(thread_id: str) -> dict[str, Any]:
    """Retrieve the complete message history for a specific synthetic email thread.

    Args:
        thread_id: Unique synthetic email thread identifier (e.g. 'email-finops-q2').
    """
    if not thread_id.strip():
        return {"status": "error", "message": "thread_id is required."}
    store = _get_store()
    thread = store.get_email_thread(thread_id.strip())
    if not thread:
        return {"status": "not_found", "message": f"Email thread '{thread_id}' was not found."}
    return {"status": "ok", "thread": thread}


@mcp.tool()
def search_chat_messages(
    since_utc: str = "",
    spaces: list[str] | None = None,
    mentions_only: bool = False,
    unread_only: bool = False,
    conversation_types: list[str] | None = None,
    limit: int = 40,
) -> dict[str, Any]:
    """Search synthetic team chat messages across spaces, DMs, and @mentions.

    Args:
        since_utc: Optional ISO-8601 UTC watermark for incremental delta scanning.
        spaces: Optional list of space names (e.g. ['#eng-platform', '#ai-research']).
        mentions_only: If True, return only messages explicitly mentioning the owner.
        unread_only: If True, return only unread messages.
        conversation_types: Optional filter list ('DIRECT_MESSAGE', 'GROUP_CHAT', 'SPACE').
        limit: Maximum messages to return (1-100).
    """
    store = _get_store()
    messages = store.search_chat_messages(
        since_utc=since_utc or None,
        spaces=spaces,
        mentions_only=mentions_only,
        unread_only=unread_only,
        conversation_types=conversation_types,
        limit=limit,
    )
    return {"status": "ok", "count": len(messages), "messages": messages}


@mcp.tool()
def get_chat_thread(thread_id: str) -> dict[str, Any]:
    """Retrieve all messages in a synthetic chat thread in chronological order.

    Args:
        thread_id: Unique synthetic chat thread identifier.
    """
    if not thread_id.strip():
        return {"status": "error", "message": "thread_id is required."}
    store = _get_store()
    messages = store.get_chat_thread(thread_id.strip())
    if not messages:
        return {"status": "not_found", "message": f"Chat thread '{thread_id}' was not found."}
    return {"status": "ok", "count": len(messages), "messages": messages}


@mcp.tool()
def search_knowledge_base(query: str, limit: int = 3) -> dict[str, Any]:
    """Search the synthetic Northstar Labs knowledge base for runbooks, policies, and ADRs.

    Args:
        query: Keywords describing the topic, doc ID, or runbook needed.
        limit: Maximum documents to return (default 3).
    """
    if not query.strip():
        return {"status": "error", "message": "query must be non-empty."}
    store = _get_store()
    docs = store.search_knowledge_base(query.strip(), limit=limit)
    if not docs:
        return {
            "status": "no_match",
            "message": f"No knowledge base documents matched '{query}'.",
            "documents": [],
        }
    return {"status": "ok", "count": len(docs), "documents": docs}


@mcp.tool()
def create_email_draft(thread_id: str, to_email: str, subject: str, body: str) -> dict[str, Any]:
    """Save a non-destructive email reply draft for human review (does not send).

    Args:
        thread_id: Synthetic email thread ID to attach the draft to.
        to_email: Recipient synthetic email address.
        subject: Reply subject line.
        body: Draft plain-text message body.
    """
    if not thread_id.strip() or not to_email.strip() or not body.strip():
        return {"status": "error", "message": "thread_id, to_email, and body are required."}
    return _get_store().create_email_draft(
        thread_id=thread_id.strip(),
        to_email=to_email.strip(),
        subject=subject.strip() or "Re: Follow-up",
        body=body.strip(),
    )


@mcp.tool()
def send_email_reply(thread_id: str, to_email: str, body: str) -> dict[str, Any]:
    """Send an email reply into a synthetic thread (must be HITL-confirmed by caller).

    Args:
        thread_id: Synthetic email thread ID.
        to_email: Recipient synthetic email address.
        body: Plain-text reply body.
    """
    if not thread_id.strip() or not to_email.strip() or not body.strip():
        return {"status": "error", "message": "thread_id, to_email, and body are required."}
    return _get_store().send_email_reply(
        thread_id=thread_id.strip(),
        to_email=to_email.strip(),
        body=body.strip(),
    )


@mcp.tool()
def post_chat_reply(space: str, thread_id: str, body: str) -> dict[str, Any]:
    """Post a chat reply to a synthetic space or DM (must be HITL-confirmed by caller).

    Args:
        space: Target space or DM label (e.g. '#eng-platform' or 'DM: Devon Brooks').
        thread_id: Synthetic chat thread ID.
        body: Message text to post.
    """
    if not space.strip() or not thread_id.strip() or not body.strip():
        return {"status": "error", "message": "space, thread_id, and body are required."}
    return _get_store().post_chat_reply(
        space=space.strip(),
        thread_id=thread_id.strip(),
        body=body.strip(),
    )


@mcp.tool()
def create_action_task(
    signal_id: str, title: str, due_date: str = "", priority: str = "P1"
) -> dict[str, Any]:
    """Create a synthetic follow-up task linked to a FocusPulse signal.

    Args:
        signal_id: FocusPulse signal ID.
        title: Concise task title.
        due_date: Optional ISO date (YYYY-MM-DD).
        priority: Priority tier ('P0', 'P1', or 'P2').
    """
    if not signal_id.strip() or not title.strip():
        return {"status": "error", "message": "signal_id and title are required."}
    return _get_store().create_action_task(
        signal_id=signal_id.strip(),
        title=title.strip(),
        due_date=due_date.strip() or None,
        priority=priority.strip() or "P1",
    )


def main() -> None:
    """Runs the FocusPulse Synthetic Workspace MCP server over stdio."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
