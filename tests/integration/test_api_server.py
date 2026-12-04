"""Integration tests verifying FastAPI Dashboard API, HITL gate, A2A card, and Telemetry."""

from __future__ import annotations

import pathlib

import httpx
import pytest

from app.server import create_app
from focus_agent.config import get_settings


@pytest.mark.asyncio
async def test_dashboard_a2a_mutations_and_hitl_flow(isolated_data_dir: pathlib.Path) -> None:
    api = create_app(get_settings())
    transport = httpx.ASGITransport(app=api)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Health, UI, and A2A Agent Card
        h = await client.get("/health")
        assert h.status_code == 200
        assert h.json()["status"] == "ok"

        root = await client.get("/")
        assert root.status_code == 200
        assert "FocusPulse" in root.text

        card = await client.get("/.well-known/agent.json")
        assert card.status_code == 200
        assert card.json()["name"] == "FocusPulse Coordinator"
        assert len(card.json()["skills"]) == 2

        # 2. Trigger initial triage workflow
        ref = await client.post("/api/refresh", json={"forceDeterministic": True})
        assert ref.status_code == 200
        assert ref.json()["run"]["outcome"] == "committed"
        assert ref.json()["run"]["upserted_signals"] == 9

        # 3. Promote an Inbox item -> recorded in ADK Memory
        promo = await client.post(
            "/api/signals/promote",
            json={"id": "chat:chat-thread-mcp-rollout"},
        )
        assert promo.status_code == 200
        assert promo.json()["signal"]["bucket"] == "action"
        assert "PROMOTED_ACTION" in promo.json()["memoryRecorded"]

        # 4. Flag an Inbox item as Noise -> stored as hard negative
        noise = await client.post(
            "/api/signals/dismiss",
            json={
                "id": "email:email-cab-agenda",
                "dismissed": True,
                "kind": "noise",
                "note": "Not presenting this quarter",
            },
        )
        assert noise.status_code == 200
        assert noise.json()["signal"]["dismissKind"] == "noise"
        assert "FLAGGED_NOISE" in noise.json()["memoryRecorded"]

        # 5. Agent 3 Execution + HITL Pause & Approve
        exec_res = await client.post(
            "/api/execute",
            json={
                "signalId": "email:email-finops-q2",
                "instruction": "Draft and send approval citing KB-001",
                "requestedAction": "send_reply",
            },
        )
        assert exec_res.status_code == 200
        payload = exec_res.json()
        assert any("KB-001" in src for src in payload["grounded_sources"])
        conf = payload["pending_confirmation"]
        assert conf is not None
        assert conf["tool_name"] == "send_email_reply"

        # Approve the HITL action
        confirm_res = await client.post(
            "/api/confirm",
            json={"confirmationId": conf["confirmation_id"], "approved": True},
        )
        assert confirm_res.status_code == 200
        assert confirm_res.json()["status"] == "executed"
        assert confirm_res.json()["result"]["status"] == "sent"

        # 6. Telemetry endpoint shows runs, spans, and audit trail
        tel = await client.get("/api/telemetry")
        assert tel.status_code == 200
        tel_data = tel.json()
        assert tel_data["summary"]["totalRuns"] >= 1
        assert len(tel_data["recentSpans"]) >= 1
        assert any(a["eventType"] == "hitl_executed" for a in tel_data["auditLog"])
