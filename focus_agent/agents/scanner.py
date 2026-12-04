"""Agent 1: Scanning Agent — Parallel incremental Email & Chat delta scanners.

Responsibilities:
  1. Execute lightweight Email and Chat scans in parallel (ADK 2.x fan-out + JoinNode).
  2. Filter out already-seen messages/threads using persisted SQLite watermarks.
  3. Filter out unmonitored chat spaces (unless DM, Group Chat, or explicit @mention).
  4. Emit a typed CandidateBatch and route 'noop' (0-delta fast exit) or 'rate'.
"""

from __future__ import annotations

import logging
from typing import Any

from google.adk.agents import Agent
from google.adk.agents.context import Context
from google.adk.events.event import Event
from google.adk.models import Gemini
from google.genai import types as genai_types

from focus_agent.config import get_settings
from focus_agent.schemas import CandidateBatch, ChatMessageItem, EmailThreadItem, ScanBranchResult
from focus_agent.telemetry import get_tracer
from focus_agent.tools import (
    build_workspace_mcp_toolset,
    fetch_chat_thread,
    fetch_email_thread,
    get_workspace_store,
)

logger = logging.getLogger("focus_agent.agents.scanner")

SCANNER_STATIC_INSTRUCTION = """You are the FocusPulse Scanning Agent.
Your sole responsibility is incremental delta ingestion from synthetic workspace sources:
1. Query only messages or threads newer than the provided watermark (`sinceUtc`).
2. Never re-read unchanged threads whose `(messageCount, lastInternalDate, starred, unread)` already match `seenEmailThreads`.
3. Ignore unmonitored chat spaces unless the message is a Direct Message, Group Chat, or explicitly @mentions the owner.
4. Return normalized candidate records without making priority or drop judgments (that belongs to the Rating Agent).
"""


def create_email_scanner_agent() -> Agent:
    """Creates the ADK Email Scanner LlmAgent backed by MCP or direct tools."""
    settings = get_settings()
    tools: list[Any] = (
        [build_workspace_mcp_toolset(tool_filter=["search_email_threads", "get_email_thread"])]
        if settings.use_mcp_subprocess
        else [fetch_email_thread]
    )
    return Agent(
        name="email_scanner_agent",
        model=Gemini(model=settings.scanner_model),
        description="Scans synthetic email threads incrementally since the last watermark.",
        static_instruction=SCANNER_STATIC_INSTRUCTION,
        instruction="Scan new or changed email threads using watermark {since_utc?}.",
        tools=tools,
        generate_content_config=genai_types.GenerateContentConfig(temperature=0.0),
    )


def create_chat_scanner_agent() -> Agent:
    """Creates the ADK Chat Scanner LlmAgent backed by MCP or direct tools."""
    settings = get_settings()
    tools: list[Any] = (
        [build_workspace_mcp_toolset(tool_filter=["search_chat_messages", "get_chat_thread"])]
        if settings.use_mcp_subprocess
        else [fetch_chat_thread]
    )
    return Agent(
        name="chat_scanner_agent",
        model=Gemini(model=settings.scanner_model),
        description="Scans synthetic team chat spaces, DMs, and @mentions since the last watermark.",
        static_instruction=SCANNER_STATIC_INSTRUCTION,
        instruction="Scan new chat messages in monitored spaces since {since_utc?}.",
        tools=tools,
        generate_content_config=genai_types.GenerateContentConfig(temperature=0.0),
    )


def scan_emails_node(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    """Workflow parallel branch 1: scans synthetic email threads and computes delta."""
    tracer = get_tracer()
    with tracer.start_as_current_span("focus.scanner.email") as span:
        delta_ctx = node_input
        since_utc = str(delta_ctx.get("sinceUtc") or "")
        seen_emails: dict[str, dict[str, Any]] = delta_ctx.get("seenEmailThreads") or {}

        store = get_workspace_store()
        # Lightweight summary scans (mirrors unread + starred + recent watermark queries)
        summaries_by_id: dict[str, dict[str, Any]] = {}
        for batch in (
            store.search_email_threads(since_utc=since_utc or None, limit=40),
            store.search_email_threads(unread_only=True, limit=30),
            store.search_email_threads(starred_only=True, limit=20),
        ):
            for item in batch:
                summaries_by_id[item["thread_id"]] = item

        candidates: list[EmailThreadItem] = []
        updated_seen: dict[str, dict[str, Any]] = {}
        skipped_seen = 0

        for tid, summary in summaries_by_id.items():
            prev = seen_emails.get(tid)
            unchanged = (
                prev is not None
                and int(prev.get("messageCount", -1)) == int(summary["message_count"])
                and str(prev.get("lastInternalDate", "")) == str(summary["last_internal_date"])
                and bool(prev.get("starred", False)) == bool(summary["starred"])
                and bool(prev.get("unread", False)) == bool(summary["unread"])
            )
            updated_seen[tid] = {
                "messageCount": int(summary["message_count"]),
                "lastInternalDate": str(summary["last_internal_date"]),
                "starred": bool(summary["starred"]),
                "unread": bool(summary["unread"]),
            }
            if unchanged:
                skipped_seen += 1
                continue
            full_thread = store.get_email_thread(tid)
            if full_thread:
                candidates.append(EmailThreadItem.model_validate(full_thread))

        span.set_attribute("focus.scanner.source", "email")
        span.set_attribute("focus.scanner.scanned_count", len(summaries_by_id))
        span.set_attribute("focus.scanner.delta_count", len(candidates))
        span.set_attribute("focus.scanner.skipped_seen", skipped_seen)

        result = ScanBranchResult(
            source="email",
            scanned_count=len(summaries_by_id),
            new_or_changed_count=len(candidates),
            skipped_seen_count=skipped_seen,
            email_candidates=candidates,
            seen_email_threads=updated_seen,
        )
        return result.model_dump()


def scan_chats_node(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    """Workflow parallel branch 2: scans synthetic chat spaces/DMs/@mentions and computes delta."""
    tracer = get_tracer()
    with tracer.start_as_current_span("focus.scanner.chat") as span:
        delta_ctx = node_input
        since_utc = str(delta_ctx.get("sinceUtc") or "")
        monitored_spaces = set(delta_ctx.get("monitoredSpaces") or [])
        seen_chat_ids = set(delta_ctx.get("recentSeenChatIds") or [])

        store = get_workspace_store()
        raw_by_id: dict[str, dict[str, Any]] = {}
        for batch in (
            store.search_chat_messages(unread_only=True, limit=40),
            store.search_chat_messages(since_utc=since_utc or None, mentions_only=True, limit=30),
            store.search_chat_messages(
                since_utc=since_utc or None,
                conversation_types=["DIRECT_MESSAGE", "GROUP_CHAT"],
                limit=30,
            ),
            store.search_chat_messages(
                since_utc=since_utc or None,
                spaces=list(monitored_spaces) or None,
                limit=40,
            ),
        ):
            for msg in batch:
                raw_by_id[msg["message_id"]] = msg

        candidates: list[ChatMessageItem] = []
        new_seen: list[dict[str, str]] = []
        skipped_seen = 0
        dropped_scope = 0

        for mid, msg in raw_by_id.items():
            if mid in seen_chat_ids:
                skipped_seen += 1
                continue
            new_seen.append({"id": mid, "ts": str(msg["created_at"])})
            in_scope = (
                msg["conversation_type"] in ("DIRECT_MESSAGE", "GROUP_CHAT")
                or bool(msg["mentions_owner"])
                or msg["space"] in monitored_spaces
            )
            if not in_scope:
                dropped_scope += 1
                continue
            candidates.append(ChatMessageItem.model_validate(msg))

        span.set_attribute("focus.scanner.source", "chat")
        span.set_attribute("focus.scanner.scanned_count", len(raw_by_id))
        span.set_attribute("focus.scanner.delta_count", len(candidates))
        span.set_attribute("focus.scanner.skipped_seen", skipped_seen)
        span.set_attribute("focus.scanner.dropped_scope", dropped_scope)

        result = ScanBranchResult(
            source="chat",
            scanned_count=len(raw_by_id),
            new_or_changed_count=len(candidates),
            skipped_seen_count=skipped_seen,
            dropped_out_of_scope_count=dropped_scope,
            chat_candidates=candidates,
            seen_chat_ids=new_seen,
        )
        return result.model_dump()


def merge_and_route_delta_node(ctx: Context, node_input: dict[str, Any]) -> Event:
    """Merges parallel email+chat scans and routes to 'noop' (0-delta fast exit) or 'rate'."""
    tracer = get_tracer()
    with tracer.start_as_current_span("focus.scanner.merge_and_route") as span:
        email_branch = ScanBranchResult.model_validate(node_input.get("scan_emails_node", {}))
        chat_branch = ScanBranchResult.model_validate(node_input.get("scan_chats_node", {}))

        run_id = str(ctx.state.get("run_id") or "run-unknown")
        now_utc = str(ctx.state.get("now_utc") or "")

        batch = CandidateBatch(
            run_id=run_id,
            now_utc=now_utc,
            scanned_chat_messages=chat_branch.scanned_count,
            scanned_email_threads=email_branch.scanned_count,
            skipped_seen_count=email_branch.skipped_seen_count + chat_branch.skipped_seen_count,
            dropped_out_of_scope_count=chat_branch.dropped_out_of_scope_count,
            email_candidates=email_branch.email_candidates,
            chat_candidates=chat_branch.chat_candidates,
            seen_chat_ids=chat_branch.seen_chat_ids,
            seen_email_threads=email_branch.seen_email_threads,
        )
        route = "rate" if batch.has_new_items else "noop"
        span.set_attribute("focus.scanner.route", route)
        span.set_attribute("focus.scanner.email_candidates", len(batch.email_candidates))
        span.set_attribute("focus.scanner.chat_candidates", len(batch.chat_candidates))
        span.set_attribute("focus.scanner.skipped_seen_total", batch.skipped_seen_count)

        logger.info(
            "Scanner merged delta: emails=%d chats=%d skipped_seen=%d -> route=%s",
            len(batch.email_candidates),
            len(batch.chat_candidates),
            batch.skipped_seen_count,
            route,
            extra={"run_id": run_id, "agent_name": "scanner"},
        )
        event_kwargs: dict[str, Any] = {
            "output": batch.model_dump(),
            "route": route,
            "state": {
                "candidate_batch": batch.model_dump(),
                "rater_attempt": 0,
                "validation_feedback": "",
            },
        }
        return Event(**event_kwargs)
