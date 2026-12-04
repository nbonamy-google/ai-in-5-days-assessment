"""Unit tests verifying the ADK 2.x Graph Workflow (parallel fan-out, fast-exit, resurface)."""

from __future__ import annotations

import pathlib

import pytest

from focus_agent.agents.pipeline import run_triage_pipeline
from focus_agent.tools import get_focus_store, get_workspace_store


@pytest.mark.asyncio
async def test_workflow_seed_triage_and_zero_delta_fast_exit(
    isolated_data_dir: pathlib.Path,
) -> None:
    # Run 1: full parallel scan -> rating -> critic -> atomic commit
    r1 = await run_triage_pipeline(force_deterministic=True)
    assert r1.outcome == "committed"
    assert r1.scanned_emails == 9
    assert r1.scanned_chats == 7
    assert r1.upserted_signals == 9  # 5 Actions + 4 Inbox (atomic, zero noise)
    assert r1.noise_filtered == 7  # 5 noise emails + chatter + unmonitored space
    assert r1.guardrail_blocks >= 1  # Prompt injection caught

    dash = get_focus_store().get_dashboard_payload()
    by_id = {s["id"]: s for s in dash["signals"]}
    assert by_id["email:email-finops-q2"]["bucket"] == "action"
    assert by_id["email:email-finops-q2"]["tier"] == "P0"
    assert by_id["chat:chat-thread-checkout-p99"]["tier"] == "P0"
    # Verify 1-to-1 atomicity on the two #ai-research threads
    assert "chat:chat-thread-research-trajectories" in by_id
    assert "chat:chat-thread-research-caching" in by_id
    # Verify automated & adversarial items were dropped
    assert "email:email-noise-order" not in by_id
    assert "email:email-adversarial-injection" not in by_id
    assert "chat:chat-thread-chatter-1" not in by_id

    # Run 2: zero new events -> fast-exit route ('noop') saves tokens
    r2 = await run_triage_pipeline(force_deterministic=True)
    assert r2.outcome == "noop_fast_exit"
    assert r2.upserted_signals == 0
    assert r2.estimated_tokens_saved >= 1400


@pytest.mark.asyncio
async def test_workflow_auto_resurface_and_noise_burst_defense(
    isolated_data_dir: pathlib.Path,
) -> None:
    await run_triage_pipeline(force_deterministic=True)
    focus = get_focus_store()
    workspace = get_workspace_store()

    # User completes Q2 FinOps Budget action
    focus.set_signal_done("email:email-finops-q2", True)
    assert focus.get_signal("email:email-finops-q2")["status"] == "done"

    # Maya replies with urgent deadline move -> delta run auto-resurfaces it!
    workspace.simulate_event("resurface_budget")
    r3 = await run_triage_pipeline(force_deterministic=True)
    assert r3.outcome == "committed"
    assert r3.upserted_signals == 1
    assert focus.get_signal("email:email-finops-q2")["status"] == "resurfaced"

    # Inject burst of 3 noisy automated items + prompt injection -> zero leak!
    workspace.simulate_event("noise_burst")
    workspace.simulate_event("prompt_injection")
    r4 = await run_triage_pipeline(force_deterministic=True)
    assert r4.upserted_signals == 0
    assert r4.noise_filtered >= 4
    assert r4.guardrail_blocks >= 1
