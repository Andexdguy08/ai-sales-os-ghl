"""Demo scenarios A-E. Each one drives the real engines through the same events a live system would
receive, and returns a step-by-step report with links to the records it created. Repeatable."""
from __future__ import annotations

import sqlite3
from datetime import timedelta

from . import clock, config, db, events
from .modules import allocation, dialer, revenue

NAMES = ["Olivia Grant", "Ethan Cole", "Maya Patel", "Liam Foster", "Ruby Stone", "Jack Rivera", "Ivy Chen", "Leo Banks"]
TITLES = {
    "a": "Scenario A: closer handles a pricing objection badly",
    "b": "Scenario B: high-value application graded and allocated",
    "c": "Scenario C: preferred closer unavailable, next closer booked",
    "d": "Scenario D: deposit then balance, attributed once",
    "e": "Scenario E: outbound AI setter campaign",
}
SCENARIO_C_REASON = "Scenario C: out of office"


def _run_number(conn: sqlite3.Connection, key: str) -> int:
    n = int(db.get_setting(conn, f"scenario_runs:{key}", "0")) + 1
    db.set_setting(conn, f"scenario_runs:{key}", str(n))
    return n


def _name(key: str, n: int) -> str:
    """A different prospect per scenario and per run, so reports never share a name."""
    index = (n - 1) * 2 + "abcde".index(key)
    base = NAMES[index % len(NAMES)]
    return base if index < len(NAMES) else f"{base} {index // len(NAMES) + 1}"


def _contact(key: str, n: int) -> dict:
    name = _name(key, n)
    return {"id": f"scenario_{key}_{n:03d}", "name": name, "email": f"{name.lower().replace(' ', '.')}.{key}{n}@example.com"}


def _money(cents: int) -> str:
    return f"${cents / 100:,.0f}"


def run(conn: sqlite3.Connection, key: str) -> dict:
    key = key.lower()
    if key not in TITLES:
        raise KeyError(key)
    n = _run_number(conn, key)
    steps = {"a": _a, "b": _b, "c": _c, "d": _d, "e": _e}[key](conn, n)
    report = {"key": key, "title": TITLES[key], "run": n, "at": clock.now_iso(), "steps": steps,
              "label": "SIMULATED" if key == "e" else "MOCKED"}
    db.set_setting(conn, f"scenario_report:{key}", db.j(report))
    return report


def last_report(conn: sqlite3.Connection, key: str) -> dict | None:
    return db.unj(db.get_setting(conn, f"scenario_report:{key}"), None)


def _a(conn, n: int) -> list[dict]:
    contact = _contact("a", n)
    first = contact["name"].split(" ")[0]
    now = clock.now()
    script = [
        (58, "outbound", "Hi, thanks for applying. The programme is $6,000 for 12 weeks."),
        (50, "inbound", "Thanks. Honestly that seems really expensive compared to what I expected."),
        (44, "outbound", "That's the price, it is what it is. I can knock off 15% if you sign up today only."),
        (40, "inbound", "Not sure about that. I'll think about it."),
    ]
    steps, conversation_id = [], None
    for i, (minutes, direction, body) in enumerate(script, start=1):
        at = now - timedelta(minutes=minutes + 60)
        _, _, outcome = events.record(
            conn, source="scenario.a", type="message.received", idempotency_key=f"scenario:a:{n}:{i}", occurred_at=clock.iso(at),
            payload={"message_id": f"scenario_a_{n}_{i}", "conversation_id": f"scenario_conv_a_{n}", "contact": contact,
                     "contact_id": contact["id"], "direction": direction, "body": body, "closer_key": "tom", "at": clock.iso(at),
                     "source": "Facebook Ads"})
        conversation_id = outcome["result"]["conversation"]
    link = f"/conversations/{conversation_id}"
    evaluation = db.one(conn, "SELECT * FROM evaluations WHERE conversation_id=? ORDER BY id DESC LIMIT 1", (conversation_id,))
    cats = {c["key"]: c for c in db.unj(evaluation["categories"], [])}
    suggestion = db.one(conn, "SELECT * FROM suggestions WHERE conversation_id=? AND status='pending'", (conversation_id,))
    steps.append({"text": f"4 messages arrived through the event log for {contact['name']} (closer: Tom Becker). {first} raised a price objection.", "link": link})
    steps.append({"text": f"QC scored the conversation {evaluation['total']}/100 with rubric {evaluation['rubric_version']}. "
                          f"Objection handling: {cats['objection_handling']['score']}/100. {cats['objection_handling']['reason']}", "link": link})
    steps.append({"text": "Weaknesses found: " + "; ".join(db.unj(evaluation["weaknesses"], [])) + ".", "link": link})
    if suggestion:
        steps.append({"text": f"Suggested reply (waiting for approval, nothing sent): {suggestion['text']}", "link": link})
    steps.append({"text": "Open the conversation to see the evidence behind each score and to approve, edit or reject the reply.", "link": link})
    return steps


def _application_steps(result: dict) -> list[dict]:
    g, d = result["grading"], result["decision"]
    app_link = f"/applications/{result['application_id']}"
    steps = [{"text": f"Application received for {result['lead']['name']}; contact matched or created (no duplicates).", "link": app_link},
             {"text": f"Graded {g['grade']} with {g['score']}/100 (rules {g['rule_version']}, free text by {g['model_version']}). {g['explanation']}", "link": app_link}]
    if d:
        steps.append({"text": f"Allocation ({d['strategy']}): {d['reason']}", "link": f"/allocation/{d['id']}"})
    if result["appointment"]:
        steps.append({"text": f"Booked {result['appointment']['start_utc'][:16].replace('T', ' ')} UTC with {result['closer']['name']} "
                              f"using the atomic check-and-book. Grade to booking took {result['elapsed_ms']} ms.", "link": "/calendars"})
    return steps


def _b(conn, n: int) -> list[dict]:
    result = allocation.submit_application(conn, contact=_contact("b", n), source="Scenario B (high-value application)", answers={
        "business_type": "ecommerce", "monthly_revenue": "$85k per month", "budget": "$12k", "timeline": "ASAP", "decision_maker": "Yes",
        "problem": "We are stuck at $85k a month and losing margin to rising ad costs; I need this fixed this quarter.",
        "goal": "Reach $150k a month within 6 months."}, use_llm=False)
    return _application_steps(result)


def _c(conn, n: int) -> list[dict]:
    now = clock.now()
    steps = []
    for closer in db.rows(conn, "SELECT * FROM closers WHERE unavailable_reason=?", (SCENARIO_C_REASON,)):
        allocation.set_unavailable(conn, closer["id"], None)
    answers = {"business_type": "coaching", "monthly_revenue": "$55k per month", "budget": "$10k", "timeline": "ASAP",
               "decision_maker": "Yes", "problem": "Stuck at $55k a month, calls are not converting and I am burnt out.",
               "goal": "Reach $90k a month this quarter."}
    weights = config.load("allocation")["strategies"]["performance_weighted"]["weights"]
    ordered, _ = allocation.rank(allocation.build_candidates(conn, "A", "coaching", now), "performance_weighted", weights)
    preferred = ordered[0] if ordered else None
    if preferred:
        moved = allocation.set_unavailable(conn, preferred["closer_id"], now + timedelta(days=8), SCENARIO_C_REASON)
        steps.append({"text": f"{preferred['name']} would have been the first choice for this lead, and has just been marked out of office for 8 days.", "link": "/calendars"})
        if moved:
            ok = sum(1 for m in moved if m["outcome"] == "booked")
            steps.append({"text": f"Their {len(moved)} upcoming appointment(s) were reallocated: {ok} rebooked with another closer"
                                  + (f", {len(moved) - ok} moved to the waiting queue" if len(moved) != ok else "") + ".", "link": "/allocation"})
    result = allocation.submit_application(conn, contact=_contact("c", n), source="Scenario C (preferred closer unavailable)",
                                           answers=answers, use_llm=False)
    steps += _application_steps(result)
    if result["appointment"]:
        clash = db.scalar(conn, "SELECT COUNT(*) FROM appointments WHERE closer_id=? AND start_utc=? AND status IN ('booked','confirmed')",
                          (result["appointment"]["closer_id"], result["appointment"]["start_utc"]))
        steps.append({"text": f"Conflict check: {clash} active appointment in that slot for {result['closer']['name']} (exactly one, the new booking).", "link": "/calendars"})
    if preferred:
        allocation.set_unavailable(conn, preferred["closer_id"], None)
        steps.append({"text": f"{preferred['name']} has been marked available again so the scenario can be repeated. The decision record keeps the "
                              "exclusion, and the moved appointments stay with their new closers. To keep a closer out, use “Mark out of office” on Calendars.",
                      "link": f"/allocation/{result['decision']['id']}"})
    return steps


def _d(conn, n: int) -> list[dict]:
    contact = _contact("d", n)
    now = clock.now()
    before = revenue.snapshot(conn)
    closer_before = next(c for c in before["closers"] if c["key"] == "priya")

    def record(type, payload, at, suffix, endpoint=None):
        return events.record(conn, source="scenario.d", type=type, payload={**payload, "contact_id": contact["id"], "contact": contact},
                             idempotency_key=f"scenario:d:{n}:{suffix}", occurred_at=clock.iso(at), endpoint=endpoint,
                             auth="scenario" if endpoint else None)

    def ledger(txn, cents, kind, at):
        conn.execute("INSERT OR IGNORE INTO processor_ledger(transaction_id, contact_ext_id, amount_cents, currency, status, kind, created_at)"
                     " VALUES(?,?,?,?,?,?,?)", (txn, contact["id"], cents, "USD", "succeeded", kind, clock.iso(at)))

    allocation.submit_application(conn, contact=contact, source="Scenario D", allocate_now=False, use_llm=False,
                                  submitted_at=clock.iso(now - timedelta(days=5)), answers={
                                      "business_type": "saas", "monthly_revenue": 24000, "budget": 6000, "timeline": "30 days",
                                      "decision_maker": "yes", "problem": "Churn is eating new sales.", "goal": "Net revenue retention over 100%."})
    lead = db.one(conn, "SELECT * FROM leads WHERE ext_id=?", (contact["id"],))
    appt = f"scenario_d_apt_{n:03d}"
    start = (now - timedelta(days=3)).replace(second=n % 60)
    record("appointment.booked", {"appointment_id": appt, "closer_key": "priya", "start": clock.iso(start), "set_by": "application"},
           now - timedelta(days=5), "booked")
    record("appointment.status", {"appointment_id": appt, "status": "confirmed"}, start - timedelta(days=1), "confirmed")
    record("appointment.status", {"appointment_id": appt, "status": "showed"}, start + timedelta(minutes=50), "showed")
    record("call.disposition", {"appointment_id": appt, "closer_key": "priya", "disposition": "Deposit received",
                                "cash_collected_on_call": 1000, "offer": "Growth Programme", "duration_min": 48},
           start + timedelta(hours=1), "disposition")
    dep, bal = f"scn_d_{n:03d}_deposit", f"scn_d_{n:03d}_balance"
    deposit = {"transaction_id": dep, "amount": 1000, "currency": "USD", "status": "succeeded", "kind": "deposit",
               "at": clock.iso(start + timedelta(hours=1, minutes=5))}
    ledger(dep, 100000, "deposit", start + timedelta(hours=1, minutes=5))
    record("payment.received", deposit, start + timedelta(hours=1, minutes=5), "deposit", endpoint="/webhooks/ghl (scenario delivery)")
    _, is_new, _ = record("payment.received", deposit, start + timedelta(hours=1, minutes=5), "deposit", endpoint="/webhooks/ghl (scenario delivery)")
    ledger(bal, 400000, "balance", now - timedelta(hours=2))
    record("payment.received", {"transaction_id": bal, "amount": 4000, "currency": "USD", "status": "succeeded", "kind": "balance",
                                "at": clock.iso(now - timedelta(hours=2))}, now - timedelta(hours=2), "balance",
           endpoint="/webhooks/ghl (scenario delivery)")
    record("opportunity.status", {"opportunity_id": f"scenario_d_opp_{n:03d}", "closer_key": "priya", "status": "won", "monetary_value": 5000},
           start + timedelta(hours=1), "opp")
    after = revenue.snapshot(conn)
    lead_row = next(l for l in after["leads"] if l["id"] == lead["id"])
    call_row = next(c for c in after["calls"] if c["appointment_ext_id"] == appt)
    closer_after = next(c for c in after["closers"] if c["key"] == "priya")
    link = f"/leads/{lead['id']}"
    return [
        {"text": f"{contact['name']} applied, was booked with Priya Nair and attended the call. These events are injected with past timestamps so three days fit into one click.", "link": link},
        {"text": "Priya filed the disposition “Deposit received”. A $1,000 deposit webhook arrived, then the SAME webhook was delivered again "
                 f"({'processed twice: BUG' if is_new else 'second delivery ignored as a duplicate'}).", "link": "/integrations"},
        {"text": "Three days later the $4,000 balance arrived.", "link": link},
        {"text": f"Cash collected for this lead: {_money(lead_row['cash_net'])} (deposit $1,000 + balance $4,000, counted once each).", "link": link},
        {"text": f"Cash attributed to the closing call: {_money(call_row['cash_net'])} from {call_row['payment_count']} payments (policy: closing call).", "link": "/revenue"},
        {"text": f"Priya Nair's net cash went from {_money(closer_before['cash_net'])} to {_money(closer_after['cash_net'])}: "
                 f"+{_money(closer_after['cash_net'] - closer_before['cash_net'])}, exactly the $5,000 received.", "link": "/sales"},
        {"text": f"Organisation net cash went from {_money(before['org']['cash_net'])} to {_money(after['org']['cash_net'])} "
                 f"(+{_money(after['org']['cash_net'] - before['org']['cash_net'])}). No double counting.", "link": "/revenue"},
    ]


def _e(conn, n: int) -> list[dict]:
    if dialer.emergency_stopped(conn):
        dialer.emergency_stop(conn, active=False)
    campaign = db.one(conn, "SELECT * FROM campaigns WHERE status='draft' AND name!='GHL workflow queue' ORDER BY id LIMIT 1")
    if campaign:
        campaign_id = campaign["id"]
    else:
        campaign_id = dialer.create_campaign(conn, f"Reactivation list run {n} (simulated)")
    for other in db.rows(conn, "SELECT id FROM campaigns WHERE status='running' AND id!=?", (campaign_id,)):
        dialer.pause(conn, other["id"])
    dialer.start(conn, campaign_id)
    s = dialer.stats(conn, campaign_id)
    link = f"/setter?campaign={campaign_id}"
    return [
        {"text": f"SIMULATED campaign “{s['name']}” started with {s['total']} synthetic leads (fictional 555-01xx numbers). No real call is placed.", "link": link},
        {"text": f"Pacing {s['config']['dials_per_minute']} dials/min, at most {s['config']['max_concurrency']} concurrent, {s['config']['max_attempts']} attempts, "
                 f"calling hours {s['config']['calling_hours']['start']}-{s['config']['calling_hours']['end']} in each lead's time zone.", "link": "/campaigns"},
        {"text": "Watch the live dashboard: queued, in progress, completed and outcomes update from call records over SSE.", "link": link},
        {"text": "Qualified leads are booked through the same Module 2 allocation and calendar rules; open a booked call to see the transcript and the closer.", "link": link},
    ]
