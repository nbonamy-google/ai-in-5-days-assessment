"""Clean-room WAL-mode SQLite storage and deterministic triage invariants for FocusPulse.

Stores:
  - signals: atomic triaged Action/Inbox cards with user-override preservation,
    monotonic activity watermarks, deadline escalation, and stale decay.
  - seen_chat_messages & seen_email_threads: delta-scanning watermarks.
  - kv_meta: run metadata, theme, and cumulative noise-filter counters.
  - telemetry_runs: persisted latency, delta counts, retry counts, and token savings.
  - audit_log: chronological log of HITL approvals, agent actions, and guardrail events.
"""

from __future__ import annotations

import contextlib
import datetime
import json
import os
import pathlib
import sqlite3
import threading
import zoneinfo
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from focus_agent.synthetic import dataset

SEEN_RETENTION_DAYS = 7
WATERMARK_OVERLAP_MINUTES = 2
MAX_MARKDOWN_BYTES = 32 * 1024
VALID_TIERS = frozenset({"P0", "P1", "P2", "DIGEST"})
VALID_BUCKETS = frozenset({"action", "inbox"})
VALID_DISMISS_KINDS = frozenset({"read", "noise"})

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS signals (
    id TEXT PRIMARY KEY,
    source_thread_id TEXT NOT NULL DEFAULT '',
    bucket TEXT NOT NULL DEFAULT 'inbox',
    bucket_user_set INTEGER NOT NULL DEFAULT 0,
    tier TEXT NOT NULL DEFAULT 'P2',
    tier_user_set INTEGER NOT NULL DEFAULT 0,
    score INTEGER NOT NULL DEFAULT 50,
    source TEXT NOT NULL DEFAULT 'chat',
    qualification_reason TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL DEFAULT '',
    senders TEXT NOT NULL DEFAULT '',
    timestamp_label TEXT NOT NULL DEFAULT '',
    last_activity_ts TEXT NOT NULL,
    due_date TEXT,
    due_date_user_set INTEGER NOT NULL DEFAULT 0,
    unread INTEGER NOT NULL DEFAULT 0,
    starred INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    rationale TEXT NOT NULL DEFAULT '',
    action_text TEXT NOT NULL DEFAULT '',
    revision_note TEXT,
    escalated_tag TEXT,
    links_json TEXT NOT NULL DEFAULT '[]',
    done_at_ts TEXT,
    dismissed_at_ts TEXT,
    dismiss_kind TEXT,
    feedback_note TEXT,
    session_id TEXT
);

CREATE TABLE IF NOT EXISTS seen_chat_messages (
    message_id TEXT PRIMARY KEY,
    create_ts TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS seen_email_threads (
    thread_id TEXT PRIMARY KEY,
    message_count INTEGER NOT NULL DEFAULT 1,
    last_internal_date TEXT NOT NULL DEFAULT '',
    starred INTEGER NOT NULL DEFAULT 0,
    unread INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS kv_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS telemetry_runs (
    run_id TEXT PRIMARY KEY,
    trace_id TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    duration_ms REAL NOT NULL DEFAULT 0.0,
    pipeline_mode TEXT NOT NULL DEFAULT 'deterministic',
    outcome TEXT NOT NULL DEFAULT 'committed',
    scanned_emails INTEGER NOT NULL DEFAULT 0,
    scanned_chats INTEGER NOT NULL DEFAULT 0,
    upserted_signals INTEGER NOT NULL DEFAULT 0,
    noise_filtered INTEGER NOT NULL DEFAULT 0,
    rater_retries INTEGER NOT NULL DEFAULT 0,
    guardrail_blocks INTEGER NOT NULL DEFAULT 0,
    estimated_tokens_saved INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    event_type TEXT NOT NULL,
    signal_id TEXT,
    trace_id TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT 'system',
    details_json TEXT NOT NULL DEFAULT '{}'
);
"""


def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def iso_utc(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(ts: str | None) -> datetime.datetime:
    if not ts:
        return datetime.datetime(1970, 1, 1, tzinfo=datetime.UTC)
    cleaned = ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.UTC)
        return dt.astimezone(datetime.UTC)
    except ValueError:
        return datetime.datetime(1970, 1, 1, tzinfo=datetime.UTC)


def compute_signal_status(row: Mapping[str, Any]) -> str:
    """Computes live status ('active', 'done', 'dismissed', or 'resurfaced')."""
    last_dt = parse_iso(row.get("lastActivityTs"))
    done_at = row.get("doneAtTs")
    if done_at:
        return "resurfaced" if last_dt > parse_iso(done_at) else "done"
    dismissed_at = row.get("dismissedAtTs")
    if dismissed_at:
        if row.get("dismissKind") == "noise":
            return "dismissed"
        return "resurfaced" if last_dt > parse_iso(dismissed_at) else "dismissed"
    return "active"


def _row_to_signal(row: sqlite3.Row) -> dict[str, Any]:
    try:
        links = json.loads(row["links_json"] or "[]")
    except json.JSONDecodeError:
        links = []
    sig = {
        "id": row["id"],
        "sourceThreadId": row["source_thread_id"],
        "bucket": row["bucket"],
        "bucketUserSet": bool(row["bucket_user_set"]),
        "tier": row["tier"],
        "tierUserSet": bool(row["tier_user_set"]),
        "score": int(row["score"]),
        "source": row["source"],
        "qualificationReason": row["qualification_reason"],
        "channel": row["channel"],
        "senders": row["senders"],
        "timestamp": row["timestamp_label"],
        "lastActivityTs": row["last_activity_ts"],
        "dueDate": row["due_date"],
        "dueDateUserSet": bool(row["due_date_user_set"]),
        "unread": bool(row["unread"]),
        "starred": bool(row["starred"]),
        "title": row["title"],
        "summary": row["summary"],
        "rationale": row["rationale"],
        "action": row["action_text"],
        "revisionNote": row["revision_note"],
        "links": links if isinstance(links, list) else [],
        "doneAtTs": row["done_at_ts"],
        "dismissedAtTs": row["dismissed_at_ts"],
        "dismissKind": row["dismiss_kind"],
        "feedbackNote": row["feedback_note"],
        "sessionId": row["session_id"],
    }
    sig["status"] = compute_signal_status(sig)
    return sig


def _sanitize_links(raw_links: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    clean: list[dict[str, str]] = []
    for item in raw_links:
        url = str(item.get("url") or "").strip()
        if not (url.startswith("https://") or url.startswith("http://")):
            continue
        label = str(item.get("label") or url).strip()[:120]
        clean.append({"label": label, "url": url[:500]})
    return clean


class FocusStore:
    """Durable SQLite manager for FocusPulse signals, rules, watermarks, and telemetry."""

    def __init__(
        self,
        data_dir: pathlib.Path,
        *,
        owner_name: str = dataset.DEFAULT_OWNER_NAME,
        owner_email: str = dataset.DEFAULT_OWNER_EMAIL,
        timezone: str = "America/Chicago",
        monitored_spaces: Sequence[str] = ("#eng-platform", "#ai-research", "#release-ops"),
    ) -> None:
        self.data_dir = data_dir.expanduser().resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "focus.db"
        self.owner_name = owner_name
        self.owner_email = owner_email
        self.timezone = timezone
        self.monitored_spaces = list(monitored_spaces)
        self._init_defaults()

    def _init_defaults(self) -> None:
        with self.connect():
            pass
        rules_path = self.data_dir / "triage_rules.md"
        if not rules_path.exists():
            rules_path.write_text(dataset.DEFAULT_TRIAGE_RULES, encoding="utf-8")
        resources_path = self.data_dir / "agent_resources.md"
        if not resources_path.exists():
            resources_path.write_text(dataset.DEFAULT_AGENT_RESOURCES, encoding="utf-8")

    @contextlib.contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.executescript(_SCHEMA_SQL)
            yield conn
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Markdown preference files (triage_rules.md & agent_resources.md)
    # ------------------------------------------------------------------
    def _save_markdown(self, filename: str, content: str, label: str) -> str:
        if not isinstance(content, str):
            raise ValueError(f"{label} must be a string")
        encoded = content.encode("utf-8")
        if len(encoded) > MAX_MARKDOWN_BYTES:
            raise ValueError(f"{label} exceeds maximum size of {MAX_MARKDOWN_BYTES} bytes")
        target = self.data_dir / filename
        tmp = self.data_dir / f".{filename}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            tmp.write_bytes(encoded)
            os.replace(tmp, target)
        except OSError:
            tmp.unlink(missing_ok=True)
            raise
        return content

    def load_triage_rules(self) -> str:
        path = self.data_dir / "triage_rules.md"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def save_triage_rules(self, rules: str) -> str:
        return self._save_markdown("triage_rules.md", rules, "Triage rules")

    def load_agent_resources(self) -> str:
        path = self.data_dir / "agent_resources.md"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def save_agent_resources(self, resources: str) -> str:
        return self._save_markdown("agent_resources.md", resources, "Agent resources")

    # ------------------------------------------------------------------
    # Metadata & Audit Helpers
    # ------------------------------------------------------------------
    def get_meta(self, conn: sqlite3.Connection, key: str, default: str = "") -> str:
        row = conn.execute("SELECT value FROM kv_meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            "INSERT INTO kv_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def record_audit_event(
        self,
        *,
        event_type: str,
        details: Mapping[str, Any],
        signal_id: str | None = None,
        trace_id: str = "",
        actor: str = "system",
    ) -> None:
        with self.connect() as conn, conn:
            conn.execute(
                """
                INSERT INTO audit_log (created_at, event_type, signal_id, trace_id, actor, details_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    iso_utc(utc_now()),
                    event_type,
                    signal_id,
                    trace_id,
                    actor,
                    json.dumps(dict(details), ensure_ascii=False),
                ),
            )

    def record_telemetry_run(self, summary: Mapping[str, Any]) -> None:
        with self.connect() as conn, conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO telemetry_runs (
                    run_id, trace_id, started_at, duration_ms, pipeline_mode, outcome,
                    scanned_emails, scanned_chats, upserted_signals, noise_filtered,
                    rater_retries, guardrail_blocks, estimated_tokens_saved
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(summary["run_id"]),
                    str(summary.get("trace_id", "")),
                    str(summary.get("started_at", iso_utc(utc_now()))),
                    float(summary.get("duration_ms", 0.0)),
                    str(summary.get("pipeline_mode", "deterministic")),
                    str(summary.get("outcome", "committed")),
                    int(summary.get("scanned_emails", 0)),
                    int(summary.get("scanned_chats", 0)),
                    int(summary.get("upserted_signals", 0)),
                    int(summary.get("noise_filtered", 0)),
                    int(summary.get("rater_retries", 0)),
                    int(summary.get("guardrail_blocks", 0)),
                    int(summary.get("estimated_tokens_saved", 0)),
                ),
            )

    def get_telemetry_overview(self, limit: int = 20) -> dict[str, Any]:
        with self.connect() as conn:
            runs = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM telemetry_runs ORDER BY started_at DESC LIMIT ?", (limit,)
                ).fetchall()
            ]
            audits = [
                {
                    "id": r["id"],
                    "createdAt": r["created_at"],
                    "eventType": r["event_type"],
                    "signalId": r["signal_id"],
                    "traceId": r["trace_id"],
                    "actor": r["actor"],
                    "details": json.loads(r["details_json"] or "{}"),
                }
                for r in conn.execute(
                    "SELECT * FROM audit_log ORDER BY id DESC LIMIT 30"
                ).fetchall()
            ]
            totals = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_runs,
                    SUM(CASE WHEN outcome = 'noop_fast_exit' THEN 1 ELSE 0 END) AS fast_exits,
                    COALESCE(SUM(noise_filtered), 0) AS total_noise_filtered,
                    COALESCE(SUM(guardrail_blocks), 0) AS total_guardrail_blocks,
                    COALESCE(SUM(estimated_tokens_saved), 0) AS total_tokens_saved,
                    COALESCE(AVG(duration_ms), 0.0) AS avg_duration_ms
                FROM telemetry_runs
                """
            ).fetchone()
        return {
            "summary": {
                "totalRuns": int(totals["total_runs"] or 0),
                "fastExits": int(totals["fast_exits"] or 0),
                "totalNoiseFiltered": int(totals["total_noise_filtered"] or 0),
                "totalGuardrailBlocks": int(totals["total_guardrail_blocks"] or 0),
                "totalTokensSaved": int(totals["total_tokens_saved"] or 0),
                "avgDurationMs": round(float(totals["avg_duration_ms"] or 0.0), 1),
            },
            "runs": runs,
            "auditLog": audits,
        }

    # ------------------------------------------------------------------
    # Delta Context & Feedback Memory Inputs
    # ------------------------------------------------------------------
    def get_feedback_examples(self, conn: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
        noise_rows = conn.execute(
            """
            SELECT id, source, channel, senders, title, qualification_reason, feedback_note
            FROM signals
            WHERE dismissed_at_ts IS NOT NULL AND dismiss_kind = 'noise'
            ORDER BY dismissed_at_ts DESC, last_activity_ts DESC, id ASC
            LIMIT 20
            """
        ).fetchall()
        flagged_noise = [
            {
                "id": r["id"],
                "source": r["source"],
                "channel": r["channel"],
                "senders": r["senders"],
                "title": r["title"],
                "qualificationReason": r["qualification_reason"],
                "note": r["feedback_note"] or "",
            }
            for r in noise_rows
        ]
        promoted_rows = conn.execute(
            """
            SELECT id, source, channel, senders, title
            FROM signals
            WHERE bucket = 'action' AND bucket_user_set = 1
              AND COALESCE(dismiss_kind, '') != 'noise'
            ORDER BY last_activity_ts DESC, id ASC
            LIMIT 10
            """
        ).fetchall()
        promoted_actions = [
            {
                "id": r["id"],
                "source": r["source"],
                "channel": r["channel"],
                "senders": r["senders"],
                "title": r["title"],
            }
            for r in promoted_rows
        ]
        return {"flaggedNoise": flagged_noise, "promotedToActions": promoted_actions}

    def build_begin_context(self, now: datetime.datetime | None = None) -> dict[str, Any]:
        """Builds compact watermark, rules, feedback, and active signal context."""
        now = now or utc_now()
        with self.connect() as conn:
            last_run_str = self.get_meta(
                conn, "last_run_utc", iso_utc(now - datetime.timedelta(hours=48))
            )
            last_dt = parse_iso(last_run_str)
            since_utc = iso_utc(last_dt - datetime.timedelta(minutes=WATERMARK_OVERLAP_MINUTES))

            recent_cutoff = iso_utc(now - datetime.timedelta(days=SEEN_RETENTION_DAYS))
            seen_chat_ids = [
                r["message_id"]
                for r in conn.execute(
                    "SELECT message_id FROM seen_chat_messages WHERE create_ts >= ?",
                    (recent_cutoff,),
                ).fetchall()
            ]
            seen_emails = {
                r["thread_id"]: {
                    "messageCount": int(r["message_count"]),
                    "lastInternalDate": r["last_internal_date"],
                    "starred": bool(r["starred"]),
                    "unread": bool(r["unread"]),
                }
                for r in conn.execute("SELECT * FROM seen_email_threads").fetchall()
            }
            active_signals = []
            noise_signal_ids: list[str] = []
            for row in conn.execute("SELECT * FROM signals").fetchall():
                sig = _row_to_signal(row)
                if sig["dismissKind"] == "noise":
                    noise_signal_ids.append(sig["id"])
                active_signals.append(
                    {
                        "id": sig["id"],
                        "sourceThreadId": sig["sourceThreadId"],
                        "bucket": sig["bucket"],
                        "status": sig["status"],
                        "dismissKind": sig["dismissKind"],
                        "tier": sig["tier"],
                        "source": sig["source"],
                        "score": sig["score"],
                        "channel": sig["channel"],
                        "title": sig["title"],
                        "lastActivityTs": sig["lastActivityTs"],
                        "dueDate": sig["dueDate"],
                        "unread": sig["unread"],
                        "starred": sig["starred"],
                    }
                )
            feedback = self.get_feedback_examples(conn)
        return {
            "nowUtc": iso_utc(now),
            "ownerName": self.owner_name,
            "ownerEmail": self.owner_email,
            "timezone": self.timezone,
            "monitoredSpaces": list(self.monitored_spaces),
            "sinceUtc": since_utc,
            "triageRules": self.load_triage_rules(),
            "feedbackExamples": feedback,
            "noiseSignalIds": noise_signal_ids,
            "recentSeenChatIds": seen_chat_ids,
            "seenEmailThreads": seen_emails,
            "activeSignals": active_signals,
        }

    # ------------------------------------------------------------------
    # Patch Application, Escalation, and Stale Decay
    # ------------------------------------------------------------------
    def _apply_deadline_and_decay(
        self, conn: sqlite3.Connection, now: datetime.datetime
    ) -> dict[str, int]:
        tz = zoneinfo.ZoneInfo(self.timezone)
        today_local = now.astimezone(tz).date()
        escalated = 0
        decayed = 0
        rows = list(conn.execute("SELECT * FROM signals").fetchall())
        for row in rows:
            sid = row["id"]
            tier = row["tier"]
            bucket = row["bucket"]
            last_dt = parse_iso(row["last_activity_ts"])
            age_hours = (now - last_dt).total_seconds() / 3600.0 if last_dt.year > 1970 else 0.0

            # Decay untouched, non-starred, non-noise inbox items without linked chats.
            if (
                bucket == "inbox"
                and not row["bucket_user_set"]
                and not row["starred"]
                and not row["session_id"]
                and row["dismiss_kind"] != "noise"
            ):
                if tier == "DIGEST" and age_hours > 72:
                    conn.execute("DELETE FROM signals WHERE id = ?", (sid,))
                    decayed += 1
                    continue
                if tier == "P2" and age_hours > 96 and not row["unread"]:
                    conn.execute("DELETE FROM signals WHERE id = ?", (sid,))
                    decayed += 1
                    continue

            due_str = row["due_date"]
            is_done = bool(row["done_at_ts"]) and last_dt <= parse_iso(row["done_at_ts"])
            is_dismissed = bool(row["dismissed_at_ts"]) and (
                row["dismiss_kind"] == "noise" or last_dt <= parse_iso(row["dismissed_at_ts"])
            )
            if (
                due_str
                and bucket == "action"
                and tier == "P1"
                and not row["tier_user_set"]
                and not is_done
                and not is_dismissed
            ):
                try:
                    due_date = datetime.date.fromisoformat(due_str)
                    days_left = (due_date - today_local).days
                    if 0 <= days_left <= 1:
                        esc_tag = f"deadline-esc-{due_str}"
                        if row["escalated_tag"] != esc_tag:
                            when = "today" if days_left == 0 else "tomorrow"
                            note = f"Auto-escalated: deadline is {when} ({due_str})"
                            conn.execute(
                                "UPDATE signals SET tier = 'P0', score = MAX(score, 93), "
                                "escalated_tag = ?, revision_note = ?, last_activity_ts = ? "
                                "WHERE id = ?",
                                (esc_tag, note, iso_utc(now), sid),
                            )
                            escalated += 1
                        else:
                            conn.execute(
                                "UPDATE signals SET tier = 'P0', score = MAX(score, 93) WHERE id = ?",
                                (sid,),
                            )
                except ValueError:
                    pass
        return {"escalated": escalated, "decayed": decayed}

    def _prune_seen(self, conn: sqlite3.Connection, now: datetime.datetime) -> None:
        cutoff = iso_utc(now - datetime.timedelta(days=SEEN_RETENTION_DAYS))
        conn.execute("DELETE FROM seen_chat_messages WHERE create_ts < ?", (cutoff,))
        conn.execute(
            "DELETE FROM seen_email_threads WHERE starred = 0 AND last_internal_date < ?",
            (cutoff,),
        )

    def apply_delta_patch(
        self,
        patch: Mapping[str, Any],
        now: datetime.datetime | None = None,
    ) -> dict[str, int]:
        """Atomically applies a validated DeltaPatch while enforcing all invariants."""
        now = now or utc_now()
        upserted = 0
        skipped_noise = 0
        retired = 0

        with self.connect() as conn, conn:
            # 1. Update seen watermarks
            for item in patch.get("seen_chat_message_ids", []):
                mid = item.get("id") if isinstance(item, Mapping) else str(item)
                ts = (
                    item.get("ts") if isinstance(item, Mapping) and item.get("ts") else iso_utc(now)
                )
                if mid:
                    conn.execute(
                        "INSERT INTO seen_chat_messages (message_id, create_ts) VALUES (?, ?) "
                        "ON CONFLICT(message_id) DO UPDATE SET create_ts = excluded.create_ts",
                        (mid, ts),
                    )

            for tid, info in (patch.get("seen_email_threads") or {}).items():
                conn.execute(
                    """
                    INSERT INTO seen_email_threads (
                        thread_id, message_count, last_internal_date, starred, unread
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(thread_id) DO UPDATE SET
                        message_count = excluded.message_count,
                        last_internal_date = excluded.last_internal_date,
                        starred = excluded.starred,
                        unread = excluded.unread
                    """,
                    (
                        tid,
                        int(info.get("messageCount", info.get("message_count", 1))),
                        str(info.get("lastInternalDate", info.get("last_internal_date", ""))),
                        1 if info.get("starred") else 0,
                        1 if info.get("unread") else 0,
                    ),
                )

            # 2. Upsert signals (strictly protecting noise dismissals & user overrides)
            for sig in patch.get("upsert_signals", []):
                sid = str(sig.get("id") or "").strip()
                if not sid:
                    continue
                prev = conn.execute("SELECT * FROM signals WHERE id = ?", (sid,)).fetchone()
                if prev and prev["dismiss_kind"] == "noise":
                    # Hard invariant: never resurrect or update a user-flagged noise item.
                    skipped_noise += 1
                    continue

                bucket = sig.get("bucket", "inbox")
                if bucket not in VALID_BUCKETS:
                    bucket = "inbox"
                tier = sig.get("tier", "P2")
                if tier not in VALID_TIERS:
                    tier = "P2"
                due_date = sig.get("due_date") or sig.get("dueDate")
                last_ts = sig.get("last_activity_ts") or sig.get("lastActivityTs") or iso_utc(now)
                links = _sanitize_links(sig.get("links") or [])

                if prev:
                    if parse_iso(last_ts) < parse_iso(prev["last_activity_ts"]):
                        last_ts = prev["last_activity_ts"]
                    if prev["bucket_user_set"]:
                        bucket = prev["bucket"]
                    if prev["tier_user_set"]:
                        tier = prev["tier"]
                    if prev["due_date_user_set"]:
                        due_date = prev["due_date"]
                    rev_note = sig.get("revision_note") or sig.get("revisionNote")
                    if rev_note is None:
                        rev_note = prev["revision_note"]
                    conn.execute(
                        """
                        UPDATE signals SET
                            source_thread_id=?, bucket=?, tier=?, score=?, source=?,
                            qualification_reason=?, channel=?, senders=?, timestamp_label=?,
                            last_activity_ts=?, due_date=?, unread=?, starred=?, title=?,
                            summary=?, rationale=?, action_text=?, revision_note=?, links_json=?
                        WHERE id=?
                        """,
                        (
                            sig.get("source_thread_id") or prev["source_thread_id"],
                            bucket,
                            tier,
                            int(sig.get("score", prev["score"])),
                            sig.get("source", prev["source"]),
                            sig.get("qualification_reason")
                            or sig.get("qualificationReason")
                            or prev["qualification_reason"],
                            sig.get("channel", prev["channel"]),
                            sig.get("senders", prev["senders"]),
                            sig.get("timestamp", prev["timestamp_label"]),
                            last_ts,
                            due_date,
                            1 if sig.get("unread") else 0,
                            1 if sig.get("starred") else 0,
                            sig.get("title", prev["title"]),
                            sig.get("summary", prev["summary"]),
                            sig.get("rationale", prev["rationale"]),
                            sig.get("action", prev["action_text"]),
                            rev_note,
                            json.dumps(links, ensure_ascii=False),
                            sid,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO signals (
                            id, source_thread_id, bucket, tier, score, source,
                            qualification_reason, channel, senders, timestamp_label,
                            last_activity_ts, due_date, unread, starred, title, summary,
                            rationale, action_text, revision_note, links_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            sid,
                            sig.get("source_thread_id") or "",
                            bucket,
                            tier,
                            int(sig.get("score", 50)),
                            sig.get("source", "chat"),
                            sig.get("qualification_reason") or sig.get("qualificationReason") or "",
                            sig.get("channel", ""),
                            sig.get("senders", ""),
                            sig.get("timestamp", ""),
                            last_ts,
                            due_date,
                            1 if sig.get("unread") else 0,
                            1 if sig.get("starred") else 0,
                            sig.get("title", ""),
                            sig.get("summary", ""),
                            sig.get("rationale", ""),
                            sig.get("action", ""),
                            sig.get("revision_note") or sig.get("revisionNote"),
                            json.dumps(links, ensure_ascii=False),
                        ),
                    )
                upserted += 1

            # 3. Safe retirement (never delete user-pinned, noise feedback, or active chat signals)
            for rid in patch.get("retire_signal_ids", []):
                cur = conn.execute(
                    """
                    DELETE FROM signals
                    WHERE id = ? AND bucket_user_set = 0
                      AND COALESCE(dismiss_kind, '') != 'noise'
                      AND session_id IS NULL
                    """,
                    (rid,),
                )
                retired += cur.rowcount

            # 4. Deadline escalation, stale decay, seen pruning
            maint = self._apply_deadline_and_decay(conn, now)
            self._prune_seen(conn, now)

            # 5. Update metadata
            self.set_meta(conn, "last_run_utc", str(patch.get("run_utc") or iso_utc(now)))
            self.set_meta(conn, "last_refresh_epoch", str(int(now.timestamp())))
            self.set_meta(
                conn, "last_scanned_chat", str(int(patch.get("scanned_chat_messages", 0)))
            )
            self.set_meta(
                conn, "last_scanned_email", str(int(patch.get("scanned_email_threads", 0)))
            )
            prev_noise = int(self.get_meta(conn, "total_noise_filtered", "0") or 0)
            self.set_meta(
                conn,
                "total_noise_filtered",
                str(prev_noise + int(patch.get("new_noise_filtered", 0))),
            )
            if patch.get("filtered_noise_summary"):
                self.set_meta(conn, "filtered_noise_summary", str(patch["filtered_noise_summary"]))

        return {
            "upserted": upserted,
            "skipped_noise": skipped_noise,
            "retired": retired,
            "escalated": maint["escalated"],
            "decayed": maint["decayed"],
        }

    def record_noop_run(self, now: datetime.datetime | None = None) -> dict[str, int]:
        """Advances watermarks and runs deadline escalation/decay on a 0-delta fast exit."""
        now = now or utc_now()
        with self.connect() as conn, conn:
            maint = self._apply_deadline_and_decay(conn, now)
            self._prune_seen(conn, now)
            self.set_meta(conn, "last_run_utc", iso_utc(now))
            self.set_meta(conn, "last_refresh_epoch", str(int(now.timestamp())))
            self.set_meta(conn, "last_scanned_chat", "0")
            self.set_meta(conn, "last_scanned_email", "0")
        return maint

    # ------------------------------------------------------------------
    # Signal CRUD & User Overrides
    # ------------------------------------------------------------------
    def get_signal(self, signal_id: str) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM signals WHERE id = ?", (signal_id,)).fetchone()
        if not row:
            raise KeyError(f"Unknown signal id: {signal_id}")
        return _row_to_signal(row)

    def set_signal_done(self, signal_id: str, done: bool = True) -> dict[str, Any]:
        with self.connect() as conn, conn:
            row = conn.execute(
                "SELECT last_activity_ts FROM signals WHERE id = ?", (signal_id,)
            ).fetchone()
            if not row:
                raise KeyError(f"Unknown signal id: {signal_id}")
            new_done_ts = row["last_activity_ts"] if done else None
            conn.execute(
                "UPDATE signals SET done_at_ts = ?, dismissed_at_ts = NULL, "
                "dismiss_kind = NULL, feedback_note = NULL WHERE id = ?",
                (new_done_ts, signal_id),
            )
        return self.get_signal(signal_id)

    def set_signal_bucket(self, signal_id: str, bucket: str) -> dict[str, Any]:
        if bucket not in VALID_BUCKETS:
            raise ValueError(f"Invalid bucket: {bucket}")
        with self.connect() as conn, conn:
            row = conn.execute(
                "SELECT qualification_reason FROM signals WHERE id = ?", (signal_id,)
            ).fetchone()
            if not row:
                raise KeyError(f"Unknown signal id: {signal_id}")
            reason = "Promoted from Inbox" if bucket == "action" else row["qualification_reason"]
            conn.execute(
                "UPDATE signals SET bucket = ?, bucket_user_set = 1, "
                "dismissed_at_ts = NULL, dismiss_kind = NULL, feedback_note = NULL, "
                "done_at_ts = NULL, qualification_reason = ? WHERE id = ?",
                (bucket, reason, signal_id),
            )
        return self.get_signal(signal_id)

    def set_signal_dismissed(
        self,
        signal_id: str,
        dismissed: bool = True,
        *,
        kind: str = "read",
        note: str | None = None,
    ) -> dict[str, Any]:
        if kind not in VALID_DISMISS_KINDS:
            raise ValueError(f"Invalid dismiss kind: {kind}")
        with self.connect() as conn, conn:
            row = conn.execute(
                "SELECT last_activity_ts FROM signals WHERE id = ?", (signal_id,)
            ).fetchone()
            if not row:
                raise KeyError(f"Unknown signal id: {signal_id}")
            if dismissed:
                conn.execute(
                    "UPDATE signals SET dismissed_at_ts = ?, dismiss_kind = ?, "
                    "feedback_note = ?, done_at_ts = NULL WHERE id = ?",
                    (row["last_activity_ts"], kind, (note or "").strip() or None, signal_id),
                )
            else:
                conn.execute(
                    "UPDATE signals SET dismissed_at_ts = NULL, dismiss_kind = NULL, "
                    "feedback_note = NULL WHERE id = ?",
                    (signal_id,),
                )
        return self.get_signal(signal_id)

    def set_signal_due_date(self, signal_id: str, due_date: str | None) -> dict[str, Any]:
        cleaned = (due_date or "").strip() or None
        if cleaned:
            datetime.date.fromisoformat(cleaned)  # Validates YYYY-MM-DD
        with self.connect() as conn, conn:
            row = conn.execute("SELECT id FROM signals WHERE id = ?", (signal_id,)).fetchone()
            if not row:
                raise KeyError(f"Unknown signal id: {signal_id}")
            conn.execute(
                "UPDATE signals SET due_date = ?, due_date_user_set = ? WHERE id = ?",
                (cleaned, 1 if cleaned else 0, signal_id),
            )
        return self.get_signal(signal_id)

    def set_signal_priority(self, signal_id: str, tier: str) -> dict[str, Any]:
        if tier not in VALID_TIERS:
            raise ValueError(f"Invalid tier: {tier}")
        with self.connect() as conn, conn:
            row = conn.execute("SELECT id FROM signals WHERE id = ?", (signal_id,)).fetchone()
            if not row:
                raise KeyError(f"Unknown signal id: {signal_id}")
            conn.execute(
                "UPDATE signals SET tier = ?, tier_user_set = 1 WHERE id = ?",
                (tier, signal_id),
            )
        return self.get_signal(signal_id)

    def set_signal_session(self, signal_id: str, session_id: str) -> dict[str, Any]:
        with self.connect() as conn, conn:
            conn.execute("UPDATE signals SET session_id = ? WHERE id = ?", (session_id, signal_id))
        return self.get_signal(signal_id)

    def get_dashboard_payload(self) -> dict[str, Any]:
        """Returns the complete JSON payload rendered by the 3-column Focus Dashboard."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM signals ORDER BY score DESC, last_activity_ts DESC, id ASC"
            ).fetchall()
            signals = [_row_to_signal(r) for r in rows]
            meta = {
                "ownerName": self.owner_name,
                "ownerEmail": self.owner_email,
                "timezone": self.timezone,
                "monitoredSpaces": list(self.monitored_spaces),
                "lastRunUtc": self.get_meta(conn, "last_run_utc", ""),
                "lastRefreshEpoch": int(self.get_meta(conn, "last_refresh_epoch", "0") or 0),
                "lastScannedChat": int(self.get_meta(conn, "last_scanned_chat", "0") or 0),
                "lastScannedEmail": int(self.get_meta(conn, "last_scanned_email", "0") or 0),
                "totalNoiseFiltered": int(self.get_meta(conn, "total_noise_filtered", "0") or 0),
                "filteredNoiseSummary": self.get_meta(conn, "filtered_noise_summary", ""),
                "theme": self.get_meta(conn, "theme", "dark"),
            }
            feedback = self.get_feedback_examples(conn)
        return {
            "meta": meta,
            "signals": signals,
            "feedback": feedback,
        }

    def reset_all(self) -> None:
        """Clears signals, watermarks, telemetry, and audit logs (for clean demo resets)."""
        with self.connect() as conn, conn:
            for table in (
                "signals",
                "seen_chat_messages",
                "seen_email_threads",
                "kv_meta",
                "telemetry_runs",
                "audit_log",
            ):
                conn.execute(f"DELETE FROM {table}")  # noqa: S608
