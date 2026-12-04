"""Integration tests for ADK SqliteMemoryService cross-session preference learning."""

from __future__ import annotations

import pathlib

import pytest

from focus_agent.storage.memory import FocusMemoryManager, create_memory_service


@pytest.mark.asyncio
async def test_sqlite_memory_persists_feedback_across_instances(tmp_path: pathlib.Path) -> None:
    db_path = tmp_path / "memory.db"
    svc1 = create_memory_service(db_path)
    mgr1 = FocusMemoryManager(svc1)

    await mgr1.record_noise_flag(
        {
            "id": "email:vendor-promo",
            "title": "Weekly Vendor Webinar Blast",
            "senders": "Marketing Bot",
            "channel": "Email · Direct",
            "source": "email",
        },
        note="Never track marketing webinars",
    )
    await mgr1.record_promotion(
        {
            "id": "chat:mcp-rollout",
            "title": "Streamable HTTP MCP Migration",
            "senders": "Elena Kovacs",
            "channel": "#eng-platform",
            "source": "chat",
        }
    )

    # Create a brand new service instance pointing to the same SQLite DB to verify durability
    svc2 = create_memory_service(db_path)
    mgr2 = FocusMemoryManager(svc2)

    noise_hits = await mgr2.recall_preferences("Marketing Bot webinar noise")
    assert any("FLAGGED_NOISE" in m and "Marketing Bot" in m for m in noise_hits)

    promo_hits = await mgr2.recall_preferences("Elena Kovacs MCP migration")
    assert any("PROMOTED_ACTION" in m and "Elena Kovacs" in m for m in promo_hits)
