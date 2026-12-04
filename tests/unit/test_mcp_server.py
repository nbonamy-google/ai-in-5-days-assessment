"""Unit tests for the FastMCP / MCPServer synthetic workspace tools."""

from __future__ import annotations

import pathlib

from focus_agent.mcp_server import server as mcp_server


def test_mcp_read_search_and_error_contracts(isolated_data_dir: pathlib.Path) -> None:
    emails = mcp_server.search_email_threads(limit=20)
    assert emails["status"] == "ok"
    assert emails["count"] == 9

    thread = mcp_server.get_email_thread("email-finops-q2")
    assert thread["status"] == "ok"
    assert thread["thread"]["sender_name"] == "Maya Chen"

    missing = mcp_server.get_email_thread("does-not-exist")
    assert missing["status"] == "not_found"

    empty_err = mcp_server.get_email_thread("   ")
    assert empty_err["status"] == "error"

    chats = mcp_server.search_chat_messages(spaces=["#ai-research"])
    assert chats["status"] == "ok"
    assert chats["count"] == 2

    kb = mcp_server.search_knowledge_base("checkout-api rollback pool")
    assert kb["status"] == "ok"
    assert kb["documents"][0]["doc_id"] == "KB-002"


def test_mcp_draft_send_and_task_writes(isolated_data_dir: pathlib.Path) -> None:
    draft = mcp_server.create_email_draft(
        thread_id="email-finops-q2",
        to_email="maya.chen@northstar-labs.example",
        subject="Re: Q2 FinOps",
        body="Confirmed sign-off.",
    )
    assert draft["status"] == "draft_created"

    sent = mcp_server.send_email_reply(
        thread_id="email-finops-q2",
        to_email="maya.chen@northstar-labs.example",
        body="Approved!",
    )
    assert sent["status"] == "sent"
    updated = mcp_server.get_email_thread("email-finops-q2")
    assert updated["thread"]["message_count"] == 2

    task = mcp_server.create_action_task(
        signal_id="email:email-finops-q2",
        title="Verify 80% burst reserve alert",
        due_date="2026-04-20",
        priority="P0",
    )
    assert task["status"] == "task_created"
    assert task["task_id"].startswith("TASK-")
