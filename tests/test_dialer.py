"""Module 4: every compliance rule must stop a call from being placed, and the engine must respect its limits."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app import clock, config, db
from app.adapters import voice
from app.modules import dialer
from tests.conftest import make_closer

ET = ZoneInfo("America/New_York")
MIDDAY = datetime(2026, 11, 30, 12, 0, tzinfo=ET)          # 12:00 ET = 09:00 PT: inside hours everywhere seeded


def campaign(conn, contacts=20, **overrides):
    cid = dialer.create_campaign(conn, "test", contacts, overrides or None, seed=3)
    conn.execute("UPDATE campaigns SET status='running', sim_now=?, sim_started=? WHERE id=?", (clock.iso(MIDDAY), clock.iso(MIDDAY), cid))
    conn.execute("UPDATE dial_contacts SET consent=1, dnc=0, opted_out=0, timezone='America/New_York' WHERE campaign_id=?", (cid,))
    return cid


def first_contact(conn, cid):
    return db.one(conn, "SELECT * FROM dial_contacts WHERE campaign_id=? ORDER BY id LIMIT 1", (cid,))


def calls(conn):
    return db.scalar(conn, "SELECT COUNT(*) FROM voice_calls")


def assert_blocked(conn, cid, contact_id, at, rule):
    assert dialer.dial(conn, cid, contact_id, at) is None
    assert calls(conn) == 0, "a blocked call must never be placed"
    audit = db.one(conn, "SELECT * FROM dial_audit WHERE contact_id=? ORDER BY id DESC LIMIT 1", (contact_id,))
    assert audit["decision"] == "blocked" and audit["rule"] == rule


def test_allowed_dial_places_a_call_and_writes_an_audit_row(conn):
    cid = campaign(conn)
    contact = first_contact(conn, cid)
    call = dialer.dial(conn, cid, contact["id"], MIDDAY)
    assert call["state"] == "dialing" and call["data_label"] == "SIMULATED" and call["provider"] == "simulator"
    audit = db.one(conn, "SELECT * FROM dial_audit WHERE contact_id=?", (contact["id"],))
    assert audit["decision"] == "dialled" and "consent" in audit["checks"] and "calling_hours" in audit["checks"]


def test_no_call_outside_calling_hours_in_the_leads_own_time_zone(conn):
    cid = campaign(conn)
    contact = first_contact(conn, cid)
    conn.execute("UPDATE dial_contacts SET timezone='America/Los_Angeles' WHERE id=?", (contact["id"],))
    early = datetime(2026, 11, 30, 10, 45, tzinfo=ET)                       # 07:45 in Los Angeles
    assert_blocked(conn, cid, contact["id"], early, "calling_hours")
    row = db.one(conn, "SELECT * FROM dial_contacts WHERE id=?", (contact["id"],))
    assert row["state"] == "queued"                                         # deferred, not dropped
    assert clock.parse(row["next_attempt_at"]) == datetime(2026, 11, 30, 8, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
    late = datetime(2026, 11, 30, 23, 30, tzinfo=ET)                        # 20:30 in Los Angeles
    assert_blocked(conn, cid, contact["id"], late, "calling_hours")
    assert dialer.dial(conn, cid, contact["id"], datetime(2026, 11, 30, 11, 5, tzinfo=ET)) is not None    # 08:05 PT: allowed


def test_no_call_to_dnc_number(conn):
    cid = campaign(conn)
    contact = first_contact(conn, cid)
    conn.execute("UPDATE dial_contacts SET dnc=1 WHERE id=?", (contact["id"],))
    assert_blocked(conn, cid, contact["id"], MIDDAY, "dnc")
    assert db.one(conn, "SELECT state FROM dial_contacts WHERE id=?", (contact["id"],))["state"] == "suppressed"


def test_no_call_to_opted_out_contact_or_suppressed_number(conn):
    cid = campaign(conn)
    rows = db.rows(conn, "SELECT * FROM dial_contacts WHERE campaign_id=? ORDER BY id LIMIT 2", (cid,))
    conn.execute("UPDATE dial_contacts SET opted_out=1 WHERE id=?", (rows[0]["id"],))
    conn.execute("INSERT INTO suppression_list(phone, reason, added_at) VALUES(?,?,?)", (rows[1]["phone"], "opted out earlier", clock.now_iso()))
    assert_blocked(conn, cid, rows[0]["id"], MIDDAY, "opted_out")
    assert_blocked(conn, cid, rows[1]["id"], MIDDAY, "opted_out")


def test_no_call_without_consent(conn):
    cid = campaign(conn)
    contact = first_contact(conn, cid)
    conn.execute("UPDATE dial_contacts SET consent=0 WHERE id=?", (contact["id"],))
    assert_blocked(conn, cid, contact["id"], MIDDAY, "consent")


def test_no_call_above_the_attempt_limit(conn):
    cid = campaign(conn, max_attempts=2)
    contact = first_contact(conn, cid)
    conn.execute("UPDATE dial_contacts SET attempts=2, state='retry_wait' WHERE id=?", (contact["id"],))
    assert_blocked(conn, cid, contact["id"], MIDDAY, "attempt_limit")


def test_no_call_after_emergency_stop_and_in_flight_calls_are_hung_up(conn):
    cid = campaign(conn)
    rows = db.rows(conn, "SELECT id FROM dial_contacts WHERE campaign_id=? ORDER BY id LIMIT 3", (cid,))
    live = dialer.dial(conn, cid, rows[0]["id"], MIDDAY)
    dialer.emergency_stop(conn, True)
    assert db.one(conn, "SELECT state, error FROM voice_calls WHERE id=?", (live["id"],))["state"] == "cancelled"
    assert db.one(conn, "SELECT status FROM campaigns WHERE id=?", (cid,))["status"] == "stopped"
    before = calls(conn)
    assert dialer.dial(conn, cid, rows[1]["id"], MIDDAY) is None
    conn.execute("UPDATE campaigns SET status='running' WHERE id=?", (cid,))          # even if someone flips the campaign back on
    assert dialer.dial(conn, cid, rows[2]["id"], MIDDAY) is None
    for step in range(1, 30):
        dialer.tick(conn, cid, MIDDAY + timedelta(seconds=30 * step), 30)
    assert calls(conn) == before, "no call may be placed while the emergency stop is active"
    assert db.one(conn, "SELECT rule FROM dial_audit WHERE contact_id=? ORDER BY id DESC LIMIT 1", (rows[2]["id"],))["rule"] == "emergency_stop"
    with pytest.raises(RuntimeError):
        dialer.place_test_call(conn)                                                   # the real provider is blocked too (and not configured in tests)


def test_paused_or_draft_campaign_places_no_calls(conn):
    cid = campaign(conn)
    conn.execute("UPDATE campaigns SET status='paused' WHERE id=?", (cid,))
    assert dialer.dial(conn, cid, first_contact(conn, cid)["id"], MIDDAY) is None
    dialer.tick(conn, cid, MIDDAY + timedelta(minutes=5), 300)
    assert calls(conn) == 0


def test_pacing_and_concurrency_limits_hold_on_every_tick(conn):
    make_closer(conn, "amy", cap=50, end="23:00")
    cid = campaign(conn, contacts=200, dials_per_minute=30, max_concurrency=8)
    peak, at = 0, MIDDAY
    for _ in range(240):                                         # 20 simulated minutes in 5-second ticks
        at += timedelta(seconds=5)
        dialer.tick(conn, cid, at, 5)
        in_flight = db.scalar(conn, "SELECT COUNT(*) FROM voice_calls WHERE state IN ('dialing','in_progress')")
        peak = max(peak, in_flight)
        assert in_flight <= 8
    placed = calls(conn)
    assert 0 < placed <= 30 * 20 + 8                              # never faster than the pacing allows
    assert peak == 8                                              # and the concurrency ceiling was the binding limit
    assert db.one(conn, "SELECT peak_concurrency FROM campaigns WHERE id=?", (cid,))["peak_concurrency"] <= 8


def test_full_simulated_campaign_completes_within_all_limits(conn):
    for key in ("amy", "bob"):
        make_closer(conn, key, cap=4, end="23:00")
    cid = dialer.create_campaign(conn, "full run", 200, {"dials_per_minute": 60, "max_concurrency": 40}, seed=7)
    dialer.start(conn, cid)
    at = clock.parse(db.one(conn, "SELECT sim_now FROM campaigns WHERE id=?", (cid,))["sim_now"])
    for _ in range(2000):
        at += timedelta(seconds=15)
        dialer.tick(conn, cid, at, 15)
        if db.one(conn, "SELECT status FROM campaigns WHERE id=?", (cid,))["status"] == "completed":
            break
    stats = dialer.stats(conn, cid)
    assert stats["status"] == "completed" and stats["in_progress"] == 0 and stats["queued"] == 0
    assert stats["total"] == 200 and stats["dials"] > 200 and stats["connected"] > 0 and stats["booked"] > 0
    assert stats["peak_concurrency"] <= 40
    cfg = stats["config"]
    assert db.scalar(conn, "SELECT MAX(attempts) FROM dial_contacts WHERE campaign_id=?", (cid,)) <= cfg["max_attempts"]
    # Nobody flagged DNC / opted out before the campaign / without consent was ever called.
    assert db.scalar(conn, """SELECT COUNT(*) FROM voice_calls v JOIN dial_contacts c ON c.id=v.contact_id
                              WHERE c.dnc=1 OR c.consent=0 OR c.blocked_rule IN ('dnc','consent')""") == 0
    assert db.scalar(conn, "SELECT COUNT(*) FROM voice_calls v JOIN dial_contacts c ON c.id=v.contact_id WHERE c.blocked_rule='opted_out'") == 0
    # Every call started inside the lead's local calling hours.
    for row in db.rows(conn, "SELECT v.started_at, c.timezone FROM voice_calls v JOIN dial_contacts c ON c.id=v.contact_id"):
        local = clock.parse(row["started_at"]).astimezone(ZoneInfo(row["timezone"])).strftime("%H:%M")
        assert "08:00" <= local < "20:00"
    # Nobody was called again after opting out on a call.
    for row in db.rows(conn, "SELECT contact_id, MAX(attempt) AS last FROM voice_calls WHERE disposition='opted_out' GROUP BY contact_id"):
        assert db.scalar(conn, "SELECT MAX(attempt) FROM voice_calls WHERE contact_id=?", (row["contact_id"],)) == row["last"]
    assert set(stats["dispositions"]) <= set(voice.DISPOSITIONS)
    # Bookings went through Module 2: real appointments, set by the setter, within closer caps, one per slot.
    booked = db.rows(conn, "SELECT a.* FROM voice_calls v JOIN appointments a ON a.ext_id=v.appointment_ext_id")
    assert len(booked) == stats["booked"] and all(a["set_by"] == "ai_setter" for a in booked)
    assert db.scalar(conn, "SELECT MAX(n) FROM (SELECT COUNT(*) AS n FROM appointments GROUP BY closer_id, start_utc)") == 1
    assert db.scalar(conn, "SELECT MAX(n) FROM (SELECT COUNT(*) AS n FROM appointments GROUP BY closer_id, substr(start_utc, 1, 10))") <= 4
    assert db.scalar(conn, "SELECT COUNT(*) FROM events WHERE type='voice.call.completed'") == stats["dials"] - stats["cancelled"]


def test_retry_backoff_and_opt_out_suppression(conn):
    cid = campaign(conn, contacts=200, max_attempts=3, retry_backoff_minutes=15)
    at = MIDDAY
    for _ in range(120):
        at += timedelta(seconds=10)
        dialer.tick(conn, cid, at, 10)
    retry = db.one(conn, "SELECT c.*, v.ended_at FROM dial_contacts c JOIN voice_calls v ON v.contact_id=c.id WHERE c.state='retry_wait' AND c.attempts=1"
                         " AND c.last_disposition IN ('no_answer','busy','voicemail','failed') LIMIT 1")
    assert retry is not None
    assert clock.parse(retry["next_attempt_at"]) - clock.parse(retry["ended_at"]) == timedelta(minutes=15)
    before = calls(conn)
    assert dialer.dial(conn, cid, retry["id"], clock.parse(retry["next_attempt_at"])) is not None      # second attempt allowed when due
    assert calls(conn) == before + 1
    opted = db.one(conn, "SELECT c.* FROM dial_contacts c WHERE c.last_disposition='opted_out' LIMIT 1")
    if opted:                                                         # depends on the seeded outcome mix
        assert db.one(conn, "SELECT 1 FROM suppression_list WHERE phone=?", (opted["phone"],))
        assert opted["state"] == "done"


def test_call_state_machine_rejects_illegal_transitions():
    dialer.check_transition("queued", "dialing")
    dialer.check_transition("dialing", "in_progress")
    dialer.check_transition("in_progress", "completed")
    for old, new in (("completed", "dialing"), ("queued", "completed"), ("cancelled", "in_progress"), ("failed", "completed")):
        with pytest.raises(dialer.InvalidTransition):
            dialer.check_transition(old, new)


def test_simulator_is_deterministic_and_uses_only_fictional_numbers(conn):
    first = dialer.create_campaign(conn, "a", 250, seed=7)
    second = dialer.create_campaign(conn, "b", 250, seed=7)
    rows = lambda cid: [(r["name"], r["phone"], r["timezone"], r["dnc"], r["consent"]) for r in  # noqa: E731
                        db.rows(conn, "SELECT * FROM dial_contacts WHERE campaign_id=? ORDER BY id", (cid,))]
    assert rows(first) == rows(second)
    phones = [r[1] for r in rows(first)]
    assert len(set(phones)) == 250 and all(p[5:10] == "55501" for p in phones)       # +1AAA 555 01xx: reserved for fiction
    cfg = config.load("dialer")["simulator"]
    assert voice.simulator().plan(7, 1, 1, cfg, True) == voice.simulator().plan(7, 1, 1, cfg, True)


def test_real_adapter_can_only_ever_target_the_test_number():
    import inspect
    signature = inspect.signature(voice.RetellVoice.place_test_call)
    assert not any("number" in name or name in ("to", "phone") for name in signature.parameters)
    assert "to_number\": config.test_call_number()" in inspect.getsource(voice.RetellVoice.place_test_call)
    assert not hasattr(voice.ElevenLabsVoice, "place_call") and not hasattr(voice.ElevenLabsVoice, "place_test_call")


def test_capacity_estimate_matches_the_arithmetic():
    est = dialer.capacity_estimate()
    assert est["dials_per_hour"] == 2000 and est["dials_per_minute"] == 33.3
    expected_seconds = 0.30 * (14 + 150) + 0.70 * 30
    assert est["avg_seconds_per_dial"] == round(expected_seconds, 1)
    assert est["avg_concurrency"] == round(20000 / 10 / 3600 * expected_seconds, 1)
    assert 40 <= est["lines_needed"] <= 60
    assert est["extra_lines"] == est["lines_needed"] - 20 and est["extra_line_cost_month"] == est["extra_lines"] * 8
    assert dialer.capacity_estimate({"dials_per_day": "40000"})["dials_per_hour"] == 4000


def test_provider_payloads_map_onto_the_13_dispositions():
    retell = voice.map_retell_call({"call_status": "ended", "disconnection_reason": "user_hangup", "transcript": "Agent: hi",
                                    "call_analysis": {"custom_analysis_data": {"setter_outcome": "appointment_booked", "qualified": True}},
                                    "duration_ms": 184000})
    assert (retell["state"], retell["disposition"], retell["qualified"], retell["duration_s"]) == ("completed", "appointment_booked", True, 184)
    assert voice.map_retell_call({"call_status": "ended", "disconnection_reason": "dial_no_answer"})["disposition"] == "no_answer"
    assert voice.map_retell_call({"call_status": "ongoing"})["state"] == "in_progress"
    eleven = voice.map_elevenlabs_conversation({
        "status": "done", "metadata": {"call_duration_secs": 97, "start_time_unix_secs": 1796040000},
        "transcript": [{"role": "agent", "message": "Hi there"}, {"role": "user", "message": "Not interested, remove me."}],
        "analysis": {"data_collection_results": {"setter_outcome": {"value": "opted_out"}, "qualified": {"value": False}},
                     "evaluation_criteria_results": {"qualified_and_booked": {"result": "failure"}}}})
    assert (eleven["state"], eleven["disposition"], eleven["duration_s"], eleven["qualified"]) == ("completed", "opted_out", 97, False)
    assert voice.map_elevenlabs_conversation({"status": "processing"})["state"] == "in_progress"
    assert voice.map_elevenlabs_conversation({})["disposition"] is None                       # unknown shape: never crashes, never guesses
    for outcome in ("appointment_booked", "callback_requested", "not_interested", "unqualified", "opted_out", "human_escalation", "voicemail", "no_conversation", ""):
        assert voice.setter_disposition(outcome, False, True) in voice.DISPOSITIONS
    assert len(voice.DISPOSITIONS) == 13


class FakeElevenLabs:
    """Stands in for the ElevenLabs API: two finished browser conversations and one still being analysed."""

    def __init__(self):
        self.detail_calls = 0

    def list_conversations(self, page_size=30):
        return [{"conversation_id": "conv_booked"}, {"conversation_id": "conv_optout"}, {"conversation_id": "conv_processing"}]

    def get_conversation(self, conversation_id):
        self.detail_calls += 1
        base = {"metadata": {"call_duration_secs": 212, "start_time_unix_secs": 1796040000},
                "transcript": [{"role": "agent", "message": "Hi Alex, is now a good time?"}, {"role": "user", "message": "Yes. We do about 40k a month."}]}
        if conversation_id == "conv_booked":
            return {**base, "status": "done", "conversation_initiation_client_data": {"dynamic_variables": {"first_name": "Alex"}},
                    "analysis": {"transcript_summary": "Qualified and booked.",
                                 "data_collection_results": {"setter_outcome": {"value": "appointment_booked"}, "qualified": {"value": True},
                                                             "booked_slot": {"value": "Tuesday 3pm"}, "monthly_revenue": {"value": "40000"},
                                                             "main_problem": {"value": "Inconsistent lead flow"}},
                                 "evaluation_criteria_results": {"qualified_and_booked": {"result": "success"}}}}
        if conversation_id == "conv_optout":
            return {**base, "status": "done", "analysis": {"data_collection_results": {"setter_outcome": {"value": "opted_out"}, "qualified": {"value": False}}}}
        return {**base, "status": "processing"}


def test_elevenlabs_sync_is_live_labelled_deduped_and_books_through_module_2(conn, monkeypatch):
    make_closer(conn, "amy", cap=5, end="23:00")
    fake = FakeElevenLabs()
    monkeypatch.setattr(voice, "elevenlabs", lambda: fake)
    first = dialer.sync_elevenlabs(conn)
    assert first == {"configured": True, "new": 3, "updated": 2, "booked": 1}
    rows = {r["provider_call_id"]: r for r in db.rows(conn, "SELECT * FROM voice_calls")}
    assert all(r["data_label"] == "LIVE" and r["provider"] == "elevenlabs" and r["campaign_id"] is None for r in rows.values())
    assert rows["conv_booked"]["disposition"] == "appointment_booked" and rows["conv_booked"]["duration_s"] == 212
    assert rows["conv_optout"]["disposition"] == "opted_out" and rows["conv_processing"]["state"] == "in_progress"
    appointment = db.one(conn, "SELECT a.*, l.name, l.data_label FROM appointments a JOIN leads l ON l.id=a.lead_id WHERE a.ext_id=?",
                         (rows["conv_booked"]["appointment_ext_id"],))
    assert appointment["set_by"] == "ai_setter" and appointment["data_label"] == "LIVE" and appointment["name"].startswith("Alex")
    assert db.scalar(conn, "SELECT COUNT(*) FROM allocation_decisions WHERE trigger='ai_setter'") == 1
    second = dialer.sync_elevenlabs(conn)                                   # run again: nothing is processed or booked twice
    assert (second["new"], second["updated"], second["booked"]) == (0, 0, 0)
    assert fake.detail_calls == 4                                            # 3 on the first sync, then only the unfinished one
    assert db.scalar(conn, "SELECT COUNT(*) FROM voice_calls") == 3 and db.scalar(conn, "SELECT COUNT(*) FROM appointments") == 1
    assert db.scalar(conn, "SELECT COUNT(*) FROM events WHERE type='voice.call.completed'") == 2


def test_elevenlabs_sync_does_nothing_when_not_configured(conn):
    assert dialer.sync_elevenlabs(conn) == {"configured": False, "new": 0, "updated": 0, "booked": 0}
