"""SQLite persistence for idempotency, follow-up timers, takeover flags, and metrics."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


class Clock:
    """Controllable clock supporting real UTC/IST time and test time-travel."""

    def __init__(self, initial_now: datetime | None = None) -> None:
        self._fixed_now: datetime | None = (
            self._ensure_utc(initial_now) if initial_now else None
        )

    @staticmethod
    def _ensure_utc(dt: datetime) -> datetime:
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def now_utc(self) -> datetime:
        if self._fixed_now is not None:
            return self._fixed_now
        return datetime.now(timezone.utc)

    def now_ist(self) -> datetime:
        return self.now_utc().astimezone(IST)

    def set_now(self, dt: datetime) -> datetime:
        self._fixed_now = self._ensure_utc(dt)
        return self._fixed_now

    def advance(self, *, hours: float = 0.0, minutes: float = 0.0, days: float = 0.0) -> datetime:
        base = self.now_utc()
        self._fixed_now = base + timedelta(days=days, hours=hours, minutes=minutes)
        return self._fixed_now

    def reset_to_realtime(self) -> None:
        self._fixed_now = None


class SQLiteStore:
    """Thread-safe SQLite store for durable agent state across restarts."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS processed_messages (
                    message_id TEXT PRIMARY KEY,
                    phone TEXT NOT NULL,
                    processed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS contact_state (
                    phone TEXT PRIMARY KEY,
                    human_takeover INTEGER NOT NULL DEFAULT 0,
                    opted_out INTEGER NOT NULL DEFAULT 0,
                    hesitation_count INTEGER NOT NULL DEFAULT 0,
                    last_inbound_at TEXT,
                    last_outbound_at TEXT,
                    last_topic TEXT,
                    topic_failures_json TEXT NOT NULL DEFAULT '{}',
                    callback_preference TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS scheduled_jobs (
                    job_id TEXT PRIMARY KEY,
                    phone TEXT NOT NULL,
                    job_type TEXT NOT NULL,
                    run_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    executed_at TEXT
                );

                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    phone TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    stage TEXT DEFAULT '',
                    detail TEXT NOT NULL,
                    response_time_ms REAL DEFAULT 0.0
                );

                CREATE TABLE IF NOT EXISTS contacts_snapshot (
                    phone TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )

    # --- Idempotency ---
    def is_message_processed(self, message_id: str) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM processed_messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            return row is not None

    def mark_message_processed(self, message_id: str, phone: str, now_utc: datetime) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO processed_messages (message_id, phone, processed_at)
                VALUES (?, ?, ?)
                """,
                (message_id, phone, now_utc.isoformat()),
            )

    # --- Contact operational state ---
    def get_contact_state(self, phone: str) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM contact_state WHERE phone = ?",
                (phone,),
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO contact_state (phone) VALUES (?)",
                    (phone,),
                )
                return {
                    "phone": phone,
                    "human_takeover": False,
                    "opted_out": False,
                    "hesitation_count": 0,
                    "last_inbound_at": None,
                    "last_outbound_at": None,
                    "last_topic": None,
                    "topic_failures": {},
                    "callback_preference": "",
                }
            return {
                "phone": row["phone"],
                "human_takeover": bool(row["human_takeover"]),
                "opted_out": bool(row["opted_out"]),
                "hesitation_count": int(row["hesitation_count"]),
                "last_inbound_at": (
                    datetime.fromisoformat(row["last_inbound_at"])
                    if row["last_inbound_at"]
                    else None
                ),
                "last_outbound_at": (
                    datetime.fromisoformat(row["last_outbound_at"])
                    if row["last_outbound_at"]
                    else None
                ),
                "last_topic": row["last_topic"],
                "topic_failures": json.loads(row["topic_failures_json"] or "{}"),
                "callback_preference": row["callback_preference"] or "",
            }

    def update_contact_state(self, phone: str, **fields: Any) -> dict[str, Any]:
        state = self.get_contact_state(phone)
        state.update(fields)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE contact_state
                SET human_takeover = ?,
                    opted_out = ?,
                    hesitation_count = ?,
                    last_inbound_at = ?,
                    last_outbound_at = ?,
                    last_topic = ?,
                    topic_failures_json = ?,
                    callback_preference = ?
                WHERE phone = ?
                """,
                (
                    1 if state["human_takeover"] else 0,
                    1 if state["opted_out"] else 0,
                    int(state["hesitation_count"]),
                    state["last_inbound_at"].isoformat()
                    if isinstance(state["last_inbound_at"], datetime)
                    else state["last_inbound_at"],
                    state["last_outbound_at"].isoformat()
                    if isinstance(state["last_outbound_at"], datetime)
                    else state["last_outbound_at"],
                    state["last_topic"],
                    json.dumps(state.get("topic_failures", {})),
                    state.get("callback_preference", ""),
                    phone,
                ),
            )
        return state

    # --- Contact snapshot (for dashboard & restart durability) ---
    def save_contact_snapshot(self, phone: str, payload: dict[str, Any], now_utc: datetime) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO contacts_snapshot (phone, payload_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(phone) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (phone, json.dumps(payload, default=str), now_utc.isoformat()),
            )

    def load_contact_snapshots(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM contacts_snapshot ORDER BY updated_at DESC"
            ).fetchall()
            return [json.loads(r["payload_json"]) for r in rows]

    # --- Scheduled follow-up & voice jobs ---
    def upsert_job(
        self,
        job_id: str,
        phone: str,
        job_type: str,
        run_at: datetime,
        now_utc: datetime,
        payload: dict[str, Any] | None = None,
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO scheduled_jobs
                    (job_id, phone, job_type, run_at, status, payload_json, created_at)
                VALUES (?, ?, ?, ?, 'pending', ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    run_at = excluded.run_at,
                    status = 'pending',
                    payload_json = excluded.payload_json,
                    executed_at = NULL
                """,
                (
                    job_id,
                    phone,
                    job_type,
                    run_at.astimezone(timezone.utc).isoformat(),
                    json.dumps(payload or {}),
                    now_utc.isoformat(),
                ),
            )

    def get_due_jobs(self, now_utc: datetime) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM scheduled_jobs
                WHERE status = 'pending' AND run_at <= ?
                ORDER BY run_at ASC
                """,
                (now_utc.astimezone(timezone.utc).isoformat(),),
            ).fetchall()
            return [
                {
                    "job_id": r["job_id"],
                    "phone": r["phone"],
                    "job_type": r["job_type"],
                    "run_at": datetime.fromisoformat(r["run_at"]),
                    "payload": json.loads(r["payload_json"] or "{}"),
                }
                for r in rows
            ]

    def mark_job_executed(self, job_id: str, now_utc: datetime) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE scheduled_jobs SET status = 'executed', executed_at = ? WHERE job_id = ?",
                (now_utc.isoformat(), job_id),
            )

    def cancel_jobs_for_phone(
        self, phone: str, job_types: list[str] | None = None
    ) -> int:
        with self._lock, self._connect() as conn:
            if job_types:
                placeholders = ",".join("?" for _ in job_types)
                cur = conn.execute(
                    f"""
                    UPDATE scheduled_jobs
                    SET status = 'cancelled'
                    WHERE phone = ? AND status = 'pending' AND job_type IN ({placeholders})
                    """,
                    (phone, *job_types),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE scheduled_jobs
                    SET status = 'cancelled'
                    WHERE phone = ? AND status = 'pending'
                    """,
                    (phone,),
                )
            return cur.rowcount

    def list_jobs(self, phone: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM scheduled_jobs WHERE 1=1"
        params: list[Any] = []
        if phone:
            query += " AND phone = ?"
            params.append(phone)
        if status:
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY run_at ASC"
        with self._lock, self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
            return [dict(r) for r in rows]

    # --- Event & metrics audit trail ---
    def record_event(
        self,
        now_utc: datetime,
        phone: str,
        event_type: str,
        detail: str,
        stage: str = "",
        response_time_ms: float = 0.0,
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO events (created_at, phone, event_type, stage, detail, response_time_ms)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (now_utc.isoformat(), phone, event_type, stage, detail, response_time_ms),
            )

    def list_events(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_metrics(self) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            avg_row = conn.execute(
                "SELECT AVG(response_time_ms) AS avg_ms FROM events WHERE response_time_ms > 0"
            ).fetchone()
            escalations_count = conn.execute(
                "SELECT COUNT(*) AS cnt FROM events WHERE event_type = 'escalation'"
            ).fetchone()["cnt"]
            active_takeovers = conn.execute(
                "SELECT COUNT(*) AS cnt FROM contact_state WHERE human_takeover = 1"
            ).fetchone()["cnt"]
            pending_jobs = conn.execute(
                "SELECT COUNT(*) AS cnt FROM scheduled_jobs WHERE status = 'pending'"
            ).fetchone()["cnt"]
            return {
                "avg_response_time_ms": round(float(avg_row["avg_ms"] or 0.0), 2),
                "total_escalations": int(escalations_count),
                "active_takeovers": int(active_takeovers),
                "pending_followups": int(pending_jobs),
            }

    def clear_all(self) -> None:
        """Reset all persisted demo/runtime tables cleanly."""
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                DELETE FROM processed_messages;
                DELETE FROM contact_state;
                DELETE FROM scheduled_jobs;
                DELETE FROM events;
                DELETE FROM contacts_snapshot;
                """
            )
