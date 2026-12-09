"""GoHighLevel adapter: `mock` records what would be written, `live` calls the real API v2.

Every write goes through `write()`, which logs it in `ghl_writes` under an idempotency key so a retried
event never writes twice. Credentials come from files/env only (see app/config.py) and are never logged.
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time

import httpx

from .. import clock, config, db

BASE = "https://services.leadconnectorhq.com"
VERSION = "2021-07-28"
PIPELINE_NAME = "AI Sales OS"
CUSTOM_FIELD_KEYS = ("ai_grade", "ai_score", "ai_grade_reason", "ai_assigned_closer", "ai_next_action")
GRADE_TAGS = {"A": "ai-grade-a", "B": "ai-grade-b", "C": "ai-grade-c", "D": "ai-grade-d", "Review": "ai-grade-review"}


class GHLError(Exception):
    def __init__(self, status: int, body: str, path: str):
        super().__init__(f"{status} {path}: {body[:300]}")
        self.status = status


class MockGHL:
    mode = "mock"

    def call(self, operation: str, target: str | None, payload: dict) -> dict:
        return {"status": "mocked", "detail": "Recorded only: GHL adapter is in mock mode, nothing left this machine."}

    def health(self) -> dict:
        return {"ok": True, "detail": "Mock mode: no token found (GHL_TOKEN_FILE / ~/.ghl/test.token) or GHL_MODE=mock."}


class LiveGHL:
    mode = "live"

    def __init__(self, token: str, location_id: str):
        self._token = token
        self.location_id = location_id
        self._lock = threading.Lock()
        self._last = 0.0
        self._field_ids: dict[str, str] | None = None
        self._pipeline: dict | None = None
        self.last_error: str | None = None

    # -- plumbing: pacing (<= 8 req/s), 429 backoff via X-RateLimit headers (GHL sends no Retry-After), 5xx retry
    def request(self, method: str, path: str, body: dict | None = None, params: dict | None = None,
                version: str = VERSION, retries: int = 3) -> dict:
        for attempt in range(retries + 1):
            with self._lock:
                wait = 0.125 - (time.time() - self._last)
                if wait > 0:
                    time.sleep(wait)
                self._last = time.time()
            try:
                response = httpx.request(
                    method, BASE + path, json=body, params=params, timeout=20,
                    headers={"Authorization": f"Bearer {self._token}", "Version": version,
                             "Accept": "application/json", "User-Agent": "ai-sales-os/1.0"})
            except httpx.HTTPError as exc:
                if attempt < retries:
                    time.sleep(2 ** attempt)
                    continue
                raise GHLError(0, type(exc).__name__, path) from None
            if response.status_code == 429 and attempt < retries:
                if response.headers.get("X-RateLimit-Daily-Remaining") == "0":
                    raise GHLError(429, "daily API limit reached", path)
                time.sleep(10.5)
                continue
            if response.status_code >= 500 and attempt < retries:
                time.sleep(2 ** attempt)
                continue
            if response.status_code >= 400:
                raise GHLError(response.status_code, response.text, path)
            try:
                return response.json()
            except ValueError:
                return {}
        raise GHLError(0, "retries exhausted", path)

    def field_ids(self) -> dict[str, str]:
        if self._field_ids is None:
            data = self.request("GET", f"/locations/{self.location_id}/customFields")
            self._field_ids = {str(f.get("fieldKey", "")).split(".")[-1]: f["id"]
                               for f in data.get("customFields", []) if f.get("id")}
        return self._field_ids

    def pipeline(self) -> dict | None:
        if self._pipeline is None:
            mapping = config.ghl_mapping()
            data = self.request("GET", "/opportunities/pipelines", params={"locationId": self.location_id})
            wanted = mapping.get("pipeline_id")
            for p in data.get("pipelines", []):
                if p.get("id") == wanted or (not wanted and p.get("name") == PIPELINE_NAME):
                    self._pipeline = p
        return self._pipeline

    def call(self, operation: str, target: str | None, payload: dict) -> dict:
        mapping = config.ghl_mapping()
        if operation == "contact.update_fields":
            ids = self.field_ids()
            fields = [({"id": ids[k]} if k in ids else {"key": k}) | {"field_value": v}
                      for k, v in payload["custom_fields"].items()]
            self.request("PUT", f"/contacts/{target}", {"customFields": fields})
            missing = [k for k in payload["custom_fields"] if k not in ids]
            return {"status": "ok", "detail": f"{len(fields)} custom fields written"
                    + (f"; no field id found for {missing}, sent by key" if missing else "")}
        if operation == "contact.set_tags":
            stale = [t for t in GRADE_TAGS.values() if t not in payload["tags"]]
            try:
                self.request("DELETE", f"/contacts/{target}/tags", {"tags": stale})
            except GHLError:
                pass  # nothing to remove
            self.request("POST", f"/contacts/{target}/tags", {"tags": payload["tags"]})
            return {"status": "ok", "detail": f"tags {payload['tags']}"}
        if operation == "contact.assign_user":
            user_id = (mapping.get("closers", {}).get(payload["closer_key"]) or {}).get("user_id")
            if not user_id:
                return {"status": "skipped", "detail": f"No GHL user mapped for closer {payload['closer_key']} "
                                                       "(config/ghl_mapping.json)."}
            self.request("PUT", f"/contacts/{target}", {"assignedTo": user_id})
            return {"status": "ok", "detail": "assigned user set"}
        if operation == "opportunity.upsert":
            pipeline = self.pipeline()
            if not pipeline:
                return {"status": "skipped", "detail": f"Pipeline “{PIPELINE_NAME}” not found in this location."}
            stages = pipeline.get("stages") or []
            stage_id = (mapping.get("stage_ids") or {}).get(payload.get("grade", "")) or (stages[0]["id"] if stages else None)
            body = {"pipelineId": pipeline["id"], "locationId": self.location_id, "contactId": target,
                    "name": payload["name"], "status": payload.get("status", "open")}
            if stage_id:
                body["pipelineStageId"] = stage_id
            user_id = (mapping.get("closers", {}).get(payload.get("closer_key") or "") or {}).get("user_id")
            if user_id:
                body["assignedTo"] = user_id
            data = self.request("POST", "/opportunities/upsert", body)
            return {"status": "ok", "detail": f"opportunity {((data.get('opportunity') or {}).get('id')) or 'upserted'}"}
        if operation == "appointment.create":
            closer = mapping.get("closers", {}).get(payload["closer_key"]) or {}
            calendar_id = closer.get("calendar_id") or mapping.get("calendar_id") or os.environ.get("GHL_CALENDAR_ID")
            if not calendar_id:
                return {"status": "skipped", "detail": "No GHL calendar mapped (config/ghl_mapping.json or GHL_CALENDAR_ID)."}
            # Never sets ignoreFreeSlotValidation: GHL's own free-slot check stays on. toNotify=false: no message to the contact.
            # GHL's calendar is the source of truth for availability: if our chosen start is not one of GHL's free
            # slots, take the first GHL free slot at or after it (same calendar, next 7 days) and say so.
            start_s, end_s, moved = payload["start"], payload["end"], ""
            try:
                from datetime import datetime, timedelta, timezone
                want = datetime.fromisoformat(start_s.replace("Z", "+00:00"))
                t0 = int(want.timestamp() * 1000)
                fs = self.request("GET", f"/calendars/{calendar_id}/free-slots",
                                  params={"startDate": t0, "endDate": t0 + 7 * 86400000, "timezone": "UTC"}, version="2021-04-15")
                slots = sorted(datetime.fromisoformat(s) for d, v in fs.items() if isinstance(v, dict) for s in v.get("slots", []))
                slots = [s for s in slots if s >= want]
                if slots:
                    first = slots[0]
                    if first != want:
                        cal = (self.request("GET", f"/calendars/{calendar_id}", version="2021-04-15") or {}).get("calendar") or {}
                        dur = int(cal.get("slotDuration") or 30)
                        start_s = first.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
                        end_s = (first + timedelta(minutes=dur)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
                        moved = f" (moved to GHL's first free slot {start_s}; the OS had chosen {payload['start']})"
            except Exception as exc:  # keep the original time; GHL will still validate it
                moved = f" (free-slot lookup failed: {exc})"
            body = {"calendarId": calendar_id, "locationId": self.location_id, "contactId": target,
                    "startTime": start_s, "endTime": end_s, "title": payload["title"],
                    "appointmentStatus": "confirmed", "toNotify": False}
            if closer.get("user_id"):
                body["assignedUserId"] = closer["user_id"]
            data = self.request("POST", "/calendars/events/appointments", body, version="2021-04-15")
            return {"status": "ok", "detail": f"appointment {data.get('id', 'created')}{moved}"}
        if operation == "message.send":
            if os.environ.get("ALLOW_LIVE_SEND") != "1":
                return {"status": "skipped", "detail": "Live sending is off (ALLOW_LIVE_SEND is not 1). Nothing was sent."}
            self.request("POST", "/conversations/messages", {"type": payload.get("channel", "SMS"), "contactId": target,
                                                             "message": payload["body"]}, version="2021-04-15")
            return {"status": "ok", "detail": "message sent"}
        return {"status": "skipped", "detail": f"Unknown operation {operation}"}

    def health(self) -> dict:
        try:
            self.request("GET", f"/locations/{self.location_id}", retries=0)
            return {"ok": True, "detail": "Token accepted by GHL for the configured location."}
        except GHLError as exc:
            return {"ok": False, "detail": f"GHL returned HTTP {exc.status} for the location lookup."}


_live: LiveGHL | None = None
_mock = MockGHL()


def get(force_mock: bool = False):
    global _live
    if force_mock or config.ghl_mode() != "live":
        return _mock
    if _live is None:
        _live = LiveGHL(config.ghl_token(), config.ghl_location_id())
    return _live


def write(conn: sqlite3.Connection, *, operation: str, target: str | None, payload: dict, idempotency_key: str,
          force_mock: bool = False) -> dict:
    """Perform one idempotent write to GHL and log it. Seeded/demo records always pass force_mock=True."""
    done = db.one(conn, "SELECT * FROM ghl_writes WHERE idempotency_key=?", (idempotency_key,))
    if done and done["status"] in ("ok", "mocked", "skipped"):
        return {"status": done["status"], "detail": done["detail"], "repeat": True}
    adapter = get(force_mock)
    try:
        result = adapter.call(operation, target, payload)
    except GHLError as exc:
        result = {"status": "error", "detail": str(exc)[:300]}
    except Exception as exc:  # noqa: BLE001 - a failed write-back must not break event processing
        result = {"status": "error", "detail": type(exc).__name__}
    with db.tx(conn):
        conn.execute(
            "INSERT INTO ghl_writes(idempotency_key, at, mode, operation, target, payload, status, detail) VALUES(?,?,?,?,?,?,?,?)"
            " ON CONFLICT(idempotency_key) DO UPDATE SET at=excluded.at, status=excluded.status, detail=excluded.detail",
            (idempotency_key, clock.now_iso(), adapter.mode, operation, target, db.j(payload), result["status"],
             result.get("detail")))
    return result


def contact_answers(contact_id: str) -> dict:
    """Live mode only: read a contact's custom fields from GHL as {field name: value} (used when a workflow
    webhook arrives without the application answers in its body)."""
    client = get()
    if getattr(client, "mode", "mock") != "live":
        return {}
    c = (client.request("GET", f"/contacts/{contact_id}") or {}).get("contact") or {}
    names = {f.get("id"): f.get("name") for f in (client.request("GET", f"/locations/{client.location_id}/customFields") or {}).get("customFields", [])}
    out = {}
    for cf in c.get("customFields", []) or []:
        name = names.get(cf.get("id"))
        if name:
            out[name] = cf.get("value")
    return out
