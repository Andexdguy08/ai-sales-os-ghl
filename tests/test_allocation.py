import threading
from datetime import timedelta

import pytest

from app import clock, db
from app.modules import allocation, calendar, grading
from tests.conftest import NOW, make_closer, make_lead

A_ECOM = {"business_type": "ecommerce", "monthly_revenue": 80000, "budget": 12000, "timeline": "asap", "decision_maker": "yes",
          "problem": "Stuck at $80k a month, losing margin now.", "goal": "Reach $150k a month this quarter."}
B_COACH = {"business_type": "coaching", "monthly_revenue": 12000, "budget": 5000, "timeline": "30 days", "decision_maker": "yes",
           "problem": "Stuck at 8 clients.", "goal": "15 clients."}


def submit(conn, n, answers, **kw):
    return allocation.submit_application(conn, contact={"id": f"t_{n}", "name": f"Test {n}", "email": f"t{n}@example.com"},
                                         answers=answers, use_llm=False, **kw)


# ---------------------------------------------------------------- engine on the seeded data

def test_a_grade_lead_goes_to_best_performing_specialist_with_full_decision_record(seeded):
    result = submit(seeded, 1, A_ECOM)
    decision = result["decision"]
    assert result["grading"]["grade"] == "A" and decision["outcome"] == "booked"
    assert result["closer"]["key"] == "maya"                      # best A-grade close rate and an ecommerce specialist
    candidates = db.unj(decision["candidates"])
    assert len(candidates) == 5 and all("features" in c and "score" in c for c in candidates)
    excluded = {c["closer_key"]: c["excluded_reason"] for c in candidates if not c["eligible"]}
    assert "does not take A-grade leads" in excluded["tom"] and "does not take A-grade leads" in excluded["sofia"]
    assert "Maya Chen" in decision["reason"] and decision["policy_version"]
    assert result["appointment"]["status"] == "booked" and result["appointment"]["set_by"] == "application"


def test_decision_replay_returns_the_same_closer(seeded):
    decision = submit(seeded, 2, A_ECOM)["decision"]
    assert allocation.replay_decision(decision) == decision["chosen_closer_id"]


def test_small_sample_is_flagged_and_falls_back(seeded):
    decision = submit(seeded, 3, B_COACH)["decision"]
    sofia = next(c for c in db.unj(decision["candidates"]) if c["closer_key"] == "sofia")
    assert sofia["small_sample"] is True
    assert "team average" in sofia["notes"]["grade_close_rate"] or "overall close rate" in sofia["notes"]["grade_close_rate"]


def test_unavailable_closer_is_excluded_and_next_closer_is_booked(seeded):
    maya = db.one(seeded, "SELECT * FROM closers WHERE key='maya'")
    allocation.set_unavailable(seeded, maya["id"], NOW + timedelta(days=10), "holiday")
    result = submit(seeded, 4, A_ECOM)
    assert result["closer"]["key"] != "maya" and result["decision"]["outcome"] == "booked"
    excluded = next(c for c in db.unj(result["decision"]["candidates"]) if c["closer_key"] == "maya")
    assert not excluded["eligible"] and "unavailable" in excluded["excluded_reason"]


def test_closer_becoming_unavailable_moves_their_upcoming_appointments(seeded):
    result = submit(seeded, 5, A_ECOM)
    old = result["appointment"]
    moved = allocation.set_unavailable(seeded, result["closer"]["id"], NOW + timedelta(days=10), "sick")
    assert any(m["appointment"] == old["ext_id"] and m["outcome"] == "booked" for m in moved)
    assert db.one(seeded, "SELECT status FROM appointments WHERE ext_id=?", (old["ext_id"],))["status"] == "reassigned"
    replacement = db.one(seeded, "SELECT * FROM appointments WHERE replaces_ext_id=?", (old["ext_id"],))
    assert replacement["closer_id"] != result["closer"]["id"] and replacement["status"] == "booked"
    assert db.scalar(seeded, "SELECT COUNT(*) FROM appointments WHERE lead_id=? AND status IN ('booked','confirmed')", (result["lead"]["id"],)) == 1


def test_reassignment_keeps_the_same_time_when_the_new_closer_is_free_then(conn):
    first = make_closer(conn, "first", end="23:00", specs=("coaching",))
    make_closer(conn, "second", end="23:00")
    lead = make_lead(conn, "keep_time")
    old = calendar.book(conn, lead_id=lead["id"], closer_id=first["id"], start=calendar.free_slots(conn, first, NOW)[2])
    allocation.set_unavailable(conn, first["id"], NOW + timedelta(days=9), "sick")
    new = db.one(conn, "SELECT * FROM appointments WHERE replaces_ext_id=?", (old["ext_id"],))
    assert new["start_utc"] == old["start_utc"] and new["closer_id"] != first["id"]


def test_manual_override_moves_the_lead_and_is_recorded(seeded):
    result = submit(seeded, 6, A_ECOM)
    priya = db.one(seeded, "SELECT * FROM closers WHERE key='priya'")
    new = allocation.override(seeded, decision_id=result["decision"]["id"], closer_id=priya["id"], by="Sam (manager)", why="existing relationship")
    assert new["strategy"] == "manual_override" and new["decided_by"] == "Sam (manager)" and new["override_of"] == result["decision"]["id"]
    assert new["chosen_closer_id"] == priya["id"]
    assert db.one(seeded, "SELECT status FROM appointments WHERE ext_id=?", (result["appointment"]["ext_id"],))["status"] == "reassigned"
    assert db.one(seeded, "SELECT closer_id FROM appointments WHERE ext_id=?", (new["appointment_ext_id"],))["closer_id"] == priya["id"]


def test_c_d_and_review_grades_are_queued_not_booked(seeded):
    c = submit(seeded, 7, {"business_type": "local gym", "monthly_revenue": 6000, "budget": 3000, "timeline": "90 days",
                           "decision_maker": "yes", "problem": "not sure", "goal": "grow"})
    review = submit(seeded, 8, {"business_type": "consulting"})
    assert c["decision"]["outcome"] == "queued:qualification" and c["appointment"] is None
    assert review["decision"]["outcome"] == "queued:human_review"
    assert db.scalar(seeded, "SELECT COUNT(*) FROM waiting_queue WHERE lead_id=? AND status='waiting'", (c["lead"]["id"],)) == 1


def test_repeat_application_does_not_create_a_duplicate_contact(seeded):
    before = db.scalar(seeded, "SELECT COUNT(*) FROM leads")
    first = allocation.submit_application(seeded, contact={"email": "Repeat@Example.com", "name": "Rae Peat"}, answers=B_COACH, use_llm=False)
    second = allocation.submit_application(seeded, contact={"email": "repeat@example.com ", "name": "Rae Peat"}, answers=A_ECOM, use_llm=False)
    assert first["lead"]["id"] == second["lead"]["id"]
    assert db.scalar(seeded, "SELECT COUNT(*) FROM leads") == before + 1
    assert db.scalar(seeded, "SELECT COUNT(*) FROM applications WHERE lead_id=?", (first["lead"]["id"],)) == 2


def test_strategy_change_in_config_changes_the_outcome_without_code_changes(seeded, config_copy):
    path = config_copy / "allocation.yaml"
    path.write_text(path.read_text().replace("A: {action: book, strategy: performance_weighted}", "A: {action: queue, queue: human_review, reason: \"Policy test.\"}"))
    assert submit(seeded, 9, A_ECOM)["decision"]["outcome"] == "queued:human_review"


# ---------------------------------------------------------------- calendar rules on a bare database

def first_slot(conn, closer):
    return calendar.free_slots(conn, closer, NOW)[0]


def test_round_robin_fallback_when_scores_cannot_separate_candidates(conn):
    make_closer(conn, "one")
    make_closer(conn, "two")
    d = allocation.allocate(conn, lead_id=make_lead(conn, "rr_0")["id"], grade="A", business_type="coaching")
    assert d["strategy"] == "round_robin" and "round-robin fallback" in d["reason"] and d["outcome"] == "booked"


def test_round_robin_strategy_alternates_between_closers(conn, config_copy):
    path = config_copy / "allocation.yaml"
    path.write_text(path.read_text().replace("A: {action: book, strategy: performance_weighted}", "A: {action: book, strategy: round_robin}"))
    make_closer(conn, "one")
    make_closer(conn, "two")
    chosen = [allocation.allocate(conn, lead_id=make_lead(conn, f"rr_{n}")["id"], grade="A")["chosen_closer_id"] for n in range(4)]
    assert chosen[0] != chosen[1] and chosen[:2] == chosen[2:]


def test_full_calendar_sends_the_lead_to_the_next_closer_then_to_the_waiting_queue(conn):
    full = make_closer(conn, "full", cap=1, days=(NOW.weekday(),), specs=("coaching",))
    spare = make_closer(conn, "spare", cap=1, days=(NOW.weekday(),))
    calendar.book(conn, lead_id=make_lead(conn, "x0")["id"], closer_id=full["id"], start=first_slot(conn, full))
    d1 = allocation.allocate(conn, lead_id=make_lead(conn, "x1")["id"], grade="B", business_type="coaching")
    assert d1["chosen_closer_id"] == spare["id"] and d1["outcome"] == "booked"
    reasons = {c["closer_key"]: c["excluded_reason"] for c in db.unj(d1["candidates"])}
    assert "calendar full" in reasons["full"]
    lead2 = make_lead(conn, "x2")
    d2 = allocation.allocate(conn, lead_id=lead2["id"], grade="B", business_type="coaching")
    assert d2["outcome"] == "queued:no_capacity" and d2["chosen_closer_id"] is None
    assert db.one(conn, "SELECT queue FROM waiting_queue WHERE lead_id=?", (lead2["id"],))["queue"] == "no_capacity"


def test_booking_rules_working_hours_cap_and_double_booking(conn):
    closer = make_closer(conn, "c", cap=2, tz="America/New_York")
    slots = calendar.free_slots(conn, closer, NOW)
    a, b, c = (make_lead(conn, k)["id"] for k in "abc")
    calendar.book(conn, lead_id=a, closer_id=closer["id"], start=slots[0])
    with pytest.raises(calendar.BookingError, match="already taken"):
        calendar.book(conn, lead_id=b, closer_id=closer["id"], start=slots[0])
    same_day = [s for s in slots if s.astimezone().date() == slots[0].astimezone().date()]
    calendar.book(conn, lead_id=b, closer_id=closer["id"], start=same_day[1])
    with pytest.raises(calendar.BookingError, match="daily cap"):
        calendar.book(conn, lead_id=c, closer_id=closer["id"], start=same_day[2])
    with pytest.raises(calendar.BookingError, match="working hours"):
        calendar.book(conn, lead_id=c, closer_id=closer["id"], start=slots[0].replace(hour=3))
    assert db.scalar(conn, "SELECT COUNT(*) FROM appointments") == 2


def run_parallel(workers):
    barrier = threading.Barrier(len(workers))
    results = [None] * len(workers)

    def wrap(i, fn):
        connection = db.connect()
        try:
            barrier.wait()
            results[i] = fn(connection)
        except calendar.BookingError as exc:
            results[i] = exc
        finally:
            connection.close()

    threads = [threading.Thread(target=wrap, args=(i, fn)) for i, fn in enumerate(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def test_parallel_bookings_for_the_same_slot_never_double_book(conn):
    closer = make_closer(conn, "solo", cap=10)
    slot = first_slot(conn, closer)
    leads = [make_lead(conn, f"p{i}")["id"] for i in range(12)]
    results = run_parallel([lambda c, lead=lead: calendar.book(c, lead_id=lead, closer_id=closer["id"], start=slot) for lead in leads])
    wins = [r for r in results if isinstance(r, dict)]
    assert len(wins) == 1 and sum(isinstance(r, calendar.BookingError) for r in results) == 11
    assert db.scalar(conn, "SELECT COUNT(*) FROM appointments WHERE closer_id=? AND start_utc=?", (closer["id"], clock.iso(slot))) == 1


def test_parallel_bookings_never_exceed_the_daily_cap(conn):
    closer = make_closer(conn, "capped", cap=2, end="23:00")
    day = first_slot(conn, closer).date()
    slots = [s for s in calendar.free_slots(conn, closer, NOW) if s.date() == day][:5]
    assert len(slots) >= 3
    leads = [make_lead(conn, f"q{i}")["id"] for i in range(len(slots))]
    results = run_parallel([lambda c, lead=lead, s=s: calendar.book(c, lead_id=lead, closer_id=closer["id"], start=s) for lead, s in zip(leads, slots)])
    assert sum(isinstance(r, dict) for r in results) == 2
    assert db.scalar(conn, "SELECT COUNT(*) FROM appointments WHERE closer_id=? AND status='booked'", (closer["id"],)) == 2


def test_parallel_applications_respect_caps_and_slots(conn):
    """Applications arriving at the same moment: capacity is never exceeded and nobody shares a slot."""
    make_closer(conn, "one", cap=2, days=(NOW.weekday(),), end="23:00")
    make_closer(conn, "two", cap=1, days=(NOW.weekday(),), end="23:00")
    answers = {**A_ECOM}

    def apply(n):
        return lambda c: allocation.submit_application(c, contact={"id": f"par_{n}", "name": f"Par {n}"}, answers=answers, use_llm=False)

    results = run_parallel([apply(n) for n in range(8)])
    outcomes = [r["decision"]["outcome"] for r in results]
    assert outcomes.count("booked") == 3 and outcomes.count("queued:no_capacity") == 5
    per_slot = db.rows(conn, "SELECT closer_id, start_utc, COUNT(*) AS n FROM appointments WHERE status='booked' GROUP BY closer_id, start_utc")
    assert all(row["n"] == 1 for row in per_slot)
    per_closer = {r["key"]: r["n"] for r in db.rows(conn, "SELECT c.key, COUNT(*) AS n FROM appointments a JOIN closers c ON c.id=a.closer_id WHERE a.status='booked' GROUP BY c.key")}
    assert per_closer == {"one": 2, "two": 1}


def test_setter_and_application_share_the_same_grading_rules():
    assert grading.grade(A_ECOM, use_llm=False)["grade"] == "A"
