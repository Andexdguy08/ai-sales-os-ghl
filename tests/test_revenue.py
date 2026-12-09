"""Module 3: show rate, attribution, dedupe, out-of-order events, reconciliation and replay."""
import json
from datetime import timedelta

from app import clock, db, events
from app.modules import revenue
from tests.conftest import NOW, make_closer

CONTACT = {"id": "c1", "name": "Casey One"}


def ev(conn, type, payload, at, key=None, contact=CONTACT, endpoint=None):
    body = {**payload, "contact_id": contact["id"], "contact": contact}
    return events.record(conn, source="test", type=type, payload=body, occurred_at=clock.iso(at),
                         idempotency_key=key or f"{type}:{json.dumps(payload, sort_keys=True)}:{clock.iso(at)}", endpoint=endpoint)


def booked(conn, appt, days_ago, closer="amy", contact=CONTACT, hour=10):
    start = (NOW - timedelta(days=days_ago)).replace(hour=hour, minute=0)
    ev(conn, "appointment.booked", {"appointment_id": appt, "closer_key": closer, "start": clock.iso(start)}, start - timedelta(days=2), contact=contact)
    return start


def status(conn, appt, value, at):
    return ev(conn, "appointment.status", {"appointment_id": appt, "status": value}, at)


def disposition(conn, appt, label, at, cash=None, closer="amy", contact=CONTACT):
    return ev(conn, "call.disposition", {"appointment_id": appt, "disposition": label, "closer_key": closer,
                                         "cash_collected_on_call": cash}, at, contact=contact)


def pay(conn, txn, amount, at, kind="payment", status="succeeded", key=None, contact=CONTACT, **extra):
    return ev(conn, "payment.received", {"transaction_id": txn, "amount": amount, "status": status, "kind": kind, "at": clock.iso(at), **extra},
              at, key=key or f"wh:{txn}", contact=contact, endpoint="/webhooks/ghl")


def attended_call(conn, appt, days_ago, label, closer="amy", contact=CONTACT, cash=None):
    start = booked(conn, appt, days_ago, closer, contact)
    status(conn, appt, "showed", start + timedelta(minutes=50))
    disposition(conn, appt, label, start + timedelta(hours=1), cash, closer, contact)
    return start


# ---------------------------------------------------------------- show rate

def test_show_rate_numerator_denominator_and_every_exclusion(conn):
    make_closer(conn, "amy")
    for i, final in enumerate(["showed", "showed", "showed", "noshow", "cancelled", "rescheduled"]):
        start = booked(conn, f"a{i}", 5 + i, contact={"id": f"s{i}", "name": f"Show {i}"})
        status(conn, f"a{i}", final, start + timedelta(minutes=30))
    booked(conn, "unknown", 3, contact={"id": "u", "name": "Unknown"})            # past, never marked
    booked(conn, "future", -2, contact={"id": "f", "name": "Future"})             # not yet due
    show = revenue.snapshot(conn)["org"]["show"]
    assert (show["numerator"], show["denominator"], show["rate"]) == (3, 4, 75.0)
    assert (show["cancelled"], show["rescheduled"], show["unknown"], show["upcoming"]) == (1, 1, 1, 1)
    assert (show["low"], show["high"]) == (60.0, 80.0)                             # bounds if the unknown were a no-show / a show


def test_unknown_attendance_is_never_counted_as_show_or_no_show(conn):
    make_closer(conn, "amy")
    booked(conn, "u1", 2)
    snap = revenue.snapshot(conn)
    assert snap["org"]["show"]["denominator"] == 0 and snap["org"]["show"]["rate"] is None
    assert snap["org"]["appointments"]["unknown"] == 1
    assert any(f["kind"] == "Unknown attendance" for f in snap["flags"])


def test_duplicate_booking_of_a_slot_is_stored_but_counted_nowhere(conn):
    make_closer(conn, "amy")
    start = booked(conn, "orig", 4)
    ev(conn, "appointment.booked", {"appointment_id": "dupe", "closer_key": "amy", "start": clock.iso(start)}, start - timedelta(days=1),
       contact={"id": "other", "name": "Other"})
    status(conn, "orig", "showed", start + timedelta(minutes=40))
    appts = revenue.snapshot(conn)["org"]["appointments"]
    assert (appts["booked"], appts["duplicate"], appts["showed"]) == (1, 1, 1)


def test_out_of_order_status_events_keep_the_latest_by_event_time(conn):
    make_closer(conn, "amy")
    start = booked(conn, "o1", 3)
    status(conn, "o1", "showed", start + timedelta(minutes=50))
    _, _, outcome = status(conn, "o1", "confirmed", start - timedelta(hours=20))     # older event arrives later
    assert outcome["result"]["action"] == "ignored older status"
    assert db.one(conn, "SELECT status FROM appointments WHERE ext_id='o1'")["status"] == "showed"


def test_status_arriving_before_the_booking_event_is_handled(conn):
    make_closer(conn, "amy")
    start = (NOW - timedelta(days=2)).replace(hour=11, minute=0)
    ev(conn, "appointment.status", {"appointment_id": "late", "status": "showed", "start": clock.iso(start)}, start + timedelta(minutes=45))
    ev(conn, "appointment.booked", {"appointment_id": "late", "closer_key": "amy", "start": clock.iso(start)}, start - timedelta(days=1))
    row = db.one(conn, "SELECT a.*, c.key FROM appointments a JOIN closers c ON c.id=a.closer_id WHERE ext_id='late'")
    assert (row["status"], row["key"], row["note"]) == ("showed", "amy", None)
    assert db.scalar(conn, "SELECT COUNT(*) FROM appointments") == 1


def test_disposition_supplies_attendance_when_status_is_missing_and_conflicts_are_flagged(conn):
    make_closer(conn, "amy")
    start = booked(conn, "d1", 3)
    disposition(conn, "d1", "Follow-up required", start + timedelta(hours=1))                   # status never set
    start2 = booked(conn, "d2", 4, contact={"id": "c2", "name": "Casey Two"})
    status(conn, "d2", "noshow", start2 + timedelta(minutes=20))
    disposition(conn, "d2", "Closed lost", start2 + timedelta(hours=1), contact={"id": "c2", "name": "Casey Two"})   # says attended
    snap = revenue.snapshot(conn)
    assert (snap["org"]["show"]["numerator"], snap["org"]["show"]["denominator"]) == (1, 2)       # status wins for d2
    assert any(f["kind"] == "Conflicting attendance" for f in snap["flags"])


def test_unmapped_disposition_is_flagged_not_guessed(conn):
    make_closer(conn, "amy")
    start = booked(conn, "m1", 2)
    disposition(conn, "m1", "Vibes were good", start + timedelta(hours=1))
    call = db.one(conn, "SELECT * FROM sales_calls")
    assert call["disposition"] == "unmapped" and call["attended"] is None and call["won"] == 0
    assert any(f["kind"] == "Unmapped disposition" for f in revenue.snapshot(conn)["flags"])


# ---------------------------------------------------------------- attribution

def test_deposit_and_balance_follow_the_closing_call_and_are_counted_once(conn):
    make_closer(conn, "amy")
    start = attended_call(conn, "call1", 6, "Deposit received", cash=1000)
    pay(conn, "dep", 1000, start + timedelta(hours=1), kind="deposit")
    pay(conn, "bal", 4000, start + timedelta(days=3), kind="balance")
    snap = revenue.snapshot(conn)
    assert snap["org"]["cash_net"] == 500000 and snap["org"]["attributed_net"] == 500000 and snap["org"]["unattributed_net"] == 0
    assert snap["leads"][0]["cash_net"] == 500000
    assert (snap["calls"][0]["cash_net"], snap["calls"][0]["payment_count"]) == (500000, 2)
    assert snap["closers"][0]["cash_net"] == 500000 and snap["closers"][0]["deals"] == 1
    assert snap["org"]["cash_per_call"] == 500000 and snap["org"]["cash_per_lead"] == 500000
    assert db.scalar(conn, "SELECT COUNT(*) FROM attributions") == 2


def test_later_call_does_not_take_credit_for_an_earlier_deals_payments(conn):
    make_closer(conn, "amy")
    make_closer(conn, "bob")
    attended_call(conn, "discovery", 12, "Follow-up required")
    close = attended_call(conn, "closing", 8, "Closed won")
    attended_call(conn, "onboarding", 4, "Follow-up required", closer="bob")            # last call, different closer
    pay(conn, "i1", 2000, close + timedelta(hours=1), kind="instalment")
    pay(conn, "i2", 2000, NOW - timedelta(days=1), kind="instalment")                    # paid after the onboarding call
    snap = revenue.snapshot(conn)
    by_appt = {c["appointment_ext_id"]: c for c in snap["calls"]}
    assert by_appt["closing"]["cash_net"] == 400000
    assert by_appt["onboarding"]["cash_net"] == 0 and by_appt["discovery"]["cash_net"] == 0
    cash = {c["key"]: c["cash_net"] for c in snap["closers"]}
    assert cash == {"amy": 400000, "bob": 0}
    assert sum(c["cash_net"] for c in snap["calls"]) == snap["org"]["attributed_net"] == 400000


def test_refunds_follow_the_original_payment_including_when_the_refund_arrives_first(conn):
    make_closer(conn, "amy")
    start = attended_call(conn, "c", 9, "Full payment received")
    pay(conn, "r1", 1500, NOW - timedelta(days=1), kind="refund", refund_of="p1")        # refund webhook arrives BEFORE the payment
    assert revenue.snapshot(conn)["org"]["unattributed_count"] == 1
    pay(conn, "p1", 5000, start + timedelta(hours=1), kind="full")
    snap = revenue.snapshot(conn)
    assert (snap["org"]["cash_gross"], snap["org"]["refunds"], snap["org"]["cash_net"]) == (500000, 150000, 350000)
    assert snap["calls"][0]["cash_net"] == 350000 and snap["closers"][0]["cash_net"] == 350000
    assert snap["org"]["unattributed_count"] == 0
    rules = {r["transaction_id"]: r["rule"] for r in db.rows(conn, "SELECT p.transaction_id, a.rule FROM payments p JOIN attributions a ON a.payment_id=p.id")}
    assert rules == {"p1": "closing_call", "r1": "follows_original_payment"}


def test_refund_reported_as_a_status_change_on_the_same_transaction(conn):
    make_closer(conn, "amy")
    start = attended_call(conn, "c", 9, "Full payment received")
    pay(conn, "p1", 3000, start + timedelta(hours=1))
    pay(conn, "p1", 3000, NOW - timedelta(days=1), status="refunded", key="wh:p1:refund")
    pay(conn, "p1", 3000, NOW - timedelta(days=1), status="refunded", key="wh:p1:refund:retry")     # retried with a new webhook id
    org = revenue.snapshot(conn)["org"]
    assert (org["cash_gross"], org["refunds"], org["cash_net"]) == (300000, 300000, 0)
    assert db.scalar(conn, "SELECT COUNT(*) FROM payments") == 2


def test_failed_and_pending_payments_are_not_cash(conn):
    make_closer(conn, "amy")
    start = attended_call(conn, "c", 3, "Payment pending")
    pay(conn, "f1", 5000, start + timedelta(hours=2), status="failed")
    pay(conn, "pend", 5000, start + timedelta(hours=3), status="pending")
    org = revenue.snapshot(conn)["org"]
    assert org["cash_net"] == 0 and org["failed_count"] == 1 and org["pending_count"] == 1
    assert db.scalar(conn, "SELECT COUNT(*) FROM attributions") == 0
    pay(conn, "pend", 5000, start + timedelta(hours=5), status="succeeded", key="wh:pend:ok")          # later succeeds
    assert revenue.snapshot(conn)["org"]["cash_net"] == 500000


def test_duplicate_webhook_does_not_change_any_total(conn):
    make_closer(conn, "amy")
    start = attended_call(conn, "c", 5, "Closed won")
    pay(conn, "t1", 2500, start + timedelta(hours=1))
    before = revenue.snapshot(conn)
    _, new_same_key, _ = pay(conn, "t1", 2500, start + timedelta(hours=1))                             # identical redelivery
    _, new_other_key, outcome = pay(conn, "t1", 2500, start + timedelta(hours=1), key="wh:t1:second")  # new webhook id, same transaction
    after = revenue.snapshot(conn)
    assert new_same_key is False and new_other_key is True
    assert outcome["result"]["action"] == "duplicate transaction ignored"
    assert json.dumps(before["org"], sort_keys=True) == json.dumps(after["org"], sort_keys=True)
    assert db.scalar(conn, "SELECT COUNT(*) FROM payments") == 1
    assert db.scalar(conn, "SELECT COUNT(*) FROM deliveries WHERE duplicate=1") == 1


def test_payment_without_any_call_goes_to_the_visible_unattributed_bucket(conn):
    pay(conn, "lonely", 500, NOW - timedelta(days=2))
    snap = revenue.snapshot(conn)
    assert snap["org"]["cash_net"] == 50000 and snap["org"]["unattributed_net"] == 50000 and snap["org"]["attributed_net"] == 0
    row = db.one(conn, "SELECT rule, explanation FROM attributions")
    assert row["rule"] == "unattributed" and "No sales call" in row["explanation"]


def test_fallback_to_last_attended_call_is_marked_and_respects_the_window(conn):
    make_closer(conn, "amy")
    start = attended_call(conn, "c", 10, "Follow-up required")
    pay(conn, "near", 1000, start + timedelta(days=2))
    pay(conn, "far", 1000, start + timedelta(days=45), contact=CONTACT)
    rules = {r["transaction_id"]: r["rule"] for r in db.rows(conn, "SELECT p.transaction_id, a.rule FROM payments p JOIN attributions a ON a.payment_id=p.id")}
    assert rules == {"near": "fallback_last_attended_call", "far": "unattributed"}


def test_money_parsing_and_bad_payloads_fail_visibly(conn):
    assert revenue.parse_cents("$1,000.50") == 100050 and revenue.parse_cents(1000) == 100000 and revenue.parse_cents("abc") is None
    _, _, outcome = events.record(conn, source="test", type="payment.received", payload={"amount": 10, "contact_id": "c1"}, idempotency_key="bad1")
    assert outcome["status"] == "failed" and "transaction id" in outcome["error"]
    assert db.scalar(conn, "SELECT COUNT(*) FROM payments") == 0


def test_events_table_is_append_only(conn):
    import sqlite3

    import pytest
    events.append(conn, source="test", type="x", payload={}, idempotency_key="k1")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("UPDATE events SET type='y'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("DELETE FROM events")


# ---------------------------------------------------------------- the seeded demo dataset

def test_seed_meets_the_demo_minimums(seeded_template):
    counts = seeded_template[1]
    assert counts["closers"] >= 5 and counts["leads"] >= 20 and counts["applications"] >= 10
    assert counts["conversations"] >= 15 and counts["appointments"] >= 10 and 200 <= counts["dial_contacts"] <= 500


def test_dashboard_cash_matches_an_independent_recomputation_from_raw_events(seeded):
    """Recompute net cash straight from the event log with none of the projection code."""
    seen, gross, refunds = set(), 0, 0
    for row in db.rows(seeded, "SELECT payload FROM events WHERE type='payment.received' ORDER BY id"):
        p = json.loads(row["payload"])
        if p["transaction_id"] in seen or p["status"] != "succeeded":
            continue
        seen.add(p["transaction_id"])
        cents = round(float(p["amount"]) * 100)
        if p["kind"] == "refund":
            refunds += cents
        else:
            gross += cents
    org = revenue.snapshot(seeded)["org"]
    assert (org["cash_gross"], org["refunds"], org["cash_net"]) == (gross, refunds, gross - refunds)
    assert org["attributed_net"] + org["unattributed_net"] == org["cash_net"]


def test_every_cash_payment_is_attributed_exactly_once(seeded):
    cash = db.scalar(seeded, "SELECT COUNT(*) FROM payments WHERE status='succeeded'")
    assert db.scalar(seeded, "SELECT COUNT(*) FROM attributions") == cash
    snap = revenue.snapshot(seeded)
    assert sum(c["cash_net"] for c in snap["calls"]) == snap["org"]["attributed_net"]
    assert sum(c["cash_net"] for c in snap["closers"]) == snap["org"]["attributed_net"]
    assert sum(l["cash_net"] for l in snap["leads"]) == snap["org"]["cash_net"]


def test_replaying_the_event_log_reproduces_every_number(seeded):
    before = revenue.snapshot(seeded)
    events.replay(seeded)
    after = revenue.snapshot(seeded)
    strip = lambda snap: json.dumps({"org": snap["org"], "closers": [{k: v for k, v in c.items() if k != "id"} for c in snap["closers"]],   # noqa: E731
                                     "leads": [(l["ext_id"], l["cash_net"], l["appointments"], l["calls"]) for l in snap["leads"]]}, sort_keys=True)
    assert strip(before) == strip(after)


def test_seeded_reconciliation_lists_only_the_injected_mismatch_and_pulling_it_fixes_the_difference(seeded):
    recon = revenue.reconciliation(seeded)
    assert [m["kind"] for m in recon["mismatches"]] == ["Missing in OS"] and "INJECTED" in recon["mismatches"][0]["reason"]
    assert recon["difference"] == -recon["mismatches"][0]["amount_cents"]
    assert recon["duplicate_deliveries"] >= 1 and recon["duplicate_transactions"] >= 1
    assert revenue.pull_missing_from_processor(seeded) == 1
    after = revenue.reconciliation(seeded)
    assert after["difference"] == 0 and after["mismatches"] == []
    assert revenue.pull_missing_from_processor(seeded) == 0                      # idempotent


def test_date_range_filter_limits_payments_and_appointments(seeded):
    everything = revenue.snapshot(seeded)["org"]
    recent = revenue.snapshot(seeded, date_from="2026-11-20", date_to="2026-11-30")["org"]
    assert 0 < recent["cash_gross"] < everything["cash_gross"]
    assert recent["appointments"]["booked"] < everything["appointments"]["booked"]
