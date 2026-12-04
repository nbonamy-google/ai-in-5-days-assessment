"""Unit tests for WAL SQLite FocusStore invariants."""

from __future__ import annotations

import datetime
import pathlib

from focus_agent.storage.focus_db import FocusStore, iso_utc


def _sample_patch(ts: str, **sig_overrides) -> dict:
    sig = {
        "id": "email:thread-1",
        "source_thread_id": "thread-1",
        "bucket": "action",
        "tier": "P1",
        "source": "email",
        "qualification_reason": "Direct TO: email",
        "score": 82,
        "unread": True,
        "starred": False,
        "channel": "Email · Direct",
        "senders": "Maya Chen",
        "timestamp": "Today",
        "last_activity_ts": ts,
        "title": "Approve Q2 FinOps Budget",
        "summary": "Need sign-off.",
        "rationale": "Direct leadership ask",
        "action": "Reply to Maya",
        "links": [{"label": "Doc", "url": "https://docs.northstar-labs.example/finops"}],
    }
    sig.update(sig_overrides)
    return {
        "run_utc": ts,
        "scanned_chat_messages": 1,
        "scanned_email_threads": 1,
        "new_noise_filtered": 0,
        "seen_chat_message_ids": [],
        "seen_email_threads": {},
        "upsert_signals": [sig],
        "retire_signal_ids": [],
    }


def test_done_and_monotonic_auto_resurface(tmp_path: pathlib.Path) -> None:
    store = FocusStore(tmp_path)
    t1 = datetime.datetime(2026, 4, 15, 10, 0, tzinfo=datetime.UTC)
    t2 = datetime.datetime(2026, 4, 15, 12, 0, tzinfo=datetime.UTC)

    store.apply_delta_patch(_sample_patch(iso_utc(t1)), now=t1)
    done_sig = store.set_signal_done("email:thread-1", True)
    assert done_sig["status"] == "done"

    # Re-applying same watermark keeps it done
    store.apply_delta_patch(_sample_patch(iso_utc(t1)), now=t1)
    assert store.get_signal("email:thread-1")["status"] == "done"

    # Newer activity automatically resurfaces the action
    store.apply_delta_patch(_sample_patch(iso_utc(t2), revision_note="CFO moved lock up"), now=t2)
    resurfaced = store.get_signal("email:thread-1")
    assert resurfaced["status"] == "resurfaced"
    assert resurfaced["revisionNote"] == "CFO moved lock up"


def test_flagged_noise_never_resurfaces(tmp_path: pathlib.Path) -> None:
    store = FocusStore(tmp_path)
    t1 = datetime.datetime(2026, 4, 15, 10, 0, tzinfo=datetime.UTC)
    t2 = datetime.datetime(2026, 4, 15, 14, 0, tzinfo=datetime.UTC)

    store.apply_delta_patch(_sample_patch(iso_utc(t1)), now=t1)
    store.set_signal_dismissed("email:thread-1", True, kind="noise", note="Automated blast")

    stats = store.apply_delta_patch(_sample_patch(iso_utc(t2), title="Updated spam"), now=t2)
    assert stats["skipped_noise"] == 1
    sig = store.get_signal("email:thread-1")
    assert sig["status"] == "dismissed"
    assert sig["dismissKind"] == "noise"
    assert sig["title"] == "Approve Q2 FinOps Budget"


def test_user_overrides_preserved_across_patches(tmp_path: pathlib.Path) -> None:
    store = FocusStore(tmp_path)
    t1 = datetime.datetime(2026, 4, 15, 10, 0, tzinfo=datetime.UTC)
    t2 = datetime.datetime(2026, 4, 15, 11, 0, tzinfo=datetime.UTC)

    store.apply_delta_patch(_sample_patch(iso_utc(t1), bucket="inbox", tier="P2"), now=t1)
    store.set_signal_bucket("email:thread-1", "action")
    store.set_signal_priority("email:thread-1", "P0")
    store.set_signal_due_date("email:thread-1", "2026-04-20")

    # Subsequent patch tries to revert bucket/tier/due_date; user overrides must win
    store.apply_delta_patch(
        _sample_patch(iso_utc(t2), bucket="inbox", tier="P2", due_date="2026-04-25"),
        now=t2,
    )
    sig = store.get_signal("email:thread-1")
    assert sig["bucket"] == "action"
    assert sig["tier"] == "P0"
    assert sig["dueDate"] == "2026-04-20"


def test_deadline_escalation_and_stale_decay(tmp_path: pathlib.Path) -> None:
    store = FocusStore(tmp_path, timezone="UTC")
    now = datetime.datetime(2026, 4, 15, 12, 0, tzinfo=datetime.UTC)
    tomorrow = "2026-04-16"
    four_days_ago = iso_utc(now - datetime.timedelta(hours=100))

    patch = {
        "run_utc": iso_utc(now),
        "scanned_chat_messages": 2,
        "scanned_email_threads": 1,
        "new_noise_filtered": 0,
        "seen_chat_message_ids": [],
        "seen_email_threads": {},
        "upsert_signals": [
            {
                "id": "email:due-tomorrow",
                "bucket": "action",
                "tier": "P1",
                "score": 80,
                "source": "email",
                "last_activity_ts": iso_utc(now),
                "due_date": tomorrow,
                "title": "Submit Architecture RFC",
            },
            {
                "id": "chat:old-digest",
                "bucket": "inbox",
                "tier": "DIGEST",
                "score": 60,
                "source": "chat",
                "last_activity_ts": four_days_ago,
                "title": "Old Research Link",
            },
        ],
        "retire_signal_ids": [],
    }
    stats = store.apply_delta_patch(patch, now=now)
    assert stats["escalated"] == 1
    assert stats["decayed"] == 1

    escalated = store.get_signal("email:due-tomorrow")
    assert escalated["tier"] == "P0"
    assert escalated["score"] >= 93
    assert "Auto-escalated" in (escalated["revisionNote"] or "")
    assert len(store.get_dashboard_payload()["signals"]) == 1
