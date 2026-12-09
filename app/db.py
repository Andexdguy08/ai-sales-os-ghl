"""SQLite storage. The `events` table is append-only (enforced by triggers); everything else is derived or reference data."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT NOT NULL UNIQUE,
  idempotency_key TEXT NOT NULL UNIQUE,
  source TEXT NOT NULL,
  type TEXT NOT NULL,
  occurred_at TEXT NOT NULL,
  received_at TEXT NOT NULL,
  payload TEXT NOT NULL,
  raw_body TEXT,
  data_label TEXT NOT NULL DEFAULT 'MOCKED'
);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events is append-only'); END;

-- Processing outcome per event (kept apart so the event row itself never changes).
CREATE TABLE IF NOT EXISTS event_processing (
  event_id TEXT PRIMARY KEY, status TEXT NOT NULL, error TEXT, processed_at TEXT NOT NULL, result TEXT
);
-- Every delivery attempt, including duplicates that were ignored.
CREATE TABLE IF NOT EXISTS deliveries (
  id INTEGER PRIMARY KEY AUTOINCREMENT, received_at TEXT NOT NULL, endpoint TEXT NOT NULL,
  idempotency_key TEXT, duplicate INTEGER NOT NULL DEFAULT 0, auth TEXT, event_id TEXT, note TEXT
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS closers (
  id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
  ghl_user_id TEXT, active INTEGER NOT NULL DEFAULT 1, unavailable_until TEXT, unavailable_reason TEXT,
  timezone TEXT NOT NULL, work_start TEXT NOT NULL, work_end TEXT NOT NULL, work_days TEXT NOT NULL,
  daily_cap INTEGER NOT NULL, specialisations TEXT NOT NULL, grades TEXT NOT NULL, bio TEXT
);
CREATE TABLE IF NOT EXISTS leads (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ext_id TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
  email TEXT, phone TEXT, timezone TEXT, source TEXT, created_at TEXT NOT NULL,
  assigned_closer_id INTEGER REFERENCES closers(id), dnc INTEGER NOT NULL DEFAULT 0,
  opted_out INTEGER NOT NULL DEFAULT 0, data_label TEXT NOT NULL DEFAULT 'MOCKED'
);
CREATE INDEX IF NOT EXISTS leads_email ON leads(email);
CREATE INDEX IF NOT EXISTS leads_phone ON leads(phone);

CREATE TABLE IF NOT EXISTS applications (
  id INTEGER PRIMARY KEY AUTOINCREMENT, lead_id INTEGER NOT NULL REFERENCES leads(id),
  submitted_at TEXT NOT NULL, source TEXT, answers TEXT NOT NULL,
  grade TEXT, score REAL, grading TEXT, graded_at TEXT, status TEXT NOT NULL DEFAULT 'received'
);
CREATE TABLE IF NOT EXISTS allocation_decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, application_id INTEGER REFERENCES applications(id),
  lead_id INTEGER NOT NULL REFERENCES leads(id), created_at TEXT NOT NULL,
  strategy TEXT NOT NULL, policy_version TEXT NOT NULL, inputs TEXT NOT NULL, candidates TEXT NOT NULL,
  chosen_closer_id INTEGER REFERENCES closers(id), outcome TEXT NOT NULL, reason TEXT NOT NULL,
  appointment_ext_id TEXT, override_of INTEGER, decided_by TEXT NOT NULL DEFAULT 'engine', trigger TEXT
);
CREATE TABLE IF NOT EXISTS waiting_queue (
  id INTEGER PRIMARY KEY AUTOINCREMENT, lead_id INTEGER NOT NULL REFERENCES leads(id),
  application_id INTEGER, queue TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'waiting', resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS appointments (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ext_id TEXT NOT NULL UNIQUE,
  lead_id INTEGER NOT NULL REFERENCES leads(id), closer_id INTEGER REFERENCES closers(id),
  start_utc TEXT NOT NULL, duration_min INTEGER NOT NULL DEFAULT 45,
  status TEXT NOT NULL DEFAULT 'booked', status_at TEXT NOT NULL, booked_at TEXT NOT NULL,
  set_by TEXT NOT NULL DEFAULT 'application', replaces_ext_id TEXT, note TEXT
);
-- Belt and braces for "no double booking": one active appointment per closer per start time.
CREATE UNIQUE INDEX IF NOT EXISTS appointments_one_per_slot ON appointments(closer_id, start_utc)
  WHERE status IN ('booked', 'confirmed', 'showed', 'noshow');
CREATE INDEX IF NOT EXISTS appointments_lead ON appointments(lead_id);

CREATE TABLE IF NOT EXISTS sales_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT, appointment_ext_id TEXT NOT NULL UNIQUE,
  lead_id INTEGER NOT NULL REFERENCES leads(id), closer_id INTEGER REFERENCES closers(id),
  occurred_at TEXT NOT NULL, duration_min INTEGER, disposition_raw TEXT NOT NULL,
  disposition TEXT NOT NULL, attended INTEGER, qualified INTEGER, won INTEGER NOT NULL DEFAULT 0,
  attributable INTEGER NOT NULL DEFAULT 0, cash_reported_cents INTEGER, offer TEXT, notes TEXT,
  recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS opportunities (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ext_id TEXT NOT NULL UNIQUE,
  lead_id INTEGER NOT NULL REFERENCES leads(id), closer_id INTEGER REFERENCES closers(id),
  status TEXT NOT NULL, value_cents INTEGER NOT NULL DEFAULT 0, status_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS payments (
  id INTEGER PRIMARY KEY AUTOINCREMENT, transaction_id TEXT NOT NULL UNIQUE,
  lead_id INTEGER REFERENCES leads(id), contact_ext_id TEXT, amount_cents INTEGER NOT NULL,
  currency TEXT NOT NULL DEFAULT 'USD', status TEXT NOT NULL, kind TEXT NOT NULL,
  refund_of TEXT, paid_at TEXT NOT NULL, source_event_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attributions (
  payment_id INTEGER PRIMARY KEY REFERENCES payments(id), sales_call_id INTEGER REFERENCES sales_calls(id),
  closer_id INTEGER REFERENCES closers(id), rule TEXT NOT NULL, explanation TEXT NOT NULL, policy_version TEXT NOT NULL
);
-- The (mock) payment processor's own ledger, used only by the reconciliation view.
CREATE TABLE IF NOT EXISTS processor_ledger (
  transaction_id TEXT PRIMARY KEY, contact_ext_id TEXT, amount_cents INTEGER NOT NULL, currency TEXT NOT NULL,
  status TEXT NOT NULL, kind TEXT NOT NULL, refund_of TEXT, created_at TEXT NOT NULL, note TEXT
);

CREATE TABLE IF NOT EXISTS conversations (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ext_id TEXT NOT NULL UNIQUE, lead_id INTEGER NOT NULL REFERENCES leads(id),
  closer_id INTEGER REFERENCES closers(id), channel TEXT NOT NULL DEFAULT 'SMS', closed INTEGER NOT NULL DEFAULT 0,
  scenario TEXT
);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ext_id TEXT NOT NULL UNIQUE,
  conversation_id INTEGER NOT NULL REFERENCES conversations(id), direction TEXT NOT NULL,
  body TEXT NOT NULL, sent_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS evaluations (
  id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id INTEGER NOT NULL REFERENCES conversations(id),
  created_at TEXT NOT NULL, rubric_version TEXT NOT NULL, model_version TEXT NOT NULL,
  total REAL NOT NULL, confidence REAL NOT NULL, categories TEXT NOT NULL, weaknesses TEXT NOT NULL,
  state TEXT NOT NULL, message_count INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS evaluations_conv ON evaluations(conversation_id, id);
CREATE TABLE IF NOT EXISTS suggestions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id INTEGER NOT NULL REFERENCES conversations(id),
  created_at TEXT NOT NULL, stage TEXT NOT NULL, text TEXT NOT NULL, rationale TEXT NOT NULL,
  model_version TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', final_text TEXT,
  decided_at TEXT, decided_by TEXT, sent INTEGER NOT NULL DEFAULT 0, basis_message_ext_id TEXT
);
CREATE TABLE IF NOT EXISTS alerts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, dedup_key TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL,
  kind TEXT NOT NULL, audience TEXT NOT NULL, subject TEXT NOT NULL, link TEXT
);

CREATE TABLE IF NOT EXISTS campaigns (
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'draft',
  config TEXT NOT NULL, created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT,
  sim_now TEXT, sim_started TEXT, dial_credit REAL NOT NULL DEFAULT 0, peak_concurrency INTEGER NOT NULL DEFAULT 0,
  data_label TEXT NOT NULL DEFAULT 'SIMULATED', seed INTEGER NOT NULL DEFAULT 7
);
CREATE TABLE IF NOT EXISTS dial_contacts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
  ext_id TEXT, name TEXT NOT NULL, phone TEXT NOT NULL, timezone TEXT NOT NULL,
  consent INTEGER NOT NULL DEFAULT 1, dnc INTEGER NOT NULL DEFAULT 0, opted_out INTEGER NOT NULL DEFAULT 0,
  profile TEXT, state TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at TEXT, last_disposition TEXT, blocked_rule TEXT, lead_id INTEGER,
  UNIQUE (campaign_id, phone)
);
CREATE INDEX IF NOT EXISTS dial_contacts_state ON dial_contacts(campaign_id, state, next_attempt_at);
CREATE TABLE IF NOT EXISTS voice_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id INTEGER REFERENCES campaigns(id),
  contact_id INTEGER REFERENCES dial_contacts(id), provider TEXT NOT NULL, provider_call_id TEXT NOT NULL UNIQUE,
  attempt INTEGER NOT NULL, state TEXT NOT NULL, started_at TEXT NOT NULL, answered_at TEXT, ended_at TEXT,
  duration_s INTEGER, disposition TEXT, transcript TEXT, cost_cents REAL NOT NULL DEFAULT 0,
  plan TEXT, error TEXT, appointment_ext_id TEXT, data_label TEXT NOT NULL DEFAULT 'SIMULATED'
);
CREATE INDEX IF NOT EXISTS voice_calls_state ON voice_calls(campaign_id, state);
CREATE TABLE IF NOT EXISTS dial_audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id INTEGER NOT NULL, contact_id INTEGER NOT NULL,
  at TEXT NOT NULL, sim_at TEXT, decision TEXT NOT NULL, rule TEXT NOT NULL, detail TEXT NOT NULL, checks TEXT
);
CREATE INDEX IF NOT EXISTS dial_audit_contact ON dial_audit(contact_id);
CREATE TABLE IF NOT EXISTS suppression_list (phone TEXT PRIMARY KEY, reason TEXT NOT NULL, added_at TEXT NOT NULL);

-- Every write to GHL (mock or live), keyed so a retry never writes twice.
CREATE TABLE IF NOT EXISTS ghl_writes (
  id INTEGER PRIMARY KEY AUTOINCREMENT, idempotency_key TEXT NOT NULL UNIQUE, at TEXT NOT NULL,
  mode TEXT NOT NULL, operation TEXT NOT NULL, target TEXT, payload TEXT NOT NULL, status TEXT NOT NULL, detail TEXT
);
"""


def connect(path: str | None = None) -> sqlite3.Connection:
    path = path or config.db_path()
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def reset_file() -> None:
    """Delete the database file (the demo reset). The events table itself never supports DELETE."""
    path = config.db_path()
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(path + suffix)
        except FileNotFoundError:
            pass


@contextmanager
def session():
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def tx(conn: sqlite3.Connection):
    """Write transaction that takes the write lock up front. Re-entrant: an inner tx joins the outer one."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def rows(conn: sqlite3.Connection, sql: str, params: tuple | list = ()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def one(conn: sqlite3.Connection, sql: str, params: tuple | list = ()) -> dict | None:
    r = conn.execute(sql, params).fetchone()
    return dict(r) if r else None


def scalar(conn: sqlite3.Connection, sql: str, params: tuple | list = ()):
    r = conn.execute(sql, params).fetchone()
    return r[0] if r else None


def get_setting(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    value = scalar(conn, "SELECT value FROM settings WHERE key=?", (key,))
    return default if value is None else value


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, value))


def j(value) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, default=str)


def unj(value, default=None):
    if value is None or value == "":
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default
