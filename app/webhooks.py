"""Inbound webhooks.

POST /webhooks/ghl            GHL app webhooks (Ed25519 X-GHL-Signature) or our own event envelope (X-OS-Secret).
POST /webhooks/ghl/workflow   GHL workflow "Webhook" action, per ghl-setup/WEBHOOK-CONTRACT.md.

Both store the raw body in the append-only event log, dedupe on an idempotency key and never crash on
unknown shapes. The shared secret is never stored or logged: it is stripped before anything is persisted.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from urllib.parse import parse_qsl

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import JSONResponse

from . import clock, config, db, events, writeback
from .modules import allocation, dialer

router = APIRouter()
OS_EVENTS = ("application_submitted", "appointment_status", "opportunity_status", "payment_received",
             "inbound_message", "call_disposition", "setter_enqueue")
SECRET_KEYS = ("os_secret", "x-os-secret", "x_os_secret")
MAX_BODY = 512 * 1024


# ---------------------------------------------------------------- helpers

def parse_body(raw: bytes, content_type: str = "") -> dict | None:
    """JSON object, or form-encoded as a fallback. None when the body cannot be read as either."""
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {"_value": data}
    except ValueError:
        pass
    if "=" in text and "form" in content_type.lower():
        return dict(parse_qsl(text, keep_blank_values=True))
    return None


def custom_data(body: dict) -> dict:
    data = body.get("customData")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            data = None
    return data if isinstance(data, dict) else {}


def pick(body: dict, *paths, default=None):
    """First non-empty value among dotted paths, looking in customData first, then the body. Never raises."""
    custom = custom_data(body)
    for source in (custom, body):
        for path in paths:
            node = source
            for part in path.split("."):
                node = node.get(part) if isinstance(node, dict) else None
                if node is None:
                    break
            if node not in (None, "", [], {}) and not isinstance(node, (dict, list)):
                return node
    return default


def extract_secret(body: dict | None) -> str | None:
    if not isinstance(body, dict):
        return None
    custom = custom_data(body)
    for source in (body, custom):
        for key in SECRET_KEYS:
            if source.get(key):
                return str(source[key])
    return None


def redact(body, secret: str | None):
    """Remove the shared secret from anything we are about to store."""
    if isinstance(body, dict):
        return {k: ("[redacted]" if str(k).lower() in SECRET_KEYS else redact(v, secret)) for k, v in body.items()}
    if isinstance(body, list):
        return [redact(v, secret) for v in body]
    if isinstance(body, str) and secret and secret in body:
        return body.replace(secret, "[redacted]")
    return body


def secret_ok(provided: str | None) -> bool:
    expected = config.webhook_secret()
    return bool(expected and provided) and hmac.compare_digest(str(provided).encode(), expected.encode())


def verify_ghl_signature(raw: bytes, signature: str) -> bool:
    """Ed25519 check of X-GHL-Signature over the raw body, with the public key from GHL_WEBHOOK_PUBLIC_KEY."""
    key_text = config.ghl_webhook_public_key()
    if not key_text:
        return False
    try:
        if "BEGIN" in key_text:
            key = load_pem_public_key(key_text.encode())
        else:
            key = Ed25519PublicKey.from_public_bytes(base64.b64decode(key_text))
        if not isinstance(key, Ed25519PublicKey):
            return False
        key.verify(base64.b64decode(signature), raw)
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


def _label() -> str:
    return "LIVE" if os.environ.get("GHL_ENV", "sandbox").lower() == "live" else "SANDBOX"


def contact_from(body: dict) -> dict:
    contact = body.get("contact") if isinstance(body.get("contact"), dict) else {}
    get = lambda *paths: pick(body, *paths) or next((contact.get(p) for p in paths if contact.get(p)), None)  # noqa: E731
    first, last = get("first_name", "firstName"), get("last_name", "lastName")
    name = get("full_name", "fullName", "contact_name", "name") or " ".join(p for p in (first, last) if p) or None
    dnd = pick(body, "dnd", "contact.dnd", default=False)
    return {"id": get("contact_id", "contactId", "contact.id"), "name": name, "email": get("email"),
            "phone": get("phone"), "timezone": get("timezone", "contact.timezone"),
            "source": get("contact_source", "source"), "dnd": str(dnd).lower() in ("true", "1", "yes"),
            "consent": str(pick(body, "os_consent", "consent", "call_consent", default="")).lower() in ("true", "1", "yes", "y")}


def flat_fields(body: dict) -> dict:
    """Top-level scalar fields plus customData: where GHL puts form answers and custom fields 'by name'."""
    fields = {k: v for k, v in body.items() if isinstance(v, (str, int, float)) and not isinstance(v, bool)}
    fields.update({k: v for k, v in custom_data(body).items() if isinstance(v, (str, int, float))})
    for key in SECRET_KEYS + ("os_event", "os_wf"):
        fields.pop(key, None)
    return fields


def workflow_idempotency_key(os_event: str, body: dict) -> tuple[str, dict]:
    """os_event + contact id + most specific object id + status + trigger timestamp (WEBHOOK-CONTRACT.md).
    Where GHL gives no object id, a hash of the distinguishing content stands in so different messages or
    re-applications are not collapsed into one."""
    contact_id = contact_from(body).get("id") or pick(body, "email", "phone") or ""
    object_id = pick(body, "appointment_id", "appointment.id", "calendar.appointmentId", "opportunity_id",
                     "opportunity.id", "transaction_id", "payment.transaction_id", "payment.id", "order.id", "invoice.id",
                     "message_id", "message.id", "submission_id", "submissionId")
    if not object_id and os_event == "opportunity_status":
        object_id = pick(body, "id")
    if not object_id and os_event == "inbound_message":
        object_id = "body:" + hashlib.sha256(str(pick(body, "message_body", "message.body", "body", default="")).encode()).hexdigest()[:16]
    if not object_id and os_event == "application_submitted":
        answers = {k: v for k, v in sorted(flat_fields(body).items())}
        object_id = "answers:" + hashlib.sha256(json.dumps(answers, sort_keys=True, default=str).encode()).hexdigest()[:16]
    status = pick(body, "status", "appointment_status", "appointment.appointmentStatus", "appointment.status",
                  "calendar.appoinmentStatus", "calendar.appointmentStatus", "calendar.status", "opportunity.status",
                  "payment.status", "payment.payment_status", "order.status", "disposition", default="")
    trigger_ts = pick(body, "os_ts", "trigger_ts", "timestamp", "triggerData.timestamp", "triggerData.dateAdded",
                      "triggerData.date", default="")
    parts = {"os_event": os_event, "contact_id": str(contact_id), "object_id": str(object_id or ""),
             "status": str(status).lower(), "trigger_ts": str(trigger_ts)}
    return "wf:" + events.hash_key(*parts.values()), parts


# ---------------------------------------------------------------- workflow events -> internal events

def process_workflow_event(event_id: str) -> None:
    """Route one stored workflow event to its module. Runs after the HTTP response has been sent."""
    with db.session() as conn:
        event = events.get(conn, event_id)
        if not event:
            return
        outcome = events.process(conn, event)
        if outcome["status"] == "processed" and event["type"] == "workflow.application_submitted":
            # Write-back happens outside the DB transaction: it may call the GHL API.
            result = (outcome.get("result") or {})
            full = result.get("_full")
            if full:
                writes = writeback.application_result(conn, full, key=f"wb:{event_id}")
                summary = {k: v for k, v in result.items() if k != "_full"}
                summary["ghl_writes"] = [{"operation": w["operation"], "status": w["status"]} for w in writes]
                with db.tx(conn):
                    conn.execute("UPDATE event_processing SET result=? WHERE event_id=?", (db.j(summary), event_id))


def _relay(conn, event: dict, type: str, payload: dict, at: str | None = None) -> dict:
    """Append the normalised internal event (the one the projections and replay understand) and apply it."""
    inner, is_new, outcome = events.record(
        conn, source="ghl.workflow", type=type, payload=payload, idempotency_key=f"from:{event['event_id']}",
        occurred_at=at or event["occurred_at"], label=event["data_label"])
    if outcome and outcome["status"] == "failed":
        raise ValueError(outcome["error"])
    return {"internal_event": inner["event_id"], "type": type, **((outcome or {}).get("result") or {})}


def _occurred(body: dict, event: dict) -> str:
    stamp = clock.parse_loose(pick(body, "os_ts", "trigger_ts", "timestamp", "triggerData.timestamp", "triggerData.dateAdded"))
    return clock.iso(stamp) if stamp else event["occurred_at"]


ANSWER_ALIASES = {
    "business_type": "business_type", "monthly_revenue": "monthly_revenue", "budget": "budget", "budget_to_invest": "budget",
    "urgency": "timeline", "timeline": "timeline", "how_soon_do_you_want_to_start": "timeline",
    "decision_maker": "decision_maker", "are_you_the_decision_maker": "decision_maker",
    "problem": "problem", "main_problem": "problem", "desired_outcome": "goal", "goal": "goal",
    "previous_experience": "previous_experience",
}


def _norm_key(k: str) -> str:
    k = "".join(ch if ch.isalnum() else "_" for ch in str(k).strip().lower()).strip("_")
    while "__" in k:
        k = k.replace("__", "_")
    return k[4:] if k.startswith("app_") else k


def application_answers(body: dict, contact: dict) -> dict:
    """Form answers arrive under the GHL custom-field names (app_business_type, ...) or the form labels
    ("Monthly revenue", "How soon do you want to start?"). Map both to the grader's keys. In live mode, when the
    payload carries fewer than 3 answers, read the contact's app_* custom fields from GHL instead."""
    raw = flat_fields(body)
    answers = dict(raw)
    for k, v in raw.items():
        target = ANSWER_ALIASES.get(_norm_key(k))
        if target and v not in (None, ""):
            answers[target] = v
    found = sum(1 for k in ("business_type", "monthly_revenue", "budget", "timeline", "decision_maker") if answers.get(k) not in (None, ""))
    if found < 3 and contact.get("id") and config.ghl_mode() == "live":
        try:
            from .adapters import ghl as ghl_adapter
            extra = ghl_adapter.contact_answers(contact["id"])
            for k, v in (extra or {}).items():
                target = ANSWER_ALIASES.get(_norm_key(k))
                if target and v not in (None, "") and answers.get(target) in (None, ""):
                    answers[target] = v
        except Exception as e:  # never fail the webhook because the read-back failed
            answers["_ghl_readback_error"] = str(e)[:200]
    return answers


@events.handler("workflow.application_submitted")
def wf_application(conn, event: dict) -> dict:
    body = event["payload"]["body"]
    contact = contact_from(body)
    if not (contact.get("id") or contact.get("email") or contact.get("phone")):
        raise ValueError("application_submitted without a contact id, email or phone")
    result = allocation.submit_application(conn, contact=contact, answers=application_answers(body, contact),
                                           source=str(pick(body, "os_wf", "workflow.name", default="GHL workflow")),
                                           label=event["data_label"])
    appt = result["appointment"]
    return {"application_id": result["application_id"], "grade": result["grading"]["grade"], "score": result["grading"]["score"],
            "next_action": result["grading"]["next_action"], "missing": result["grading"]["missing"],
            "closer": result["closer"]["name"] if result["closer"] else None,
            "outcome": result["decision"]["outcome"] if result["decision"] else None,
            "slot": appt["start_utc"] if appt else None, "appointment_id": appt["ext_id"] if appt else None,
            "elapsed_ms": result["elapsed_ms"], "_full": result}


@events.handler("workflow.appointment_status")
def wf_appointment(conn, event: dict) -> dict:
    body = event["payload"]["body"]
    contact = contact_from(body)
    appointment_id = pick(body, "appointment_id", "appointment.id", "calendar.appointmentId", "calendar.id")
    status = pick(body, "status", "appointment_status", "appointment.appointmentStatus", "appointment.status",
                  "calendar.appoinmentStatus", "calendar.appointmentStatus", "calendar.status")
    start = pick(body, "start_time", "appointment.startTime", "calendar.startTime", "appointment.start_time")
    closer = pick(body, "closer", "assigned_user", "appointment.assignedUserId", "calendar.assignedUserId", "user.id", "assigned_to")
    if not appointment_id:
        if not contact.get("id"):
            raise ValueError("appointment_status without an appointment id or contact id")
        appointment_id = f"ghl:{contact['id']}:{start or 'unknown'}"
    at = _occurred(body, event)
    payload = {"appointment_id": str(appointment_id), "contact_id": contact.get("id"), "contact": contact, "status": status,
               "start": start, "closer": closer, "set_by": "ghl"}
    if str(status or "").strip().lower() in ("booked", "new", "created", ""):
        payload["status"] = "booked"
        return _relay(conn, event, "appointment.booked", payload, at)
    return _relay(conn, event, "appointment.status", payload, at)


@events.handler("workflow.opportunity_status")
def wf_opportunity(conn, event: dict) -> dict:
    body = event["payload"]["body"]
    contact = contact_from(body)
    return _relay(conn, event, "opportunity.status", {
        "opportunity_id": pick(body, "opportunity_id", "opportunity.id", "id"), "contact_id": contact.get("id"), "contact": contact,
        "status": pick(body, "status", "opportunity.status", default="open"),
        "monetary_value": pick(body, "monetary_value", "opportunity.monetaryValue", "opportunity.monetary_value", "lead_value",
                               "opportunity.lead_value", default=0),
        "closer": pick(body, "closer", "opportunity.assignedTo", "assigned_to", "user.id")}, _occurred(body, event))


@events.handler("workflow.payment_received")
def wf_payment(conn, event: dict) -> dict:
    body = event["payload"]["body"]
    contact = contact_from(body)
    refund_status = str(pick(body, "refund_status", "payment.refund_status", "order.refund_status", default="")).lower()
    status = str(pick(body, "payment_status", "status", "payment.status", "payment.payment_status", "order.status",
                      "invoice.status", default="succeeded")).lower()
    if refund_status in ("refunded", "partially_refunded", "full", "partial", "true"):
        status = "refunded"
    return _relay(conn, event, "payment.received", {
        "transaction_id": pick(body, "transaction_id", "payment.transaction_id", "payment.id", "order.transaction_id",
                               "order.id", "invoice.id"),
        "contact_id": contact.get("id"), "contact": contact,
        "amount": pick(body, "amount", "payment.amount", "payment.total_amount", "order.amount", "order.total",
                       "invoice.amount_paid", "invoice.total"),
        "currency": pick(body, "currency", "payment.currency", "order.currency", "invoice.currency"),
        "status": status, "kind": pick(body, "kind", "payment_kind", default="payment"),
        "refund_of": pick(body, "refund_of"), "refund_amount": pick(body, "refund_amount", "payment.refund_amount"),
        "at": pick(body, "paid_at", "payment.created_at", "payment.date", "order.created_at")}, _occurred(body, event))


@events.handler("workflow.inbound_message")
def wf_message(conn, event: dict) -> dict:
    body = event["payload"]["body"]
    contact = contact_from(body)
    text = pick(body, "message_body", "message.body", "body")
    if not text:
        raise ValueError("inbound_message without a message body")
    return _relay(conn, event, "message.received", {
        "message_id": pick(body, "message_id", "message.id"), "conversation_id": pick(body, "conversation_id", "message.conversationId"),
        "contact_id": contact.get("id"), "contact": contact, "direction": pick(body, "direction", "message.direction", default="inbound"),
        "body": str(text), "channel": str(pick(body, "channel", "message.type", default="SMS")),
        "closer": pick(body, "closer", "assigned_to", "user.id"), "at": pick(body, "message.dateAdded", "message_at")},
        _occurred(body, event))


@events.handler("workflow.call_disposition")
def wf_disposition(conn, event: dict) -> dict:
    body = event["payload"]["body"]
    contact = contact_from(body)
    fields = {k.strip().lower().replace(" ", "_").replace("-", "_"): v for k, v in flat_fields(body).items()}
    disposition = fields.get("disposition") or fields.get("call_disposition") or fields.get("call_outcome")
    if not disposition:
        raise ValueError("call_disposition without a disposition")
    return _relay(conn, event, "call.disposition", {
        "appointment_id": pick(body, "appointment_id", "appointment.id", "calendar.appointmentId"),
        "contact_id": contact.get("id"), "contact": contact, "disposition": str(disposition),
        "cash_collected_on_call": fields.get("cash_collected_on_call") or fields.get("cash_collected"),
        "offer": fields.get("offer"), "notes": fields.get("notes"),
        "closer": pick(body, "closer", "user.id", "assigned_to", "appointment.assignedUserId")}, _occurred(body, event))


@events.handler("workflow.setter_enqueue")
def wf_setter(conn, event: dict) -> dict:
    body = event["payload"]["body"]
    contact = contact_from(body)
    contact["profile"] = {k: v for k, v in flat_fields(body).items()
                          if k in ("business_type", "monthly_revenue", "budget", "timeline", "decision_maker", "problem", "goal")}
    return dialer.enqueue_contact(conn, contact, event["data_label"])


# ---------------------------------------------------------------- endpoints

@router.post("/webhooks/ghl/workflow")
async def ghl_workflow_webhook(request: Request, background: BackgroundTasks):
    raw = await request.body()
    if len(raw) > MAX_BODY:
        return JSONResponse({"ok": False, "error": "body too large"}, status_code=413)
    body = parse_body(raw, request.headers.get("content-type", ""))
    # Header wins when both are present.
    provided = request.headers.get("x-os-secret") or extract_secret(body)
    if not secret_ok(provided):
        return JSONResponse({"ok": False, "error": "unauthorised"}, status_code=401)
    secret = config.webhook_secret()
    if body is None:
        key = "wf:unparseable:" + hashlib.sha256(raw).hexdigest()[:32]
        with db.session() as conn:
            event, _ = events.append(conn, source="ghl.workflow", type="workflow.unparseable", payload={},
                                     idempotency_key=key, raw_body=redact(raw.decode("utf-8", errors="replace"), secret)[:20000],
                                     label=_label(), endpoint="/webhooks/ghl/workflow", auth="x-os-secret")
        return {"ok": False, "event_id": event["event_id"], "error": "body is not JSON; stored, not processed"}
    clean = redact(body, secret)
    os_event = str(pick(clean, "os_event", default="")).strip().lower()
    known = os_event in OS_EVENTS
    key, parts = workflow_idempotency_key(os_event or "unknown", clean)
    with db.session() as conn:
        event, is_new = events.append(
            conn, source="ghl.workflow", type=f"workflow.{os_event}" if known else "workflow.unknown",
            payload={"os_event": os_event, "os_wf": pick(clean, "os_wf", "workflow.name"), "idempotency_parts": parts,
                     "body": clean},
            idempotency_key=key, raw_body=json.dumps(clean, default=str)[:60000], label=_label(),
            endpoint="/webhooks/ghl/workflow", auth="x-os-secret" if request.headers.get("x-os-secret") else "os_secret field")
    response = {"ok": True, "event_id": event["event_id"], "duplicate": not is_new}
    if not known:
        response["ignored"] = f"unknown os_event {os_event!r}; stored only"
    elif is_new:
        background.add_task(process_workflow_event, event["event_id"])
    return response


GHL_TYPE_MAP = {"AppointmentCreate": "appointment.booked", "AppointmentUpdate": "appointment.status",
                "OpportunityCreate": "opportunity.status", "OpportunityUpdate": "opportunity.status",
                "OpportunityStatusUpdate": "opportunity.status", "OpportunityMonetaryValueUpdate": "opportunity.status",
                "InboundMessage": "message.received", "OutboundMessage": "message.received"}


def normalise_app_webhook(body: dict) -> tuple[str, dict]:
    """Map a GHL app webhook (or our own {type, payload} envelope) onto an internal event type and payload."""
    kind = str(body.get("type") or "")
    if kind in events.HANDLERS and not kind.startswith("workflow.") and isinstance(body.get("payload"), dict):
        return kind, body["payload"]
    internal = GHL_TYPE_MAP.get(kind)
    if not internal:
        return f"ghl.{kind or 'unknown'}", body
    appt = body.get("appointment") if isinstance(body.get("appointment"), dict) else body
    if internal in ("appointment.booked", "appointment.status"):
        status = appt.get("appointmentStatus") or appt.get("status")
        payload = {"appointment_id": appt.get("id"), "contact_id": appt.get("contactId"), "status": status,
                   "start": appt.get("startTime"), "closer": appt.get("assignedUserId"), "set_by": "ghl"}
        if internal == "appointment.status" and str(status or "").lower() in ("new", "booked", ""):
            payload["status"] = "booked"
        return internal, payload
    if internal == "opportunity.status":
        return internal, {"opportunity_id": body.get("id"), "contact_id": body.get("contactId"), "status": body.get("status"),
                          "monetary_value": body.get("monetaryValue"), "closer": body.get("assignedTo")}
    return internal, {"message_id": body.get("messageId"), "conversation_id": body.get("conversationId"),
                      "contact_id": body.get("contactId"), "body": body.get("body"), "channel": body.get("messageType"),
                      "direction": "inbound" if kind == "InboundMessage" else "outbound", "closer": body.get("userId"),
                      "at": body.get("dateAdded")}


@router.post("/webhooks/ghl")
async def ghl_webhook(request: Request):
    raw = await request.body()
    if len(raw) > MAX_BODY:
        return JSONResponse({"ok": False, "error": "body too large"}, status_code=413)
    signature = request.headers.get("x-ghl-signature")
    if signature:
        # A signed delivery must verify. It never falls back to the shared secret.
        if not verify_ghl_signature(raw, signature):
            return JSONResponse({"ok": False, "error": "invalid signature"}, status_code=401)
        auth = "ed25519"
    elif secret_ok(request.headers.get("x-os-secret")):
        auth = "x-os-secret"
    else:
        return JSONResponse({"ok": False, "error": "unauthorised"}, status_code=401)
    body = parse_body(raw, request.headers.get("content-type", ""))
    if body is None:
        return JSONResponse({"ok": False, "error": "body is not JSON"}, status_code=400)
    body = redact(body, config.webhook_secret())
    dedup = body.get("webhookId") or request.headers.get("x-idempotency-key") or body.get("idempotency_key") or body.get("event_id")
    key = f"webhook:{dedup}" if dedup else "webhook:sha:" + hashlib.sha256(raw).hexdigest()[:32]
    kind, payload = normalise_app_webhook(body)
    occurred = clock.parse_loose(body.get("occurred_at") or body.get("timestamp") or body.get("dateAdded"))
    with db.session() as conn:
        event, is_new, outcome = events.record(
            conn, source="ghl.webhook", type=kind, payload=payload, idempotency_key=key,
            occurred_at=clock.iso(occurred) if occurred else None, raw_body=json.dumps(body, default=str)[:60000],
            label=_label(), endpoint="/webhooks/ghl", auth=auth)
    return {"ok": True, "event_id": event["event_id"], "duplicate": not is_new, "type": kind,
            "status": outcome["status"] if outcome else "duplicate ignored",
            "result": outcome.get("result") if outcome else None, "error": outcome.get("error") if outcome else None}
