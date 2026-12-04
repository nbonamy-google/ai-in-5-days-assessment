"""ADK cross-session MemoryService integration for FocusPulse preference learning.

Stores explicit user feedback (flagged noise patterns, promoted action examples,
and approved execution patterns) into an ADK MemoryService (SQLite-backed when
available, otherwise InMemoryMemoryService) so both the Rating Agent and the
Execution Agent recall user preferences across sessions.
"""

from __future__ import annotations

import logging
import pathlib
import uuid
from typing import Any

from google.adk.events import Event
from google.adk.memory import BaseMemoryService, InMemoryMemoryService
from google.adk.sessions import Session
from google.genai import types as genai_types

logger = logging.getLogger(__name__)


def create_memory_service(memory_db_path: pathlib.Path | None = None) -> BaseMemoryService:
    """Creates a durable SqliteMemoryService when supported, else InMemoryMemoryService."""
    if memory_db_path is not None:
        memory_db_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            from google.adk.memory import SqliteMemoryService

            return SqliteMemoryService(db_path=str(memory_db_path))
        except Exception as exc:  # pragma: no cover - version-dependent fallback
            logger.debug("Falling back to InMemoryMemoryService: %s", exc)
    return InMemoryMemoryService()


class FocusMemoryManager:
    """Bridges FocusPulse user actions (flag noise, promote, resolve) into ADK MemoryService."""

    def __init__(
        self,
        memory_service: BaseMemoryService,
        *,
        app_name: str = "focus_agent",
        user_id: str = "default-user",
    ) -> None:
        self.memory_service = memory_service
        self.app_name = app_name
        self.user_id = user_id

    async def record_preference_memory(
        self,
        *,
        category: str,
        summary: str,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        """Persists a structured user preference fact into the ADK MemoryService."""
        session_id = f"mem-{category}-{uuid.uuid4().hex[:8]}"
        meta_lines = ""
        if metadata:
            pairs = [f"{k}={v}" for k, v in metadata.items() if v]
            if pairs:
                meta_lines = " | " + ", ".join(pairs)
        memory_text = f"[USER_PREFERENCE:{category.upper()}] {summary}{meta_lines}"

        event = Event(
            invocation_id=f"inv-{uuid.uuid4().hex[:8]}",
            author="user",
            content=genai_types.Content(
                role="user",
                parts=[genai_types.Part(text=memory_text)],
            ),
        )
        session = Session(
            id=session_id,
            app_name=self.app_name,
            user_id=self.user_id,
            events=[event],
        )
        await self.memory_service.add_session_to_memory(session)
        return memory_text

    async def record_noise_flag(self, signal: dict[str, Any], note: str = "") -> str:
        """Records a hard-negative preference when a user flags an item as noise."""
        summary = (
            f"DROP similar messages as noise. Title: '{signal.get('title', '')}', "
            f"sender: '{signal.get('senders', '')}', channel: '{signal.get('channel', '')}'."
        )
        if note:
            summary += f" User reason: {note}"
        return await self.record_preference_memory(
            category="flagged_noise",
            summary=summary,
            metadata={"source": signal.get("source", ""), "signal_id": signal.get("id", "")},
        )

    async def record_promotion(self, signal: dict[str, Any]) -> str:
        """Records a positive preference when a user promotes an Inbox suggestion to Action."""
        summary = (
            f"TRACK similar topics as Actions. Title: '{signal.get('title', '')}', "
            f"sender: '{signal.get('senders', '')}', channel: '{signal.get('channel', '')}'."
        )
        return await self.record_preference_memory(
            category="promoted_action",
            summary=summary,
            metadata={"source": signal.get("source", ""), "signal_id": signal.get("id", "")},
        )

    async def record_execution_outcome(
        self, *, signal_title: str, action_taken: str, approved: bool
    ) -> str:
        """Records user approval/rejection preferences for future Execution Agent grounding."""
        verdict = "APPROVED" if approved else "CANCELLED"
        summary = f"User {verdict} execution action '{action_taken}' on signal '{signal_title}'."
        return await self.record_preference_memory(
            category="execution_preference",
            summary=summary,
        )

    async def recall_preferences(self, query: str, limit: int = 8) -> list[str]:
        """Queries the ADK MemoryService for relevant prior preferences."""
        if not query.strip():
            return []
        response = await self.memory_service.search_memory(
            app_name=self.app_name,
            user_id=self.user_id,
            query=query,
        )
        memories: list[str] = []
        for entry in getattr(response, "memories", [])[:limit]:
            content = getattr(entry, "content", None)
            if not content or not getattr(content, "parts", None):
                continue
            text = " ".join(
                p.text.strip() for p in content.parts if getattr(p, "text", None)
            ).strip()
            if text:
                memories.append(text)
        return memories
