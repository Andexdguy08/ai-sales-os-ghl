"""Module 2c: closer calendars. Slots respect working hours, daily caps and existing bookings.

`book` is an atomic check-and-book: it takes the SQLite write lock, re-checks every rule, then inserts.
A partial unique index on (closer, start) backs it up. In live mode GHL calendars stay the booking
system of record; this engine owns the capacity and fairness rules GHL does not have.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .. import clock, config, db, events

ACTIVE = ("booked", "confirmed", "showed", "noshow")


class BookingError(Exception):
    pass


def is_available(closer: dict, at: datetime) -> bool:
    if not closer["active"]:
        return False
    until = closer.get("unavailable_until")
    return not (until and clock.parse(until) > at)


def _active_appointments(conn, closer_id: int, start: datetime, end: datetime) -> list[dict]:
    return db.rows(conn, "SELECT * FROM appointments WHERE closer_id=? AND status IN ('booked','confirmed','showed','noshow')"
                         " AND start_utc>=? AND start_utc<?", (closer_id, clock.iso(start), clock.iso(end)))


def day_plan(conn: sqlite3.Connection, closer: dict, now: datetime | None = None, days: int | None = None) -> list[dict]:
    """Per working day in the horizon: every grid slot with its state, plus the cap and how many are booked."""
    policy = config.load("allocation")
    now = now or clock.now()
    days = days or int(policy["booking_horizon_days"])
    tz = ZoneInfo(closer["timezone"])
    earliest = now + timedelta(minutes=int(policy["min_notice_minutes"]))
    step = timedelta(minutes=int(policy["slot_minutes"]))
    duration = timedelta(minutes=int(policy["duration_minutes"]))
    work_days = db.unj(closer["work_days"], [])
    sh, sm = map(int, closer["work_start"].split(":"))
    eh, em = map(int, closer["work_end"].split(":"))
    plan = []
    local_today = now.astimezone(tz).date()
    until = clock.parse(closer["unavailable_until"]) if closer.get("unavailable_until") else None
    for offset in range(days + 1):
        day = local_today + timedelta(days=offset)
        if day.weekday() not in work_days:
            continue
        day_start = datetime(day.year, day.month, day.day, tzinfo=tz)
        booked = _active_appointments(conn, closer["id"], day_start, day_start + timedelta(days=1))
        cursor = day_start.replace(hour=sh, minute=sm)
        close = day_start.replace(hour=eh, minute=em)
        slots = []
        while cursor + duration <= close:
            taken = next((a for a in booked if clock.parse(a["start_utc"]) < cursor + duration
                          and clock.parse(a["start_utc"]) + timedelta(minutes=a["duration_min"]) > cursor), None)
            if taken:
                state = "booked"
            elif cursor < earliest:
                state = "past"
            elif not closer["active"] or (until and until > cursor):
                state = "unavailable"
            elif len(booked) >= closer["daily_cap"]:
                state = "capped"
            else:
                state = "free"
            slots.append({"start": cursor, "start_utc": clock.iso(cursor), "state": state,
                          "appointment": taken})
            cursor += step
        plan.append({"date": day, "slots": slots, "booked": len(booked), "cap": closer["daily_cap"],
                     "free": min(sum(1 for s in slots if s["state"] == "free"), max(closer["daily_cap"] - len(booked), 0)),
                     "capacity": min(len(slots), closer["daily_cap"])})
    return plan


def free_slots(conn: sqlite3.Connection, closer: dict, now: datetime | None = None) -> list[datetime]:
    return [s["start"] for day in day_plan(conn, closer, now) for s in day["slots"] if s["state"] == "free"]


def capacity(conn: sqlite3.Connection, closer: dict, now: datetime | None = None) -> tuple[int, int]:
    plan = day_plan(conn, closer, now)
    return sum(d["free"] for d in plan), sum(d["capacity"] for d in plan)


def book(conn: sqlite3.Connection, *, lead_id: int, closer_id: int, start: datetime, set_by: str = "application",
         replaces: str | None = None, label: str = "MOCKED") -> dict:
    """Atomic check-and-book. Raises BookingError with the rule that failed; never double books or exceeds a cap."""
    policy = config.load("allocation")
    duration = int(policy["duration_minutes"])
    with db.tx(conn):  # BEGIN IMMEDIATE: one writer at a time, so check + insert cannot interleave with another booking
        closer = db.one(conn, "SELECT * FROM closers WHERE id=?", (closer_id,))
        lead = db.one(conn, "SELECT * FROM leads WHERE id=?", (lead_id,))
        if not closer or not lead:
            raise BookingError("unknown closer or lead")
        if not is_available(closer, start):
            raise BookingError(f"{closer['name']} is unavailable at that time")
        tz = ZoneInfo(closer["timezone"])
        local = start.astimezone(tz)
        end_local = local + timedelta(minutes=duration)
        if local.weekday() not in db.unj(closer["work_days"], []) or \
                local.strftime("%H:%M") < closer["work_start"] or end_local.strftime("%H:%M") > closer["work_end"] \
                or end_local.date() != local.date():
            raise BookingError(f"outside {closer['name']}'s working hours")
        day_start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        same_day = _active_appointments(conn, closer_id, day_start, day_start + timedelta(days=1))
        for a in same_day:
            other = clock.parse(a["start_utc"])
            if other < start + timedelta(minutes=duration) and other + timedelta(minutes=a["duration_min"]) > start:
                raise BookingError(f"slot already taken for {closer['name']}")
        if len(same_day) >= closer["daily_cap"]:
            raise BookingError(f"{closer['name']} is at the daily cap of {closer['daily_cap']} calls")
        # The appointment being replaced (reassignment, override) does not count as a clash for the lead.
        clash = db.one(conn, "SELECT 1 FROM appointments WHERE lead_id=? AND start_utc=? AND status IN ('booked','confirmed')"
                             " AND ext_id!=?", (lead_id, clock.iso(start), replaces or ""))
        if clash:
            raise BookingError("the lead already has an appointment at that time")
        booked_at = clock.now_iso()
        ext_id = "apt_" + events.hash_key(lead["ext_id"], closer["key"], clock.iso(start), booked_at)[:14]
        events.record(conn, source="os.calendar", type="appointment.booked", idempotency_key=f"booked:{ext_id}",
                      occurred_at=booked_at, label=label,
                      payload={"appointment_id": ext_id, "contact_id": lead["ext_id"], "closer_key": closer["key"],
                               "start": clock.iso(start), "duration_min": duration, "set_by": set_by,
                               "replaces": replaces})
        row = db.one(conn, "SELECT * FROM appointments WHERE ext_id=?", (ext_id,))
        if not row or row["status"] == "duplicate":
            raise BookingError("slot already taken")
        return row


def set_status(conn: sqlite3.Connection, ext_id: str, status: str, *, source: str = "os.calendar", note: str = "",
               label: str = "MOCKED", at: str | None = None) -> dict:
    at = at or clock.now_iso()
    event, _, outcome = events.record(
        conn, source=source, type="appointment.status", idempotency_key=f"status:{ext_id}:{status}:{at}",
        occurred_at=at, label=label, payload={"appointment_id": ext_id, "status": status, "note": note})
    return outcome or {}
