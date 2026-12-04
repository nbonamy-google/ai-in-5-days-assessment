"""Strict Pydantic v2 schemas shared across FocusPulse agents, MCP tools, and API."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

Bucket = Literal["action", "inbox"]
Tier = Literal["P0", "P1", "P2", "DIGEST"]
SourceType = Literal["chat", "email", "both"]
DismissKind = Literal["read", "noise"]
SignalStatus = Literal["active", "done", "dismissed", "resurfaced"]


class SignalLink(BaseModel):
    """Validated external or synthetic reference link attached to a signal."""

    label: str = Field(..., min_length=1, max_length=120)
    url: str = Field(..., min_length=1, max_length=500)


class ChatMessageItem(BaseModel):
    """Normalized synthetic team chat message returned by the MCP server."""

    message_id: str
    space: str
    conversation_type: Literal["DIRECT_MESSAGE", "GROUP_CHAT", "SPACE"]
    sender_name: str
    sender_email: str
    mentions_owner: bool = False
    unread: bool = True
    created_at: str  # ISO-8601 UTC
    thread_id: str
    body: str
    url: str = ""


class EmailMessageItem(BaseModel):
    """Single message within a synthetic email thread."""

    message_id: str
    sender_name: str
    sender_email: str
    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    sent_at: str  # ISO-8601 UTC
    body: str


class EmailThreadItem(BaseModel):
    """Normalized synthetic email thread returned by the MCP server."""

    thread_id: str
    subject: str
    sender_name: str
    sender_email: str
    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    unread: bool = True
    starred: bool = False
    is_automated: bool = False
    message_count: int = 1
    last_internal_date: str  # ISO-8601 UTC
    snippet: str
    messages: list[EmailMessageItem] = Field(default_factory=list)
    url: str = ""


class ScanBranchResult(BaseModel):
    """Structured output produced by either the Email or Chat scanner branch."""

    source: Literal["email", "chat"]
    scanned_count: int = 0
    new_or_changed_count: int = 0
    skipped_seen_count: int = 0
    dropped_out_of_scope_count: int = 0
    email_candidates: list[EmailThreadItem] = Field(default_factory=list)
    chat_candidates: list[ChatMessageItem] = Field(default_factory=list)
    seen_chat_ids: list[dict[str, str]] = Field(default_factory=list)
    seen_email_threads: dict[str, dict[str, Any]] = Field(default_factory=dict)


class CandidateBatch(BaseModel):
    """Merged, deduplicated delta batch handed from Scanning Agent to Rating Agent."""

    run_id: str
    now_utc: str
    scanned_chat_messages: int = 0
    scanned_email_threads: int = 0
    skipped_seen_count: int = 0
    dropped_out_of_scope_count: int = 0
    email_candidates: list[EmailThreadItem] = Field(default_factory=list)
    chat_candidates: list[ChatMessageItem] = Field(default_factory=list)
    seen_chat_ids: list[dict[str, str]] = Field(default_factory=list)
    seen_email_threads: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @property
    def has_new_items(self) -> bool:
        return bool(self.email_candidates or self.chat_candidates)


class UpsertSignalInput(BaseModel):
    """Single atomic signal produced by the Rating & Triage Agent."""

    id: str = Field(..., min_length=1, max_length=120)
    bucket: Bucket
    tier: Tier
    source: SourceType
    qualification_reason: str = Field(default="", max_length=160)
    score: int = Field(default=50, ge=0, le=100)
    unread: bool = False
    starred: bool = False
    channel: str = Field(default="", max_length=160)
    senders: str = Field(default="", max_length=240)
    timestamp: str = Field(default="", max_length=80)
    last_activity_ts: str = Field(..., description="ISO-8601 UTC timestamp of newest activity")
    revision_note: str | None = Field(default=None, max_length=240)
    due_date: str | None = Field(default=None, description="Optional YYYY-MM-DD deadline")
    title: str = Field(..., min_length=1, max_length=200)
    summary: str = Field(default="", max_length=600)
    rationale: str = Field(default="", max_length=400)
    action: str = Field(default="", max_length=400)
    links: list[SignalLink] = Field(default_factory=list)
    source_thread_id: str = Field(default="", max_length=120)


class DeltaPatch(BaseModel):
    """Structured incremental triage patch output by the Rating & Triage Agent."""

    run_utc: str
    scanned_chat_messages: int = 0
    scanned_email_threads: int = 0
    new_noise_filtered: int = 0
    filtered_noise_summary: str = ""
    seen_chat_message_ids: list[dict[str, str]] = Field(default_factory=list)
    seen_email_threads: dict[str, dict[str, Any]] = Field(default_factory=dict)
    upsert_signals: list[UpsertSignalInput] = Field(default_factory=list)
    retire_signal_ids: list[str] = Field(default_factory=list)


class ValidationResult(BaseModel):
    """Critic/Guardrail output verifying a DeltaPatch before database commit."""

    valid: bool
    violations: list[str] = Field(default_factory=list)
    sanitized_patch: DeltaPatch | None = None


class PendingConfirmation(BaseModel):
    """Represents a Human-in-the-Loop (HITL) confirmation pause from the Execution Agent."""

    confirmation_id: str
    session_id: str
    signal_id: str
    tool_name: str
    tool_args: dict[str, Any]
    hint: str
    created_at: str


class ExecutionResponse(BaseModel):
    """Structured API response from the Execution Agent."""

    session_id: str
    signal_id: str
    reply_markdown: str
    grounded_sources: list[str] = Field(default_factory=list)
    pending_confirmation: PendingConfirmation | None = None
    executed_actions: list[dict[str, Any]] = Field(default_factory=list)
    mode: Literal["llm", "deterministic"] = "llm"
    trace_id: str = ""


class TelemetryRunSummary(BaseModel):
    """Persisted telemetry metrics for a single pipeline execution."""

    run_id: str
    trace_id: str
    started_at: str
    duration_ms: float
    pipeline_mode: str
    outcome: Literal["committed", "noop_fast_exit", "error"]
    scanned_emails: int = 0
    scanned_chats: int = 0
    upserted_signals: int = 0
    noise_filtered: int = 0
    rater_retries: int = 0
    guardrail_blocks: int = 0
    estimated_tokens_saved: int = 0
