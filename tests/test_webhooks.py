"""Webhook receivers: authentication, dedupe, secret redaction and one realistic payload per os_event
(ghl-setup/WEBHOOK-CONTRACT.md). Payloads follow the shape of GHL's standard workflow Webhook action."""
import base64
import json

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app import db
from app.modules import revenue

SECRET = "test-secret-123"
URL = "/webhooks/ghl/workflow"
HEADERS = {"X-OS-Secret": SECRET}


def standard(os_event, wf, contact_id="ghl_contact_9f3", **extra):
    """GHL's standard payload: contact fields at the top level, location/workflow objects, customData last."""
    body = {
        "contact_id": contact_id, "first_name": "Dana", "last_name": "Whitfield", "full_name": "Dana Whitfield",
        "email": f"{contact_id}@example.com", "phone": "+12125550142", "tags": "application,webinar", "country": "US",
        "date_created": "2026-11-28T15:02:11.000Z", "contact_source": "Webinar funnel", "contact_type": "lead",
        "location": {"name": "AI Sales OS Test", "id": "loc_test_123", "city": "Austin", "country": "US"},
        "workflow": {"id": "wf_abc", "name": wf}, "triggerData": {},
        "customData": {"os_event": os_event, "os_wf": wf},
    }
    for key, value in extra.items():
        if key == "customData":
            body["customData"].update(value)
        else:
            body[key] = value
    return body


def post(client, body, headers=HEADERS):
    return client.post(URL, json=body, headers=headers)


def processing(conn, event_id):
    row = db.one(conn, "SELECT e.type, e.data_label, p.status, p.error, p.result FROM events e LEFT JOIN event_processing p ON p.event_id=e.event_id WHERE e.event_id=?", (event_id,))
    row["result"] = json.loads(row["result"]) if row["result"] else None
    return row


# ---------------------------------------------------------------- authentication and safety

def test_rejects_missing_or_wrong_secret(client, seeded):
    body = standard("application_submitted", "OS - Application Submitted")
    before = db.scalar(seeded, "SELECT COUNT(*) FROM events")
    assert post(client, body, headers={}).status_code == 401
    assert post(client, body, headers={"X-OS-Secret": "wrong"}).status_code == 401
    assert post(client, {**body, "os_secret": "wrong"}, headers={}).status_code == 401
    assert db.scalar(seeded, "SELECT COUNT(*) FROM events") == before


def test_accepts_secret_in_body_or_custom_data_and_header_wins(client, seeded):
    a = standard("setter_enqueue", "OS - Setter Enqueue", contact_id="auth_a")
    assert post(client, {**a, "os_secret": SECRET}, headers={}).status_code == 200
    b = standard("setter_enqueue", "OS - Setter Enqueue", contact_id="auth_b", customData={"os_secret": SECRET})
    assert post(client, b, headers={}).status_code == 200
    c = standard("setter_enqueue", "OS - Setter Enqueue", contact_id="auth_c", customData={"os_secret": SECRET})
    assert post(client, c, headers={"X-OS-Secret": "wrong"}).status_code == 401          # a wrong header is not rescued by the body
    d = standard("setter_enqueue", "OS - Setter Enqueue", contact_id="auth_d", customData={"os_secret": "wrong"})
    assert post(client, d, headers=HEADERS).status_code == 200                           # a right header wins over a wrong body


def test_fails_closed_when_no_secret_is_configured(client, monkeypatch):
    monkeypatch.delenv("OS_WEBHOOK_SECRET")
    monkeypatch.setenv("OS_WEBHOOK_SECRET_FILE", "/nonexistent/secret")
    assert post(client, standard("setter_enqueue", "x")).status_code == 401
    assert post(client, {**standard("setter_enqueue", "x"), "os_secret": ""}, headers={}).status_code == 401


def test_the_secret_is_never_stored_or_shown(client, seeded):
    body = standard("application_submitted", "OS - Application Submitted", contact_id="secret_check", os_secret=SECRET,
                    customData={"os_secret": SECRET}, **{"Business Type": "Coaching"})
    event_id = post(client, body, headers={}).json()["event_id"]
    for table, columns in (("events", ("payload", "raw_body", "idempotency_key")), ("event_processing", ("result", "error")),
                           ("deliveries", ("note", "auth", "idempotency_key")), ("applications", ("answers", "grading"))):
        for column in columns:
            assert db.scalar(seeded, f"SELECT COUNT(*) FROM {table} WHERE {column} LIKE ?", (f"%{SECRET}%",)) == 0, (table, column)
    assert SECRET not in client.get(f"/events/{event_id}").text and SECRET not in client.get("/integrations").text
    assert "[redacted]" in db.one(seeded, "SELECT raw_body FROM events WHERE event_id=?", (event_id,))["raw_body"]


def test_unknown_shapes_never_crash_and_are_stored(client, seeded):
    unknown = post(client, standard("something_new", "OS - Future"))
    assert unknown.status_code == 200 and unknown.json()["ok"] is True and "unknown os_event" in unknown.json()["ignored"]
    missing = post(client, {"contact_id": "x", "weird": [1, {"a": None}]})
    assert missing.status_code == 200 and "ignored" in missing.json()
    garbage = client.post(URL, content=b"\xff\xfe not json {{{", headers={**HEADERS, "content-type": "application/json"})
    assert garbage.status_code == 200 and garbage.json()["ok"] is False and garbage.json()["event_id"]
    nested = post(client, {"customData": "not-an-object", "contact": "also-not-an-object", "os_event": "appointment_status"})
    assert nested.status_code == 200
    failed = processing(seeded, nested.json()["event_id"])
    assert failed["status"] == "failed" and "appointment id" in failed["error"]              # visible on Integrations, not silent
    form = client.post(URL, content=f"os_event=setter_enqueue&contact_id=form_1&phone=%2B12125550177&os_secret={SECRET}",
                       headers={"content-type": "application/x-www-form-urlencoded"})
    assert form.status_code == 200 and form.json()["ok"] is True
    assert client.get("/integrations").status_code == 200


def test_same_event_is_never_processed_twice(client, seeded):
    body = standard("payment_received", "OS - Payment Received", contact_id="dedupe_1",
                    payment={"transaction_id": "txn_live_777", "amount": 1500, "currency": "USD", "status": "succeeded"})
    first, second = post(client, body).json(), post(client, body).json()
    assert first["duplicate"] is False and second["duplicate"] is True and first["event_id"] == second["event_id"]
    assert db.scalar(seeded, "SELECT COUNT(*) FROM payments WHERE transaction_id='txn_live_777'") == 1
    assert db.scalar(seeded, "SELECT COUNT(*) FROM events WHERE type='workflow.payment_received'") == 1
    # GHL retry with a different trigger timestamp is a new delivery, but the transaction id still dedupes the cash.
    retry = post(client, {**body, "customData": {**body["customData"], "os_ts": "2026-11-30T14:05:00Z"}}).json()
    assert retry["duplicate"] is False
    assert db.scalar(seeded, "SELECT COUNT(*) FROM payments WHERE transaction_id='txn_live_777'") == 1


# ---------------------------------------------------------------- one test per os_event

def test_application_submitted_grades_allocates_books_and_writes_back(client, seeded):
    body = standard("application_submitted", "OS - Application Submitted", contact_id="ghl_app_1", **{
        "Business Type": "Coaching", "Monthly Revenue": "$45k", "Budget": "$10,000", "Timeline": "ASAP",
        "Decision Maker": "Yes", "Biggest Challenge": "Stuck at 45k a month and losing deals on calls, need it fixed now",
        "Goal": "Reach 80k a month this quarter"})
    response = post(client, body)
    assert response.status_code == 200 and response.json()["ok"] is True
    result = processing(seeded, response.json()["event_id"])
    assert result["status"] == "processed" and result["data_label"] == "SANDBOX"
    assert result["result"]["grade"] == "A" and result["result"]["outcome"] == "booked" and result["result"]["slot"]
    lead = db.one(seeded, "SELECT * FROM leads WHERE ext_id='ghl_app_1'")
    assert lead["name"] == "Dana Whitfield" and lead["assigned_closer_id"]
    appointment = db.one(seeded, "SELECT * FROM appointments WHERE lead_id=?", (lead["id"],))
    assert appointment["status"] == "booked"
    writes = {w["operation"]: w for w in db.rows(seeded, "SELECT * FROM ghl_writes WHERE target='ghl_app_1'")}
    assert set(writes) == {"contact.update_fields", "contact.set_tags", "contact.assign_user", "opportunity.upsert", "appointment.create"}
    fields = json.loads(writes["contact.update_fields"]["payload"])["custom_fields"]
    assert set(fields) == {"ai_grade", "ai_score", "ai_grade_reason", "ai_assigned_closer", "ai_next_action"} and fields["ai_grade"] == "A"
    assert json.loads(writes["contact.set_tags"]["payload"])["tags"] == ["ai-grade-a"]
    assert all(w["mode"] == "mock" and w["status"] == "mocked" for w in writes.values())     # tests never reach a real account
    assert [w["status"] for w in result["result"]["ghl_writes"]] == ["mocked"] * 5


def test_application_with_missing_answers_is_held_for_review_and_tagged(client, seeded):
    response = post(client, standard("application_submitted", "OS - Application Submitted", contact_id="ghl_app_2", **{"Business Type": "Consulting"}))
    result = processing(seeded, response.json()["event_id"])
    assert result["result"]["grade"] == "Review" and result["result"]["outcome"] == "queued:human_review" and result["result"]["slot"] is None
    writes = {w["operation"]: json.loads(w["payload"]) for w in db.rows(seeded, "SELECT * FROM ghl_writes WHERE target='ghl_app_2'")}
    assert writes["contact.set_tags"]["tags"] == ["ai-grade-review"] and "appointment.create" not in writes


def test_appointment_status_events_feed_the_show_rate(client, seeded):
    before = revenue.snapshot(seeded)["org"]["show"]
    calendar = {"id": "cal_1", "calendarName": "Strategy Call", "appointmentId": "ghl_appt_55", "startTime": "2026-11-27T15:00:00Z",
                "endTime": "2026-11-27T15:45:00Z", "status": "booked", "appoinmentStatus": "confirmed"}
    booked = standard("appointment_status", "OS - Appointment Booked", contact_id="ghl_appt_contact", calendar={**calendar, "appoinmentStatus": "new"},
                      customData={"status": "booked", "os_ts": "2026-11-25T10:00:00Z"})
    showed = standard("appointment_status", "OS - Appointment Showed", contact_id="ghl_appt_contact", calendar={**calendar, "appoinmentStatus": "showed"},
                      customData={"status": "showed", "os_ts": "2026-11-27T15:50:00Z"})
    for body in (booked, showed, showed):                                              # the last one is a retry
        assert post(client, body).status_code == 200
    row = db.one(seeded, "SELECT * FROM appointments WHERE ext_id='ghl_appt_55'")
    assert (row["status"], row["start_utc"]) == ("showed", "2026-11-27T15:00:00Z")
    after = revenue.snapshot(seeded)["org"]["show"]
    assert (after["numerator"], after["denominator"]) == (before["numerator"] + 1, before["denominator"] + 1)
    noshow = standard("appointment_status", "OS - Appointment No-show", contact_id="ghl_appt_contact_2",
                      appointment={"id": "ghl_appt_56", "startTime": "2026-11-26T15:00:00Z", "appointmentStatus": "noshow"})
    post(client, noshow)
    final = revenue.snapshot(seeded)["org"]["show"]
    assert (final["numerator"], final["denominator"]) == (before["numerator"] + 1, before["denominator"] + 2)


def test_opportunity_status_is_closed_revenue_not_cash(client, seeded):
    before = revenue.snapshot(seeded)["org"]
    body = standard("opportunity_status", "OS - Opportunity Won", contact_id="ghl_opp_contact", opportunity_name="Dana - Growth Programme",
                    status="won", lead_value=8000, pipeline_name="AI Sales OS", id="ghl_opp_31",
                    opportunity={"id": "ghl_opp_31", "status": "won", "monetaryValue": 8000})
    result = processing(seeded, post(client, body).json()["event_id"])
    assert result["status"] == "processed" and result["result"]["status"] == "won"
    after = revenue.snapshot(seeded)["org"]
    assert after["closed_revenue"] == before["closed_revenue"] + 800000
    assert after["cash_net"] == before["cash_net"]                                     # won value is not cash
    lost = standard("opportunity_status", "OS - Opportunity Lost", contact_id="ghl_opp_contact", customData={"status": "lost", "os_ts": "2026-11-30T14:30:00Z"},
                    opportunity={"id": "ghl_opp_31", "status": "lost", "monetaryValue": 8000})
    post(client, lost)
    assert revenue.snapshot(seeded)["org"]["closed_revenue"] == before["closed_revenue"]


def test_payment_received_records_cash_once_and_handles_refund_status(client, seeded):
    before = revenue.snapshot(seeded)["org"]
    payment = {"transaction_id": "ghl_txn_900", "amount": "2,500.00", "currency": "usd", "status": "succeeded", "created_at": "2026-11-29T18:00:00Z"}
    paid = standard("payment_received", "OS - Payment Received", contact_id="ghl_pay_contact", payment=payment,
                    order={"id": "ord_1", "amount": 2500, "currency": "USD"})
    result = processing(seeded, post(client, paid).json()["event_id"])
    assert result["status"] == "processed"
    row = db.one(seeded, "SELECT * FROM payments WHERE transaction_id='ghl_txn_900'")
    assert (row["amount_cents"], row["currency"], row["status"]) == (250000, "USD", "succeeded")
    assert revenue.snapshot(seeded)["org"]["cash_gross"] == before["cash_gross"] + 250000
    refunded = standard("payment_received", "OS - Payment Refunded", contact_id="ghl_pay_contact",
                        payment={**payment, "status": "refunded", "refund_status": "refunded", "refund_amount": 1000})
    post(client, refunded)
    after = revenue.snapshot(seeded)["org"]
    assert after["cash_gross"] == before["cash_gross"] + 250000 and after["refunds"] == before["refunds"] + 100000
    failed = standard("payment_received", "OS - Payment Failed", contact_id="ghl_pay_contact",
                      payment={"transaction_id": "ghl_txn_901", "amount": 999, "status": "failed"})
    post(client, failed)
    assert revenue.snapshot(seeded)["org"]["cash_net"] == before["cash_net"] + 150000


def test_inbound_message_is_added_and_follow_up_detection_reruns(client, seeded):
    conv = db.one(seeded, "SELECT c.*, l.ext_id AS contact FROM conversations c JOIN leads l ON l.id=c.lead_id WHERE c.scenario='missed_follow_up'")
    evaluations = db.scalar(seeded, "SELECT COUNT(*) FROM evaluations WHERE conversation_id=?", (conv["id"],))
    body = standard("inbound_message", "OS - Inbound Message", contact_id=conv["contact"],
                    message={"type": "SMS", "body": "Sorry for the delay. It looks good but it's more expensive than I expected.", "id": "ghl_msg_41"})
    result = processing(seeded, post(client, body).json()["event_id"])
    assert result["status"] == "processed" and result["result"]["action"] == "message added"
    last = db.one(seeded, "SELECT * FROM messages WHERE conversation_id=? ORDER BY id DESC LIMIT 1", (conv["id"],))
    assert (last["direction"], last["ext_id"]) == ("inbound", "ghl_msg_41")
    assert db.scalar(seeded, "SELECT COUNT(*) FROM evaluations WHERE conversation_id=?", (conv["id"],)) == evaluations + 1
    assert result["result"]["state"] in ("awaiting_closer", "awaiting_closer_overdue")     # was follow_up_overdue before the reply
    pending = db.one(seeded, "SELECT * FROM suggestions WHERE conversation_id=? AND status='pending'", (conv["id"],))
    assert pending["stage"] == "price" and pending["sent"] == 0                            # drafted, not sent
    post(client, body)
    assert db.scalar(seeded, "SELECT COUNT(*) FROM messages WHERE ext_id='ghl_msg_41'") == 1


def test_inbound_message_from_a_new_contact_starts_a_conversation(client, seeded):
    body = standard("inbound_message", "OS - Inbound Message", contact_id="ghl_new_msg_contact", message={"type": "SMS", "body": "Hi, is this still available?"})
    result = processing(seeded, post(client, body).json()["event_id"])
    assert result["status"] == "processed"
    assert db.scalar(seeded, "SELECT COUNT(*) FROM conversations c JOIN leads l ON l.id=c.lead_id WHERE l.ext_id='ghl_new_msg_contact'") == 1
    from app.modules import qc
    data = qc.scorecards(seeded)
    fresh = next(e for e in data["evaluations"] if e["lead_name"] == "Dana Whitfield")
    assert fresh["scorable"] is False and fresh["total"] is None            # nothing to score: shown as n/a, not as 0
    assert client.get(f"/conversations/{fresh['conversation_id']}").status_code == 200 and client.get("/conversations").status_code == 200
    assert client.get("/closer-intelligence").status_code == 200 and client.get("/").status_code == 200
    different = standard("inbound_message", "OS - Inbound Message", contact_id="ghl_new_msg_contact", message={"type": "SMS", "body": "Hello?"})
    assert post(client, different).json()["duplicate"] is False                           # a different message is not collapsed into the first


def test_call_disposition_form_is_recorded_against_the_latest_call(client, seeded):
    calendar = {"appointmentId": "ghl_appt_70", "startTime": "2026-11-28T16:00:00Z", "appoinmentStatus": "showed"}
    post(client, standard("appointment_status", "OS - Appointment Showed", contact_id="ghl_disp_contact", calendar=calendar, customData={"status": "showed"}))
    before = revenue.snapshot(seeded)["org"]
    body = standard("call_disposition", "OS - Call Disposition", contact_id="ghl_disp_contact", **{
        "Disposition": "Deposit received", "Cash Collected On Call": "$1,000", "Offer": "Growth Programme", "Notes": "Balance due Friday."})
    result = processing(seeded, post(client, body).json()["event_id"])
    assert result["status"] == "processed" and result["result"]["disposition"] == "deposit"
    call = db.one(seeded, "SELECT * FROM sales_calls WHERE appointment_ext_id='ghl_appt_70'")
    assert (call["disposition_raw"], call["cash_reported_cents"], call["offer"], call["notes"]) == ("Deposit received", 100000, "Growth Programme", "Balance due Friday.")
    assert (call["attended"], call["won"], call["attributable"]) == (1, 1, 1)
    after = revenue.snapshot(seeded)["org"]
    assert after["deals"] == before["deals"] + 1 and after["cash_net"] == before["cash_net"]      # a reported figure is not cash
    assert any(f["kind"] == "Reported cash not found" and f["lead_name"] == "Dana Whitfield" for f in revenue.snapshot(seeded)["flags"])
    missing = standard("call_disposition", "OS - Call Disposition", contact_id="ghl_disp_contact_2")
    assert processing(seeded, post(client, missing).json()["event_id"])["status"] == "failed"


def test_setter_enqueue_queues_for_the_simulator_and_applies_compliance(client, seeded):
    ok = standard("setter_enqueue", "OS - Setter Enqueue", contact_id="ghl_set_1", phone="+13125550123", timezone="America/Chicago",
                  customData={"os_consent": "true"})
    result = processing(seeded, post(client, ok).json()["event_id"])
    assert result["status"] == "processed" and result["result"]["action"] == "queued"
    contact = db.one(seeded, "SELECT c.*, k.name AS campaign, k.status, k.data_label FROM dial_contacts c JOIN campaigns k ON k.id=c.campaign_id WHERE c.ext_id='ghl_set_1'")
    assert (contact["campaign"], contact["status"], contact["data_label"], contact["consent"]) == ("GHL workflow queue", "draft", "SIMULATED", 1)
    no_consent = standard("setter_enqueue", "OS - Setter Enqueue", contact_id="ghl_set_2", phone="+13125550124")
    r2 = processing(seeded, post(client, no_consent).json()["event_id"])["result"]
    assert r2["callable_now"] is False and "consent" in r2["compliance"].lower()
    dnd = standard("setter_enqueue", "OS - Setter Enqueue", contact_id="ghl_set_3", phone="+13125550125", dnd=True, customData={"os_consent": "true"})
    r3 = processing(seeded, post(client, dnd).json()["event_id"])["result"]
    assert r3["callable_now"] is False and "do-not-call" in r3["compliance"]
    no_phone = standard("setter_enqueue", "OS - Setter Enqueue", contact_id="ghl_set_4", phone="")
    assert processing(seeded, post(client, no_phone).json()["event_id"])["result"]["action"] == "rejected"
    assert db.scalar(seeded, "SELECT COUNT(*) FROM voice_calls") == 0                         # enqueueing never dials


# ---------------------------------------------------------------- /webhooks/ghl (app webhooks)

@pytest.fixture
def signing_key(monkeypatch):
    key = Ed25519PrivateKey.generate()
    pem = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    monkeypatch.setenv("GHL_WEBHOOK_PUBLIC_KEY", pem)
    return key


def signed(key, raw: bytes) -> str:
    return base64.b64encode(key.sign(raw)).decode()


def test_ed25519_signature_is_verified(client, seeded, signing_key):
    raw = json.dumps({"type": "AppointmentCreate", "webhookId": "wh_sig_1", "locationId": "loc_1",
                      "appointment": {"id": "sig_appt_1", "contactId": "sig_contact_1", "startTime": "2026-12-02T15:00:00Z", "appointmentStatus": "confirmed"}}).encode()
    good = client.post("/webhooks/ghl", content=raw, headers={"X-GHL-Signature": signed(signing_key, raw), "content-type": "application/json"})
    assert good.status_code == 200 and good.json()["type"] == "appointment.booked" and good.json()["status"] == "processed"
    assert db.one(seeded, "SELECT status FROM appointments WHERE ext_id='sig_appt_1'")["status"] == "confirmed"
    tampered = raw.replace(b"sig_appt_1", b"sig_appt_2")
    assert client.post("/webhooks/ghl", content=tampered, headers={"X-GHL-Signature": signed(signing_key, raw)}).status_code == 401
    assert client.post("/webhooks/ghl", content=raw, headers={"X-GHL-Signature": "not-base64!!"}).status_code == 401
    # A bad signature is never rescued by also sending the shared secret.
    assert client.post("/webhooks/ghl", content=tampered, headers={"X-GHL-Signature": signed(signing_key, raw), "X-OS-Secret": SECRET}).status_code == 401
    assert db.scalar(seeded, "SELECT COUNT(*) FROM appointments WHERE ext_id='sig_appt_2'") == 0


def test_signed_delivery_is_rejected_when_no_public_key_is_configured(client):
    raw = b'{"type": "AppointmentCreate", "webhookId": "wh_nokey"}'
    key = Ed25519PrivateKey.generate()
    assert client.post("/webhooks/ghl", content=raw, headers={"X-GHL-Signature": signed(key, raw)}).status_code == 401


def test_app_webhook_requires_auth_and_dedupes_on_webhook_id(client, seeded):
    body = {"type": "payment.received", "webhookId": "wh_dupe_1",
            "payload": {"transaction_id": "wh_txn_1", "contact_id": "wh_contact", "amount": 700, "status": "succeeded"}}
    assert client.post("/webhooks/ghl", json=body).status_code == 401
    before = revenue.snapshot(seeded)["org"]["cash_net"]
    first = client.post("/webhooks/ghl", json=body, headers=HEADERS).json()
    second = client.post("/webhooks/ghl", json=body, headers=HEADERS).json()
    assert (first["duplicate"], second["duplicate"]) == (False, True) and second["status"] == "duplicate ignored"
    assert revenue.snapshot(seeded)["org"]["cash_net"] == before + 70000
    update = {"type": "AppointmentUpdate", "webhookId": "wh_upd_1", "appointment": {"id": "seed_apt_001", "appointmentStatus": "noshow"}}
    assert client.post("/webhooks/ghl", json=update, headers=HEADERS).json()["type"] == "appointment.status"
    unknown = client.post("/webhooks/ghl", json={"type": "ContactTagUpdate", "webhookId": "wh_x"}, headers=HEADERS).json()
    assert unknown["ok"] is True and unknown["type"] == "ghl.ContactTagUpdate"
    assert client.post("/webhooks/ghl", content=b"nope", headers=HEADERS).status_code == 400
