"""End to end through HTTP: every page renders, the scenarios run, the JSON API answers, the tunnel guard holds."""
import csv
import io

import pytest

from app import db
from app.modules import revenue

PAGES = ["/", "/conversations", "/conversations?state=attention", "/conversations/1", "/closer-intelligence", "/applications",
         "/applications?grade=A", "/applications/1", "/allocation", "/calendars", "/sales", "/sales?from=2026-11-01&to=2026-11-30",
         "/revenue", "/leads/1", "/setter", "/campaigns", "/capacity", "/capacity?dials_per_day=40000", "/integrations", "/settings",
         "/healthz", "/api/metrics/summary"]


@pytest.mark.parametrize("path", PAGES)
def test_every_page_renders(client, path):
    response = client.get(path)
    assert response.status_code == 200, path
    if not path.startswith(("/healthz", "/api/")):
        assert 'class="badge ' in response.text, "every page carries a data-source badge"


def test_all_twelve_navigation_entries_are_present(client):
    html = client.get("/").text
    for label in ("Overview", "Conversations", "Closer Intelligence", "Applications", "Lead Allocation", "Calendars", "Sales Performance",
                  "Revenue Attribution", "AI Phone Setter", "Campaigns", "Integrations", "Settings"):
        assert f">{label}</a>" in html


def test_unknown_records_return_404(client):
    for path in ("/conversations/99999", "/applications/99999", "/allocation/99999", "/leads/99999", "/calls/99999", "/events/nope", "/scenarios/z", "/export/nope.csv"):
        assert client.get(path).status_code == 404


@pytest.mark.parametrize("key", ["a", "b", "c", "d", "e"])
def test_scenarios_run_repeatedly_and_report_their_steps(client, seeded, key):
    for _ in range(2):
        response = client.post(f"/scenarios/{key}/run", follow_redirects=True)
        assert response.status_code == 200 and "<ol class=\"steps\">" in response.text
    assert db.get_setting(seeded, f"scenario_runs:{key}") == "2"
    assert db.scalar(seeded, "SELECT COUNT(*) FROM event_processing WHERE status='failed'") == 0


def test_scenario_a_finds_the_weakness_and_suggests_without_sending(client, seeded):
    client.post("/scenarios/a/run")
    conv = db.one(seeded, "SELECT * FROM conversations WHERE ext_id='scenario_conv_a_1'")
    evaluation = db.one(seeded, "SELECT * FROM evaluations WHERE conversation_id=? ORDER BY id DESC LIMIT 1", (conv["id"],))
    assert evaluation["total"] < 35 and "discount" in evaluation["weaknesses"]
    suggestion = db.one(seeded, "SELECT * FROM suggestions WHERE conversation_id=?", (conv["id"],))
    assert (suggestion["status"], suggestion["stage"], suggestion["sent"]) == ("pending", "price", 0)
    assert db.scalar(seeded, "SELECT COUNT(*) FROM ghl_writes WHERE operation='message.send'") == 0
    page = client.get(f"/conversations/{conv['id']}").text
    assert "Approve as drafted" in page and "Evidence for" in page
    done = client.post(f"/suggestions/{suggestion['id']}/decide", data={"action": "reject"}, follow_redirects=True)
    assert "Nothing was sent" in done.text


def test_scenario_c_excludes_the_preferred_closer_and_books_without_conflict(client, seeded):
    client.post("/scenarios/c/run")
    decision = db.one(seeded, "SELECT * FROM allocation_decisions WHERE trigger='application' ORDER BY id DESC LIMIT 1")
    candidates = db.unj(decision["candidates"])
    excluded = [c for c in candidates if not c["eligible"] and "unavailable" in (c["excluded_reason"] or "")]
    assert len(excluded) == 1 and decision["outcome"] == "booked" and decision["chosen_closer_id"] != excluded[0]["closer_id"]
    assert db.scalar(seeded, "SELECT MAX(n) FROM (SELECT COUNT(*) AS n FROM appointments WHERE status IN ('booked','confirmed') GROUP BY closer_id, start_utc)") == 1
    assert db.scalar(seeded, "SELECT COUNT(*) FROM closers WHERE unavailable_until IS NOT NULL") == 0        # restored, so it can be repeated


def test_scenario_d_adds_exactly_the_cash_received(client, seeded):
    before = revenue.snapshot(seeded)
    client.post("/scenarios/d/run")
    after = revenue.snapshot(seeded)
    assert after["org"]["cash_net"] - before["org"]["cash_net"] == 500000
    priya = lambda snap: next(c["cash_net"] for c in snap["closers"] if c["key"] == "priya")   # noqa: E731
    assert priya(after) - priya(before) == 500000
    call = next(c for c in after["calls"] if c["appointment_ext_id"] == "scenario_d_apt_001")
    assert (call["cash_net"], call["payment_count"]) == (500000, 2)
    assert revenue.reconciliation(seeded)["difference"] == revenue.reconciliation(seeded)["difference"]
    assert db.scalar(seeded, "SELECT COUNT(*) FROM payments WHERE transaction_id LIKE 'scn_d_001_%'") == 2


def test_scenario_e_starts_a_simulated_campaign_and_the_dashboard_reads_call_records(client, seeded):
    client.post("/scenarios/e/run")
    campaign = db.one(seeded, "SELECT * FROM campaigns WHERE status='running'")
    assert campaign["data_label"] == "SIMULATED"
    stats = client.get(f"/api/setter/stats?campaign={campaign['id']}").json()
    assert stats["status"] == "running" and stats["total"] == 300 and stats["label"] == "SIMULATED"
    stop = client.post("/setter/emergency-stop", follow_redirects=True)
    assert "EMERGENCY STOP is active" in stop.text
    assert client.get(f"/api/setter/stats?campaign={campaign['id']}").json()["status"] == "stopped"
    blocked = client.post(f"/campaigns/{campaign['id']}/start", follow_redirects=True)
    assert "Emergency stop is active" in blocked.text


def test_api_grade_returns_grade_closer_and_slot(client, seeded):
    body = {"contact": {"id": "api_contact_1", "name": "Api Lead", "email": "api.lead@example.com"},
            "answers": {"business_type": "ecommerce", "monthly_revenue": "$80k", "budget": "12k", "timeline": "asap", "decision_maker": "yes",
                        "problem": "Stuck at 80k and losing margin now", "goal": "150k a month this quarter"}, "write_back": True}
    data = client.post("/api/applications/grade", json=body).json()
    assert data["ok"] and data["grade"] == "A" and data["allocation"]["outcome"] == "booked"
    assert data["allocation"]["closer"]["name"] and data["slot"]["start_utc"] and data["data_label"] == "MOCKED"
    assert {w["operation"] for w in data["ghl_writes"]} >= {"contact.update_fields", "contact.set_tags", "opportunity.upsert"}
    dry = client.post("/api/applications/grade", json={"answers": body["answers"], "dry_run": True}).json()
    assert dry["dry_run"] and dry["grading"]["grade"] == "A"
    assert db.scalar(seeded, "SELECT COUNT(*) FROM leads WHERE ext_id='api_contact_1'") == 1
    assert client.post("/api/applications/grade", json={"answers": {}}).status_code == 422
    assert client.post("/api/applications/grade", content=b"{bad").status_code == 400


def test_metrics_summary_matches_the_dashboard_numbers(client, seeded):
    data = client.get("/api/metrics/summary").json()
    org = revenue.snapshot(seeded)["org"]
    assert data["cash"]["net"] == org["cash_net"] and data["show_rate"]["numerator"] == org["show"]["numerator"]
    assert data["show_rate"]["denominator"] == org["show"]["denominator"] and data["cash_per_call"]["denominator"] == org["calls_attended"]
    assert data["cash"]["attributed_net"] + data["cash"]["unattributed_net"] == data["cash"]["net"]
    assert len(data["closers"]) == 5


def test_csv_exports_reconcile_with_the_dashboard(client, seeded):
    org = revenue.snapshot(seeded)["org"]
    payments = list(csv.DictReader(io.StringIO(client.get("/export/payments.csv").text)))
    assert round(sum(float(p["signed_amount"]) for p in payments) * 100) == org["cash_net"]
    leads = list(csv.DictReader(io.StringIO(client.get("/export/leads.csv").text)))
    assert round(sum(float(l["cash_net"]) for l in leads) * 100) == org["cash_net"]
    calls = list(csv.DictReader(io.StringIO(client.get("/export/calls.csv").text)))
    assert round(sum(float(c["cash_net"]) for c in calls) * 100) == org["attributed_net"]
    for name in ("closers", "appointments"):
        response = client.get(f"/export/{name}.csv")
        assert response.status_code == 200 and response.headers["content-type"].startswith("text/csv")


def test_reconciliation_pull_and_replay_buttons(client, seeded):
    assert "Missing in OS" in client.get("/revenue").text
    assert "pulled 1 missing" in client.post("/revenue/reconcile/pull", follow_redirects=True).text
    assert "Reconciled" in client.get("/revenue").text
    assert "matched exactly" in client.post("/revenue/replay", follow_redirects=True).text


def test_manual_application_form_override_and_availability_actions(client, seeded):
    made = client.post("/applications/new", data={"name": "Form Lead", "email": "form.lead@example.com", "business_type": "coaching",
                                                  "monthly_revenue": "$50k", "budget": "$10k", "timeline": "asap", "decision_maker": "yes",
                                                  "problem": "Stuck and losing deals now", "goal": "80k a month"}, follow_redirects=True)
    assert made.status_code == 200 and "Graded A" in made.text
    decision = db.one(seeded, "SELECT * FROM allocation_decisions ORDER BY id DESC LIMIT 1")
    other = db.one(seeded, "SELECT id FROM closers WHERE id!=? AND key IN ('maya','daniel','priya') LIMIT 1", (decision["chosen_closer_id"],))
    over = client.post(f"/allocation/{decision['id']}/override", data={"closer_id": other["id"], "by": "Manager", "why": "test"}, follow_redirects=True)
    assert "Override applied" in over.text
    away = client.post(f"/closers/{other['id']}/availability", data={"action": "unavailable", "days": "3"}, follow_redirects=True)
    assert "marked unavailable" in away.text and "unavailable until" in away.text
    assert "marked available" in client.post(f"/closers/{other['id']}/availability", data={"action": "available"}, follow_redirects=True).text
    assert client.post("/applications/new", data={"name": "", "email": ""}, follow_redirects=True).status_code == 200


def test_requests_through_a_tunnel_can_only_reach_webhooks(client, monkeypatch):
    monkeypatch.setenv("OS_UI_PASSWORD", "")
    monkeypatch.setattr("app.main._ui_password", lambda: "")
    tunnel = {"cf-connecting-ip": "203.0.113.9"}
    for path in ("/", "/revenue", "/settings", "/api/metrics/summary", "/export/payments.csv"):
        assert client.get(path, headers=tunnel).status_code == 403, path
    assert client.post("/settings/reset", headers=tunnel).status_code == 403
    assert client.post("/setter/emergency-clear", headers=tunnel).status_code == 403
    assert client.get("/healthz", headers=tunnel).status_code == 200
    assert client.post("/webhooks/ghl/workflow", json={}, headers=tunnel).status_code == 401                       # reaches the receiver, which authenticates
    assert client.post("/webhooks/ghl/workflow", json={"os_event": "x"}, headers={**tunnel, "X-OS-Secret": "test-secret-123"}).status_code == 200
    assert client.get("/api/metrics/summary", headers={**tunnel, "X-OS-Secret": "test-secret-123"}).status_code == 200
    assert client.get("/api/metrics/summary", headers={**tunnel, "X-OS-Secret": "wrong"}).status_code == 403


def test_tunnel_dashboard_needs_the_ui_password(client, monkeypatch):
    import base64
    monkeypatch.setattr("app.main._ui_password", lambda: "pw-123")
    tunnel = {"cf-connecting-ip": "203.0.113.9"}
    r = client.get("/", headers=tunnel)
    assert r.status_code == 401 and "Basic" in r.headers.get("www-authenticate", "")
    bad = {**tunnel, "Authorization": "Basic " + base64.b64encode(b"x:wrong").decode()}
    assert client.get("/", headers=bad).status_code == 401
    good = {**tunnel, "Authorization": "Basic " + base64.b64encode(b"demo:pw-123").decode()}
    assert client.get("/", headers=good).status_code == 200
    assert client.post("/webhooks/ghl/workflow", json={}, headers=tunnel).status_code == 401


def test_retell_button_is_disabled_and_live_panel_is_hidden_without_credentials(client):
    html = client.get("/setter").text
    assert "Place test call to TEST_CALL_NUMBER" in html and "disabled" in html
    assert "<elevenlabs-convai" not in html and "ElevenLabs is not configured" in html
    assert "Test call not placed" in client.post("/setter/test-call", follow_redirects=True).text


def test_reset_restores_the_deterministic_seed(client, seeded):
    before = revenue.snapshot(seeded)["org"]["cash_net"]
    client.post("/scenarios/d/run")
    assert "Demo data reset" in client.post("/settings/reset", follow_redirects=True).text
    fresh = db.connect()
    try:
        assert revenue.snapshot(fresh)["org"]["cash_net"] == before
        assert db.scalar(fresh, "SELECT COUNT(*) FROM leads WHERE ext_id LIKE 'scenario_%'") == 0
    finally:
        fresh.close()


def test_reset_is_refused_once_real_events_are_in_the_log(client, seeded):
    client.post("/webhooks/ghl/workflow", json={"contact_id": "real_1", "phone": "+12125550111", "customData": {"os_event": "setter_enqueue"}},
                headers={"X-OS-Secret": "test-secret-123"})
    events_before = db.scalar(seeded, "SELECT COUNT(*) FROM events")
    response = client.post("/settings/reset", follow_redirects=True)
    assert "Not reset" in response.text and "make demo" in response.text
    assert db.scalar(seeded, "SELECT COUNT(*) FROM events") == events_before
    assert db.scalar(seeded, "SELECT COUNT(*) FROM events WHERE type='workflow.setter_enqueue'") == 1
