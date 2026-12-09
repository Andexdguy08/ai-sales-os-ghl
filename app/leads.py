"""Lead identity: one lead per contact. Repeat applications and repeat webhooks never create duplicates."""
from __future__ import annotations

import re
import sqlite3

from . import clock, db


def normalise_phone(phone: str | None) -> str | None:
    if not phone:
        return None
    digits = re.sub(r"[^\d+]", "", str(phone))
    return digits or None


def normalise_email(email: str | None) -> str | None:
    return str(email).strip().lower() if email else None


def find(conn: sqlite3.Connection, *, ext_id: str | None = None, email: str | None = None,
         phone: str | None = None) -> dict | None:
    if ext_id:
        row = db.one(conn, "SELECT * FROM leads WHERE ext_id=?", (str(ext_id),))
        if row:
            return row
    email = normalise_email(email)
    if email:
        row = db.one(conn, "SELECT * FROM leads WHERE email=?", (email,))
        if row:
            return row
    phone = normalise_phone(phone)
    if phone:
        row = db.one(conn, "SELECT * FROM leads WHERE phone=?", (phone,))
        if row:
            return row
    return None


def resolve(conn: sqlite3.Connection, contact: dict, *, label: str = "MOCKED", source: str | None = None) -> dict:
    """Find the lead for a contact or create it. Matching order: external id, then email, then phone."""
    ext_id = contact.get("id") or contact.get("contact_id") or contact.get("ext_id")
    email = normalise_email(contact.get("email"))
    phone = normalise_phone(contact.get("phone"))
    existing = find(conn, ext_id=ext_id, email=email, phone=phone)
    if existing:
        updates = {}
        for field, value in (("email", email), ("phone", phone), ("timezone", contact.get("timezone"))):
            if value and not existing.get(field):
                updates[field] = value
        name = contact.get("name")
        if name and existing["name"].startswith("Contact "):
            updates["name"] = name
        if updates:
            sets = ", ".join(f"{k}=?" for k in updates)
            conn.execute(f"UPDATE leads SET {sets} WHERE id=?", (*updates.values(), existing["id"]))
            existing.update(updates)
        return existing
    if not ext_id:
        ext_id = "os_" + (email or phone or f"anon_{clock.now().timestamp():.0f}")
    name = contact.get("name") or " ".join(
        p for p in (contact.get("first_name"), contact.get("last_name")) if p) or f"Contact {str(ext_id)[:8]}"
    conn.execute(
        "INSERT INTO leads(ext_id, name, email, phone, timezone, source, created_at, data_label) VALUES(?,?,?,?,?,?,?,?)",
        (str(ext_id), name, email, phone, contact.get("timezone") or "America/New_York",
         source or contact.get("source") or "unknown", contact.get("created_at") or clock.now_iso(), label))
    return db.one(conn, "SELECT * FROM leads WHERE ext_id=?", (str(ext_id),))


def closer_by_ref(conn: sqlite3.Connection, ref) -> dict | None:
    """Look a closer up by internal key, GHL user id, id or exact name."""
    if ref is None or ref == "":
        return None
    return db.one(conn, "SELECT * FROM closers WHERE key=? OR ghl_user_id=? OR name=? OR CAST(id AS TEXT)=?",
                  (str(ref), str(ref), str(ref), str(ref)))
