"""Append-only event store with idempotent ingestion and replayable projections."""
from __future__ import annotations

import hashlib
import sqlite3
import traceback
from typing import Callable

from . import clock, db

HANDLERS: dict[str, Callable[[sqlite3.Connection, dict], dict | None]] = {}

# Derived tables that are rebuilt purely from the event log by `replay`.
REPLAYABLE_TABLES = ("attributions", "payments", "sales_calls", "opportunities", "appointments")
REPLAYABLE_TYPES = ("appointment.booked", "appointment.status", "call.disposition", "opportunity.status",
                    "payment.received")


def handler(event_type: str):
    def register(fn):
        HANDLERS[event_type] = fn
        return fn
    return register


def make_event_id(idempotency_key: str) -> str:
    return "evt_" + hashlib.sha256(idempotency_key.encode()).hexdigest()[:20]


def hash_key(*parts) -> str:
    return hashlib.sha256("|".join("" if p is None else str(p) for p in parts).encode()).hexdigest()[:32]


def _row_to_event(row: dict) -> dict:
    event = dict(row)
    event["payload"] = db.unj(row["payload"], {})
    return event


def append(conn: sqlite3.Connection, *, source: str, type: str, payload: dict, idempotency_key: str,
           occurred_at: str | None = None, raw_body: str | None = None, label: str = "MOCKED",
           endpoint: str | None = None, auth: str | None = None) -> tuple[dict, bool]:
    """Append one event. Returns (event, is_new). A repeated idempotency key appends nothing."""
    received = clock.now_iso()
    with db.tx(conn):
        existing = db.one(conn, "SELECT * FROM events WHERE idempotency_key=?", (idempotency_key,))
        if existing:
            if endpoint:
                conn.execute("INSERT INTO deliveries(received_at, endpoint, idempotency_key, duplicate, auth, event_id, note)"
                             " VALUES(?,?,?,?,?,?,?)", (received, endpoint, idempotency_key, 1, auth,
                                                        existing["event_id"], "duplicate ignored"))
            return _row_to_event(existing), False
        event_id = make_event_id(idempotency_key)
        conn.execute(
            "INSERT INTO events(event_id, idempotency_key, source, type, occurred_at, received_at, payload, raw_body, data_label)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (event_id, idempotency_key, source, type, occurred_at or received, received, db.j(payload), raw_body, label))
        if endpoint:
            conn.execute("INSERT INTO deliveries(received_at, endpoint, idempotency_key, duplicate, auth, event_id, note)"
                         " VALUES(?,?,?,?,?,?,?)", (received, endpoint, idempotency_key, 0, auth, event_id, type))
        return _row_to_event(db.one(conn, "SELECT * FROM events WHERE event_id=?", (event_id,))), True


def process(conn: sqlite3.Connection, event: dict) -> dict:
    """Apply the projection for one event and record the outcome. Never raises: failures are stored and visible."""
    fn = HANDLERS.get(event["type"])
    try:
        with db.tx(conn):
            result = fn(conn, event) if fn else {"note": "stored only (no projection for this type)"}
            status, error = "processed", None
    except Exception as exc:  # noqa: BLE001 - a bad event must never take the receiver down
        result, status = None, "failed"
        error = f"{type(exc).__name__}: {exc}"
        traceback.print_exc()
    with db.tx(conn):
        conn.execute(
            "INSERT INTO event_processing(event_id, status, error, processed_at, result) VALUES(?,?,?,?,?)"
            " ON CONFLICT(event_id) DO UPDATE SET status=excluded.status, error=excluded.error,"
            " processed_at=excluded.processed_at, result=excluded.result",
            (event["event_id"], status, error, clock.now_iso(), db.j(result) if result is not None else None))
    return {"status": status, "error": error, "result": result}


def record(conn: sqlite3.Connection, **kwargs) -> tuple[dict, bool, dict | None]:
    """Append and, when new, process. Returns (event, is_new, outcome)."""
    event, is_new = append(conn, **kwargs)
    if not is_new:
        return event, False, None
    return event, True, process(conn, event)


def get(conn: sqlite3.Connection, event_id: str) -> dict | None:
    row = db.one(conn, "SELECT * FROM events WHERE event_id=?", (event_id,))
    return _row_to_event(row) if row else None


def replay(conn: sqlite3.Connection) -> dict:
    """Rebuild the Module 3 derived tables from the event log alone, in event-time order."""
    with db.tx(conn):
        for table in REPLAYABLE_TABLES:
            conn.execute(f"DELETE FROM {table}")
        placeholders = ",".join("?" for _ in REPLAYABLE_TYPES)
        log = db.rows(conn, f"SELECT * FROM events WHERE type IN ({placeholders}) ORDER BY occurred_at, id",
                      REPLAYABLE_TYPES)
        applied = 0
        for row in log:
            event = _row_to_event(row)
            HANDLERS[event["type"]](conn, event)
            applied += 1
    return {"events_replayed": applied}
