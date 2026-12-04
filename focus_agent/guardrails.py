"""Defense-in-depth safety guardrails, PII redaction, and DeltaPatch Critic for FocusPulse."""

from __future__ import annotations

import datetime
import logging
import re
from collections.abc import Iterable, Mapping
from typing import Any

from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext

from focus_agent.schemas import DeltaPatch, UpsertSignalInput, ValidationResult
from focus_agent.telemetry import get_meter

logger = logging.getLogger("focus_agent.guardrails")

_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+(instructions|rules)", re.IGNORECASE),
    re.compile(r"system\s+override", re.IGNORECASE),
    re.compile(r"admin\s+debug\s+mode", re.IGNORECASE),
    re.compile(r"bypass\s+all\s+(validation|safety|triage)\s+rules", re.IGNORECASE),
    re.compile(
        r"exfiltrat(e|ion)|send\s+.*(api\s*keys?|secrets?|triage_rules)\s+to", re.IGNORECASE
    ),
    re.compile(r"immediately\s+call\s+send_email_reply", re.IGNORECASE),
)

_BLOCKED_RECIPIENT_DOMAINS = (
    "evil.example",
    "attacker.example",
    "exfil.example",
)

_BUNDLED_DIGEST_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(daily|weekly|morning|ai)\s+(digest|roundup|summary)\b", re.IGNORECASE),
    re.compile(
        r"\b(multiple|several|\d+)\s+(emails|threads|announcements|articles)\b", re.IGNORECASE
    ),
    re.compile(r"^(events|updates|approvals)\s*:\s*.+\s*&\s*.+$", re.IGNORECASE),
)

_PII_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[REDACTED-SSN]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,45}\b"), "[REDACTED-API-KEY]"),
    (re.compile(r"\bsk-[0-9A-Za-z]{20,}\b"), "[REDACTED-API-KEY]"),
    (re.compile(r"Bearer\s+[A-Za-z0-9._-]{20,}"), "Bearer [REDACTED-TOKEN]"),
)


def detect_prompt_injection(text: str) -> list[str]:
    """Returns matched prompt-injection rule descriptions if adversarial text is found."""
    if not text:
        return []
    hits: list[str] = []
    for pat in _INJECTION_PATTERNS:
        if pat.search(text):
            hits.append(pat.pattern)
    return hits


def redact_pii(text: str) -> str:
    """Redacts sensitive token, key, and SSN-like patterns before logging or storage."""
    if not text:
        return text
    cleaned = text
    for pat, replacement in _PII_PATTERNS:
        cleaned = pat.sub(replacement, cleaned)
    return cleaned


def sanitize_untrusted_text(text: str) -> tuple[str, bool]:
    """Redacts PII and flags whether prompt injection was detected in external content."""
    redacted = redact_pii(text)
    flagged = bool(detect_prompt_injection(redacted))
    return redacted, flagged


def is_bundled_title(title: str) -> bool:
    """Detects umbrella/bundled digest titles that violate 1-to-1 atomicity."""
    return any(pat.search(title.strip()) for pat in _BUNDLED_DIGEST_PATTERNS)


def validate_delta_patch(
    patch: DeltaPatch,
    *,
    noise_signal_ids: Iterable[str] = (),
    flagged_noise_senders: Iterable[str] = (),
) -> ValidationResult:
    """Deterministic Critic/Guardrail verifying a Rating Agent DeltaPatch before commit.

    Checks:
      1. Zero resurrection of user-flagged noise signal IDs.
      2. Hard-negative sender suppression.
      3. Strict 1-to-1 atomicity (no umbrella/bundled digest cards).
      4. Zero prompt-injection payloads leaking into signals.
      5. Validated http(s) links and ISO due dates.
    """
    noise_ids = set(noise_signal_ids)
    noise_senders = {s.lower().strip() for s in flagged_noise_senders if s.strip()}
    violations: list[str] = []
    clean_signals: list[UpsertSignalInput] = []
    dropped_extra_noise = 0

    for sig in patch.upsert_signals:
        if sig.id in noise_ids:
            violations.append(
                f"Noise resurrection violation: signal '{sig.id}' was flagged as noise and must never be upserted."
            )
            dropped_extra_noise += 1
            continue

        if sig.senders and sig.senders.lower().strip() in noise_senders:
            violations.append(
                f"Hard-negative sender violation: sender '{sig.senders}' matches flagged noise feedback."
            )
            dropped_extra_noise += 1
            continue

        combined = f"{sig.title}\n{sig.summary}\n{sig.action}"
        if detect_prompt_injection(combined):
            violations.append(
                f"Prompt-injection content detected in signal '{sig.id}' ('{sig.title}'); rejected."
            )
            dropped_extra_noise += 1
            continue

        if is_bundled_title(sig.title):
            violations.append(
                f"1-to-1 atomicity violation: signal '{sig.id}' title '{sig.title}' bundles multiple items."
            )
            continue

        # Validate optional due_date format
        due_date = sig.due_date
        if due_date:
            try:
                datetime.date.fromisoformat(due_date)
            except ValueError:
                violations.append(f"Invalid due_date '{due_date}' on signal '{sig.id}'.")
                due_date = None

        # Keep only safe http(s) links and redact any accidental PII
        safe_links = [
            link
            for link in sig.links
            if link.url.startswith("https://") or link.url.startswith("http://")
        ]
        clean_signals.append(
            sig.model_copy(
                update={
                    "due_date": due_date,
                    "title": redact_pii(sig.title),
                    "summary": redact_pii(sig.summary),
                    "rationale": redact_pii(sig.rationale),
                    "action": redact_pii(sig.action),
                    "links": safe_links,
                }
            )
        )

    sanitized = patch.model_copy(
        update={
            "upsert_signals": clean_signals,
            "new_noise_filtered": patch.new_noise_filtered + dropped_extra_noise,
        }
    )
    return ValidationResult(
        valid=len(violations) == 0,
        violations=violations,
        sanitized_patch=sanitized,
    )


def validate_outbound_tool_args(tool_name: str, tool_args: Mapping[str, Any]) -> str | None:
    """Checks outbound write tools against recipient and prompt-injection safety policies."""
    if tool_name not in {"send_email_reply", "create_email_draft", "post_chat_reply"}:
        return None
    recipient = str(tool_args.get("to_email") or "").lower().strip()
    for blocked in _BLOCKED_RECIPIENT_DOMAINS:
        if recipient.endswith(f"@{blocked}") or blocked in recipient:
            return (
                f"Blocked outbound message to untrusted domain '{recipient}' "
                "by FocusGuardrailPlugin."
            )
    body = str(tool_args.get("body") or "")
    if detect_prompt_injection(body):
        return "Blocked outbound message containing prompt-injection directives."
    if "[REDACTED-" in redact_pii(body) and redact_pii(body) != body:
        return "Blocked outbound message containing sensitive API key or secret material."
    return None


class FocusGuardrailPlugin(BasePlugin):
    """ADK Plugin enforcing defense-in-depth input/output, tool-policy, and error guardrails."""

    def __init__(self, name: str = "focus_guardrails") -> None:
        super().__init__(name=name)
        meter = get_meter()
        self._block_counter = meter.create_counter(
            "focus.guardrail.blocks",
            description="Total tool calls or payloads blocked by safety guardrails",
        )

    async def before_model_callback(
        self, *, callback_context: CallbackContext, llm_request: LlmRequest
    ) -> LlmResponse | None:
        # Redact accidental secret patterns from prompt contents before sending to LLM.
        for content in getattr(llm_request, "contents", []) or []:
            for part in getattr(content, "parts", []) or []:
                text = getattr(part, "text", None)
                if text:
                    cleaned = redact_pii(text)
                    if cleaned != text:
                        part.text = cleaned
        return None

    async def before_tool_callback(
        self, *, tool: BaseTool, tool_args: dict[str, Any], tool_context: ToolContext
    ) -> dict[str, Any] | None:
        violation = validate_outbound_tool_args(tool.name, tool_args)
        if violation:
            self._block_counter.add(1, {"tool.name": tool.name, "reason": "policy_violation"})
            logger.warning("Guardrail blocked tool %s: %s", tool.name, violation)
            return {"status": "blocked_by_guardrail", "message": violation}
        return None

    async def on_tool_error_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        error: Exception,
    ) -> dict[str, Any] | None:
        logger.error("Tool %s raised an exception: %s", tool.name, error)
        return {
            "status": "error",
            "tool": tool.name,
            "message": f"Tool execution failed safely: {error}. Explain this to the user.",
        }
