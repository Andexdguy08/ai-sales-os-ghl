"""Write results back to GHL through the adapter. Each write is idempotent and logged in `ghl_writes`.

Seeded (MOCKED) and SIMULATED records are always forced through the mock adapter, so demo data can never
reach a real GHL account even when the adapter is in live mode.
"""
from __future__ import annotations

import sqlite3
from datetime import timedelta

from . import clock
from .adapters import ghl


def application_result(conn: sqlite3.Connection, result: dict, key: str) -> list[dict]:
    """Custom fields, grade tag, assigned user, opportunity and (when a slot was booked) the appointment."""
    lead, grading, closer, appointment = result["lead"], result["grading"], result.get("closer"), result.get("appointment")
    mock = lead["data_label"] in ("MOCKED", "SIMULATED")
    contact_id = lead["ext_id"]
    grade = grading["grade"]
    writes = [
        ("contact.update_fields", {"custom_fields": {
            "ai_grade": grade, "ai_score": grading["score"], "ai_grade_reason": grading["explanation"][:900],
            "ai_assigned_closer": closer["name"] if closer else "", "ai_next_action": grading["next_action"]}}),
        ("contact.set_tags", {"tags": [ghl.GRADE_TAGS[grade]]}),
        ("opportunity.upsert", {"name": f"{lead['name']} - {grade} grade application", "status": "open", "grade": grade,
                                "closer_key": closer["key"] if closer else None}),
    ]
    if closer:
        writes.append(("contact.assign_user", {"closer_key": closer["key"]}))
    if closer and appointment:
        start = clock.parse(appointment["start_utc"])
        writes.append(("appointment.create", {
            "closer_key": closer["key"], "start": clock.iso(start),
            "end": clock.iso(start + timedelta(minutes=appointment["duration_min"])),
            "title": f"Strategy call: {lead['name']} ({grade})", "os_appointment_id": appointment["ext_id"]}))
    return [{"operation": op, **ghl.write(conn, operation=op, target=contact_id, payload=payload,
                                          idempotency_key=f"{key}:{op}", force_mock=mock)} for op, payload in writes]
