"""Module 4: outbound campaign engine.

`dial()` is the single choke point for placing a call. It re-checks the emergency stop, campaign state
and every compliance rule immediately before the call is created, and writes an audit row either way.
Campaign calls always go through the simulator; the real provider is only reachable from `place_test_call`.
"""
from __future__ import annotations

import random
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .. import clock, config, db, events, leads
from ..adapters import voice
from . import allocation, grading

IN_FLIGHT = ("dialing", "in_progress")
TRANSITIONS = {
    "queued": {"dialing", "cancelled"},
    "dialing": {"in_progress", "completed", "failed", "cancelled"},
    "in_progress": {"completed", "failed", "cancelled"},
    "completed": set(), "failed": set(), "cancelled": set(),
}
EMERGENCY_KEY = "dialer.emergency_stop"


class InvalidTransition(Exception):
    pass


def check_transition(old: str, new: str) -> None:
    if new not in TRANSITIONS.get(old, set()):
        raise InvalidTransition(f"{old} -> {new} is not allowed")


def emergency_stopped(conn: sqlite3.Connection) -> bool:
    return db.get_setting(conn, EMERGENCY_KEY, "0") == "1"


def campaign_config(campaign: dict) -> dict:
    cfg = dict(config.load("dialer")["defaults"])
    cfg.update(db.unj(campaign["config"], {}) or {})
    return cfg


def _local_window(cfg: dict, tz_name: str, at: datetime) -> tuple[bool, datetime]:
    """Is `at` inside the calling hours in the lead's own time zone, and when does the next window open?"""
    try:
        tz = ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001 - unknown zone: treat as not callable rather than guess
        return False, at + timedelta(days=3650)
    local = at.astimezone(tz)
    sh, sm = map(int, cfg["calling_hours"]["start"].split(":"))
    eh, em = map(int, cfg["calling_hours"]["end"].split(":"))
    opens = local.replace(hour=sh, minute=sm, second=0, microsecond=0)
    closes = local.replace(hour=eh, minute=em, second=0, microsecond=0)
    if opens <= local < closes:
        return True, at
    return False, (opens if local < opens else opens + timedelta(days=1)).astimezone(clock.UTC)


def compliance_check(conn: sqlite3.Connection, campaign: dict, contact: dict, at: datetime) -> dict:
    """Every rule that must hold before a dial. Returns the first failing rule, plus the full list checked."""
    cfg = campaign_config(campaign)
    in_hours, next_open = _local_window(cfg, contact["timezone"], at)
    suppressed = db.one(conn, "SELECT reason FROM suppression_list WHERE phone=?", (contact["phone"],))
    local_time = "unknown zone"
    try:
        local_time = at.astimezone(ZoneInfo(contact["timezone"])).strftime("%H:%M")
    except Exception:  # noqa: BLE001
        pass
    checks = [
        ("emergency_stop", not emergency_stopped(conn), "Emergency stop is active", True),
        ("campaign_running", campaign["status"] == "running", f"Campaign is {campaign['status']}", False),
        ("dnc", not contact["dnc"], "Number is on the do-not-call list", True),
        ("opted_out", not contact["opted_out"] and not suppressed, "Contact has opted out", True),
        ("consent", bool(contact["consent"]) or not cfg.get("require_consent", True), "No recorded consent to call", True),
        ("attempt_limit", contact["attempts"] < int(cfg["max_attempts"]),
         f"Attempt limit reached ({contact['attempts']}/{cfg['max_attempts']})", True),
        ("calling_hours", in_hours, f"Outside calling hours: {local_time} local in {contact['timezone']} "
                                    f"(allowed {cfg['calling_hours']['start']}-{cfg['calling_hours']['end']})", False),
    ]
    passed = [name for name, ok, _, _ in checks if ok]
    for name, ok, detail, permanent in checks:
        if not ok:
            return {"allowed": False, "rule": name, "detail": detail, "permanent": permanent and name != "emergency_stop",
                    "next_open": next_open if name == "calling_hours" else None, "passed": passed}
    return {"allowed": True, "rule": "all_checks_passed", "passed": passed, "permanent": False, "next_open": None,
            "detail": f"Callable: consent on record, not DNC/opted out, attempt {contact['attempts'] + 1} of "
                      f"{cfg['max_attempts']}, {local_time} local in {contact['timezone']}."}


def _audit(conn, campaign_id: int, contact_id: int, at: datetime, decision: str, verdict: dict) -> None:
    conn.execute("INSERT INTO dial_audit(campaign_id, contact_id, at, sim_at, decision, rule, detail, checks) VALUES(?,?,?,?,?,?,?,?)",
                 (campaign_id, contact_id, clock.now_iso(), clock.iso(at), decision, verdict["rule"], verdict["detail"],
                  db.j(verdict["passed"])))


def dial(conn: sqlite3.Connection, campaign_id: int, contact_id: int, at: datetime) -> dict | None:
    """Place one (simulated) call if, and only if, every compliance rule passes right now. Returns the call or None."""
    with db.tx(conn):
        campaign = db.one(conn, "SELECT * FROM campaigns WHERE id=?", (campaign_id,))
        contact = db.one(conn, "SELECT * FROM dial_contacts WHERE id=? AND campaign_id=?", (contact_id, campaign_id))
        if not campaign or not contact or contact["state"] not in ("queued", "retry_wait"):
            return None
        verdict = compliance_check(conn, campaign, contact, at)
        if not verdict["allowed"]:
            _audit(conn, campaign_id, contact_id, at, "blocked", verdict)
            if verdict["permanent"]:
                conn.execute("UPDATE dial_contacts SET state='suppressed', blocked_rule=? WHERE id=?", (verdict["rule"], contact_id))
            elif verdict["next_open"]:
                conn.execute("UPDATE dial_contacts SET next_attempt_at=?, blocked_rule=? WHERE id=?",
                             (clock.iso(verdict["next_open"]), verdict["rule"], contact_id))
            return None
        cfg = config.load("dialer")["simulator"]
        profile = db.unj(contact["profile"], {}) or {}
        qualifies = grading.grade(profile, use_llm=False)["grade"] in ("A", "B") if profile else False
        attempt = contact["attempts"] + 1
        plan = voice.simulator().plan(campaign["seed"], contact_id, attempt, cfg, qualifies)
        _audit(conn, campaign_id, contact_id, at, "dialled", verdict)
        cur = conn.execute(
            "INSERT INTO voice_calls(campaign_id, contact_id, provider, provider_call_id, attempt, state, started_at, plan, data_label)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (campaign_id, contact_id, "simulator", f"{plan['provider_call_id']}_{campaign_id}", attempt, "dialing",
             clock.iso(at), db.j(plan), "SIMULATED"))
        conn.execute("UPDATE dial_contacts SET state='dialing', attempts=?, blocked_rule=NULL, next_attempt_at=NULL WHERE id=?",
                     (attempt, contact_id))
        return db.one(conn, "SELECT * FROM voice_calls WHERE id=?", (cur.lastrowid,))


def _book_from_call(conn, contact: dict, profile: dict, label: str) -> tuple[dict | None, str]:
    """Booking goes through Module 2: same grading rules, same allocation, same caps. The setter cannot bypass them."""
    result = allocation.submit_application(
        conn, contact={"id": contact.get("ext_id") or f"setter_{contact['phone']}", "name": contact["name"],
                       "phone": contact["phone"], "timezone": contact["timezone"]},
        answers=profile, source="AI setter (simulated)" if label == "SIMULATED" else "AI setter", label=label,
        allocate_now=False, use_llm=False)
    lead = result["lead"]
    conn.execute("UPDATE dial_contacts SET lead_id=? WHERE id=?", (lead["id"], contact["id"]))
    grade = result["grading"]["grade"]
    decision = allocation.allocate(
        conn, lead_id=lead["id"], grade=grade if grade in ("A", "B") else "B", score=result["grading"]["score"],
        business_type=result["grading"]["answers"].get("business_type"), application_id=result["application_id"],
        trigger="ai_setter", set_by="ai_setter", label=label)
    if decision["outcome"] != "booked":
        return None, "Qualified, but no closer had capacity. The lead is in the waiting queue; no slot was promised."
    appt = db.one(conn, "SELECT a.*, c.name AS closer_name, c.timezone AS closer_tz FROM appointments a JOIN closers c"
                        " ON c.id=a.closer_id WHERE a.ext_id=?", (decision["appointment_ext_id"],))
    local = clock.parse(appt["start_utc"]).astimezone(ZoneInfo(contact["timezone"]))
    return appt, f"You're booked with {appt['closer_name']} on {local.strftime('%A %d %b at %H:%M')} your time. You'll get a confirmation shortly."


def _finish_call(conn, campaign: dict, call: dict, at: datetime, disposition: str, state: str = "completed",
                 error: str | None = None) -> None:
    cfg = campaign_config(campaign)
    contact = db.one(conn, "SELECT * FROM dial_contacts WHERE id=?", (call["contact_id"],))
    profile = db.unj(contact["profile"], {}) or {}
    appointment, booking_line = None, ""
    if disposition == "appointment_booked":
        appointment, booking_line = _book_from_call(conn, contact, profile, call["data_label"])
        if not appointment:
            disposition = "qualified"
    transcript = voice.render_transcript(disposition, contact, profile, booking_line)
    if disposition == "qualified" and booking_line:
        transcript.append({"role": "system", "text": booking_line})
    answered_at = call["answered_at"]
    talk = (at - clock.parse(answered_at)).total_seconds() if answered_at else 0
    cost = round(talk / 60 * float(config.load("dialer")["cost"]["per_connected_minute_usd"]) * 100, 2)
    check_transition(call["state"], state)
    conn.execute("UPDATE voice_calls SET state=?, ended_at=?, duration_s=?, disposition=?, transcript=?, cost_cents=?,"
                 " error=?, appointment_ext_id=? WHERE id=?",
                 (state, clock.iso(at), int(talk), disposition, db.j(transcript), cost, error,
                  appointment["ext_id"] if appointment else None, call["id"]))
    next_state, next_at = "done", None
    if disposition == "opted_out":
        conn.execute("UPDATE dial_contacts SET opted_out=1 WHERE id=?", (contact["id"],))
        conn.execute("INSERT OR IGNORE INTO suppression_list(phone, reason, added_at) VALUES(?,?,?)",
                     (contact["phone"], "opted out on a call", clock.now_iso()))
    elif contact["attempts"] < int(cfg["max_attempts"]):
        if disposition in cfg["retry_on"]:
            backoff = float(cfg["retry_backoff_minutes"]) * (2 ** (contact["attempts"] - 1))
            next_state, next_at = "retry_wait", at + timedelta(minutes=backoff)
        elif disposition == "callback_requested":
            next_state, next_at = "retry_wait", at + timedelta(minutes=float(cfg["callback_delay_minutes"]))
    conn.execute("UPDATE dial_contacts SET state=?, next_attempt_at=?, last_disposition=? WHERE id=?",
                 (next_state, clock.iso(next_at) if next_at else None, disposition, contact["id"]))
    # AI call outcomes feed the shared event log, so the setter shows up in Module 3 as the setter.
    events.append(conn, source="voice.simulator", type="voice.call.completed", label=call["data_label"],
                  idempotency_key=f"voice:{call['provider_call_id']}", occurred_at=clock.now_iso(),
                  payload={"provider_call_id": call["provider_call_id"], "campaign_id": campaign["id"],
                           "contact_phone": contact["phone"], "attempt": call["attempt"], "disposition": disposition,
                           "duration_s": int(talk), "appointment_id": appointment["ext_id"] if appointment else None})


def tick(conn: sqlite3.Connection, campaign_id: int, at: datetime, dt_seconds: float) -> dict:
    """Advance one campaign to simulated time `at`: finish due calls, then place new ones within pacing and concurrency."""
    placed = 0
    with db.tx(conn):
        campaign = db.one(conn, "SELECT * FROM campaigns WHERE id=?", (campaign_id,))
        if not campaign:
            return {"placed": 0}
        cfg = campaign_config(campaign)
        stopped = emergency_stopped(conn)
        for call in db.rows(conn, "SELECT * FROM voice_calls WHERE campaign_id=? AND state IN ('dialing','in_progress') ORDER BY id",
                            (campaign_id,)):
            plan = db.unj(call["plan"], {})
            started = clock.parse(call["started_at"])
            if stopped or campaign["status"] == "stopped":
                check_transition(call["state"], "cancelled")
                conn.execute("UPDATE voice_calls SET state='cancelled', ended_at=?, error=? WHERE id=?",
                             (clock.iso(at), "hung up by emergency stop", call["id"]))
                conn.execute("UPDATE dial_contacts SET state='done', last_disposition='cancelled' WHERE id=?", (call["contact_id"],))
                continue
            if call["state"] == "dialing":
                if plan["answered"]:
                    if at >= started + timedelta(seconds=plan["ring_s"]):
                        check_transition("dialing", "in_progress")
                        answered = started + timedelta(seconds=plan["ring_s"])
                        conn.execute("UPDATE voice_calls SET state='in_progress', answered_at=? WHERE id=?",
                                     (clock.iso(answered), call["id"]))
                        call = {**call, "state": "in_progress", "answered_at": clock.iso(answered)}
                elif at >= started + timedelta(seconds=plan["talk_s"]):
                    _finish_call(conn, campaign, call, at, plan["disposition"],
                                 "failed" if plan["disposition"] == "failed" else "completed",
                                 "provider error (simulated)" if plan["disposition"] == "failed" else None)
                    continue
            if call["state"] == "in_progress" and at >= clock.parse(call["answered_at"]) + timedelta(seconds=plan["talk_s"]):
                _finish_call(conn, campaign, call, clock.parse(call["answered_at"]) + timedelta(seconds=plan["talk_s"]),
                             plan["disposition"])
        in_flight = db.scalar(conn, "SELECT COUNT(*) FROM voice_calls WHERE campaign_id=? AND state IN ('dialing','in_progress')",
                              (campaign_id,))
        if campaign["status"] == "running" and not stopped:
            credit = min(campaign["dial_credit"] + float(cfg["dials_per_minute"]) * dt_seconds / 60.0,
                         float(cfg["max_concurrency"]))
            room = int(cfg["max_concurrency"]) - in_flight
            budget = max(0, min(int(credit), room))
            if budget:
                due = db.rows(conn, "SELECT id FROM dial_contacts WHERE campaign_id=? AND state IN ('queued','retry_wait')"
                                    " AND (next_attempt_at IS NULL OR next_attempt_at<=?) ORDER BY (state='retry_wait') DESC, id LIMIT ?",
                              (campaign_id, clock.iso(at), budget * 4))
                for row in due:
                    if placed >= budget:
                        break
                    if dial(conn, campaign_id, row["id"], at):
                        placed += 1
            credit -= placed
            in_flight += placed
            remaining = db.scalar(conn, "SELECT COUNT(*) FROM dial_contacts WHERE campaign_id=? AND state IN ('queued','retry_wait','dialing')",
                                  (campaign_id,))
            status = campaign["status"]
            if remaining == 0 and in_flight == 0:
                status = "completed"
            conn.execute("UPDATE campaigns SET dial_credit=?, peak_concurrency=MAX(peak_concurrency, ?), sim_now=?, status=?,"
                         " finished_at=CASE WHEN ?='completed' THEN ? ELSE finished_at END WHERE id=?",
                         (credit, in_flight, clock.iso(at), status, status, clock.now_iso(), campaign_id))
        elif campaign["status"] in ("paused",) and in_flight:
            conn.execute("UPDATE campaigns SET sim_now=? WHERE id=?", (clock.iso(at), campaign_id))
    return {"placed": placed}


def stats(conn: sqlite3.Connection, campaign_id: int) -> dict:
    """Live dashboard numbers. Every figure is a count over call and contact rows, nothing is cached or invented."""
    campaign = db.one(conn, "SELECT * FROM campaigns WHERE id=?", (campaign_id,))
    if not campaign:
        return {}
    contact_states = {r["state"]: r["n"] for r in db.rows(
        conn, "SELECT state, COUNT(*) AS n FROM dial_contacts WHERE campaign_id=? GROUP BY state", (campaign_id,))}
    call_states = {r["state"]: r["n"] for r in db.rows(
        conn, "SELECT state, COUNT(*) AS n FROM voice_calls WHERE campaign_id=? GROUP BY state", (campaign_id,))}
    dispositions = {r["disposition"]: r["n"] for r in db.rows(
        conn, "SELECT disposition, COUNT(*) AS n FROM voice_calls WHERE campaign_id=? AND disposition IS NOT NULL GROUP BY disposition",
        (campaign_id,))}
    blocked = {r["rule"]: r["n"] for r in db.rows(
        conn, "SELECT rule, COUNT(DISTINCT contact_id) AS n FROM dial_audit WHERE campaign_id=? AND decision='blocked' GROUP BY rule",
        (campaign_id,))}
    agg = db.one(conn, "SELECT COUNT(*) AS dials, SUM(state='completed' AND answered_at IS NOT NULL AND disposition!='voicemail') AS connected,"
                       " AVG(CASE WHEN answered_at IS NOT NULL AND disposition NOT IN ('voicemail') AND state='completed' THEN duration_s END) AS avg_duration,"
                       " SUM(cost_cents) AS cost, SUM(appointment_ext_id IS NOT NULL) AS booked FROM voice_calls WHERE campaign_id=?",
                 (campaign_id,))
    d = lambda *keys: sum(dispositions.get(k, 0) for k in keys)  # noqa: E731
    total = sum(contact_states.values())
    sim_now = clock.parse(campaign["sim_now"]) if campaign["sim_now"] else None
    sim_started = clock.parse(campaign["sim_started"]) if campaign["sim_started"] else None
    sim_minutes = (sim_now - sim_started).total_seconds() / 60 if sim_now and sim_started else 0
    in_progress = call_states.get("dialing", 0) + call_states.get("in_progress", 0)
    return {
        "campaign_id": campaign_id, "name": campaign["name"], "status": campaign["status"], "label": campaign["data_label"],
        "emergency_stop": emergency_stopped(conn),
        "total": total, "queued": contact_states.get("queued", 0) + contact_states.get("retry_wait", 0),
        "retry_wait": contact_states.get("retry_wait", 0), "suppressed": contact_states.get("suppressed", 0),
        "done": contact_states.get("done", 0),
        "dials": agg["dials"] or 0, "in_progress": in_progress,
        "completed": call_states.get("completed", 0), "unanswered": d("no_answer", "busy", "voicemail"),
        "failed": call_states.get("failed", 0), "cancelled": call_states.get("cancelled", 0),
        "connected": agg["connected"] or 0, "qualified": d("qualified", "appointment_booked"),
        "booked": agg["booked"] or 0, "avg_duration_s": round(agg["avg_duration"] or 0),
        "concurrency": in_progress, "peak_concurrency": campaign["peak_concurrency"],
        "errors": call_states.get("failed", 0), "est_cost_usd": round((agg["cost"] or 0) / 100, 2),
        "dispositions": dispositions, "blocked": blocked,
        "sim_clock": sim_now.astimezone(ZoneInfo("America/New_York")).strftime("%H:%M:%S ET") if sim_now else None,
        "sim_minutes": round(sim_minutes, 1),
        "sim_dials_per_minute": round((agg["dials"] or 0) / sim_minutes, 1) if sim_minutes > 0.5 else None,
        "config": campaign_config(campaign),
    }


# ---------------------------------------------------------------- campaign management

FIRST = ["Ava", "Ben", "Carla", "Dev", "Elena", "Farid", "Grace", "Hugo", "Isla", "Jon", "Kira", "Leo", "Mina", "Noah",
         "Omar", "Pia", "Quinn", "Rosa", "Sam", "Tara", "Uma", "Vik", "Wren", "Xavi", "Yara", "Zane"]
LAST = ["Abbott", "Barnes", "Castro", "Dalton", "Ellis", "Flores", "Grant", "Hale", "Ivers", "Jensen", "Klein", "Lopez",
        "Moreno", "Nash", "Ortiz", "Pruitt", "Quist", "Reyes", "Stone", "Tran", "Usher", "Vance", "Webb", "Young"]
# Area codes per zone. Every number uses the 555-0100..0199 block, which is reserved for fiction, so no
# simulated contact can ever correspond to a real subscriber line.
ZONES = [("America/New_York", ["212", "646", "718", "917", "347"], 0.40), ("America/Chicago", ["312", "773", "872"], 0.25),
         ("America/Denver", ["303", "720"], 0.10), ("America/Los_Angeles", ["415", "213", "310", "628"], 0.25)]
PROBLEMS = ["Lead flow is inconsistent and we are stuck at the same revenue.", "We are losing deals on sales calls.",
            "I am the bottleneck and can't scale past my own calendar.", "Churn is eating new sales.", "Not sure yet."]


def create_campaign(conn: sqlite3.Connection, name: str, contacts: int | None = None, overrides: dict | None = None,
                    seed: int | None = None) -> int:
    """Create a SIMULATED campaign with a deterministic synthetic lead list (fictional 555-01xx numbers)."""
    sim = config.load("dialer")["simulator"]
    seed = sim["seed"] if seed is None else seed
    count = max(1, min(int(contacts or sim["contacts"]), 500))
    rng = random.Random(seed)
    per_zone: dict[str, int] = {}
    with db.tx(conn):
        cur = conn.execute("INSERT INTO campaigns(name, config, created_at, seed, data_label) VALUES(?,?,?,?,?)",
                           (name, db.j(overrides or {}), clock.now_iso(), seed, "SIMULATED"))
        campaign_id = cur.lastrowid
        for i in range(count):
            roll, acc, zone = rng.random(), 0.0, ZONES[-1]
            for z in ZONES:
                acc += z[2]
                if roll <= acc:
                    zone = z
                    break
            tier = rng.random()
            if tier < 0.25:
                profile = {"business_type": rng.choice(["coaching", "consulting", "agency"]), "monthly_revenue": rng.choice([30000, 45000, 60000, 90000]),
                           "budget": rng.choice([8000, 10000, 15000]), "timeline": rng.choice(["asap", "30_days"]), "decision_maker": "yes"}
            elif tier < 0.55:
                profile = {"business_type": rng.choice(["agency", "ecommerce", "saas", "coaching"]), "monthly_revenue": rng.choice([12000, 18000, 25000]),
                           "budget": rng.choice([5000, 6000, 8000]), "timeline": rng.choice(["30_days", "90_days", "asap"]), "decision_maker": rng.choice(["yes", "shared"])}
            else:
                profile = {"business_type": rng.choice(["local_service", "other", "ecommerce"]), "monthly_revenue": rng.choice([2000, 4000, 6000]),
                           "budget": rng.choice([500, 1500, 3000]), "timeline": rng.choice(["90_days", "exploring"]), "decision_maker": rng.choice(["yes", "no"])}
            profile["problem"] = rng.choice(PROBLEMS)
            flags = rng.random()
            n = per_zone.get(zone[0], 0)
            per_zone[zone[0]] = n + 1
            phone = f"+1{zone[1][(n // 100) % len(zone[1])]}55501{n % 100:02d}"
            conn.execute(
                "INSERT INTO dial_contacts(campaign_id, ext_id, name, phone, timezone, consent, dnc, opted_out, profile)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (campaign_id, f"sim_c{campaign_id}_{i + 1:04d}", f"{rng.choice(FIRST)} {rng.choice(LAST)}",
                 phone, zone[0], 0 if 0.04 <= flags < 0.06 else 1, 1 if flags < 0.04 else 0, 1 if 0.06 <= flags < 0.08 else 0,
                 db.j(profile)))
    return campaign_id


def start(conn: sqlite3.Connection, campaign_id: int) -> None:
    with db.tx(conn):
        campaign = db.one(conn, "SELECT * FROM campaigns WHERE id=?", (campaign_id,))
        if not campaign or campaign["status"] in ("completed", "stopped"):
            return
        if not campaign["sim_started"]:
            # The simulated day starts at 10:45 Eastern, so Pacific leads (07:45) are held until 08:00 their time.
            today = clock.now().astimezone(ZoneInfo("America/New_York"))
            sim_start = clock.iso(today.replace(hour=10, minute=45, second=0, microsecond=0))
            conn.execute("UPDATE campaigns SET sim_started=?, sim_now=?, started_at=? WHERE id=?",
                         (sim_start, sim_start, clock.now_iso(), campaign_id))
        conn.execute("UPDATE campaigns SET status='running' WHERE id=?", (campaign_id,))


def pause(conn: sqlite3.Connection, campaign_id: int) -> None:
    conn.execute("UPDATE campaigns SET status='paused' WHERE id=? AND status='running'", (campaign_id,))


def emergency_stop(conn: sqlite3.Connection, active: bool = True) -> None:
    """The kill switch. Checked inside dial() before every single call, so it takes effect on the very next dial."""
    with db.tx(conn):
        db.set_setting(conn, EMERGENCY_KEY, "1" if active else "0")
        if active:
            conn.execute("UPDATE campaigns SET status='stopped', finished_at=? WHERE status IN ('running','paused')",
                         (clock.now_iso(),))
            for call in db.rows(conn, "SELECT id, contact_id FROM voice_calls WHERE state IN ('dialing','in_progress') AND provider='simulator'"):
                conn.execute("UPDATE voice_calls SET state='cancelled', ended_at=?, error='hung up by emergency stop' WHERE id=?",
                             (clock.now_iso(), call["id"]))
                conn.execute("UPDATE dial_contacts SET state='done', last_disposition='cancelled' WHERE id=?", (call["contact_id"],))
        events.append(conn, source="os.dialer", type="dialer.emergency_stop", idempotency_key=f"estop:{active}:{clock.now_iso()}",
                      payload={"active": active})


def enqueue_contact(conn: sqlite3.Connection, contact: dict, label: str) -> dict:
    """Add a GHL contact to the workflow-fed campaign queue. It is only ever dialled by the simulator, after compliance checks."""
    with db.tx(conn):
        campaign = db.one(conn, "SELECT * FROM campaigns WHERE name='GHL workflow queue'")
        if not campaign:
            cur = conn.execute("INSERT INTO campaigns(name, config, created_at, seed, data_label) VALUES(?,?,?,?,?)",
                               ("GHL workflow queue", "{}", clock.now_iso(), 11, "SIMULATED"))
            campaign = db.one(conn, "SELECT * FROM campaigns WHERE id=?", (cur.lastrowid,))
        phone = leads.normalise_phone(contact.get("phone"))
        if not phone:
            return {"action": "rejected", "reason": "contact has no phone number"}
        existing = db.one(conn, "SELECT * FROM dial_contacts WHERE campaign_id=? AND phone=?", (campaign["id"], phone))
        if existing:
            return {"action": "already queued", "campaign_id": campaign["id"], "contact_id": existing["id"]}
        suppressed = db.one(conn, "SELECT 1 FROM suppression_list WHERE phone=?", (phone,))
        cur = conn.execute(
            "INSERT INTO dial_contacts(campaign_id, ext_id, name, phone, timezone, consent, dnc, opted_out, profile) VALUES(?,?,?,?,?,?,?,?,?)",
            (campaign["id"], contact.get("id"), contact.get("name") or "Unknown", phone, contact.get("timezone") or "America/New_York",
             1 if contact.get("consent") else 0, 1 if contact.get("dnd") else 0, 1 if suppressed else 0,
             db.j(contact.get("profile") or {})))
        row = db.one(conn, "SELECT * FROM dial_contacts WHERE id=?", (cur.lastrowid,))
        verdict = compliance_check(conn, {**campaign, "status": "running"}, row, clock.now())
        return {"action": "queued", "campaign_id": campaign["id"], "contact_id": row["id"],
                "callable_now": verdict["allowed"], "compliance": verdict["detail"],
                "note": "Queued for the SIMULATED dialler only. No real call is placed to workflow contacts."}


def capacity_estimate(overrides: dict | None = None) -> dict:
    """The 20k/day arithmetic. Every output is derived from the stated inputs; none of it is a measurement."""
    cfg = config.load("dialer")
    p = dict(cfg["capacity_defaults"])
    for key, value in (overrides or {}).items():
        if key in p and value not in (None, ""):
            try:
                p[key] = float(value)
            except (TypeError, ValueError):
                pass
    cost = cfg["cost"]
    dials_per_hour = p["dials_per_day"] / p["window_hours"]
    dials_per_minute = dials_per_hour / 60
    avg_seconds = p["connect_rate"] * (p["ring_seconds"] + p["avg_connected_seconds"]) + (1 - p["connect_rate"]) * p["avg_unanswered_seconds"]
    avg_concurrency = dials_per_minute / 60 * avg_seconds
    peak = avg_concurrency * p["peak_factor"]
    lines = int(peak) + (0 if peak == int(peak) else 1)
    extra_lines = max(0, lines - int(cost["retell_included_lines"]))
    connected_minutes = p["dials_per_day"] * p["connect_rate"] * p["avg_connected_seconds"] / 60
    return {
        "inputs": p, "dials_per_hour": round(dials_per_hour), "dials_per_minute": round(dials_per_minute, 1),
        "avg_seconds_per_dial": round(avg_seconds, 1), "avg_concurrency": round(avg_concurrency, 1),
        "peak_concurrency": round(peak, 1), "lines_needed": lines, "included_lines": cost["retell_included_lines"],
        "extra_lines": extra_lines, "extra_line_cost_month": extra_lines * cost["retell_extra_line_usd_month"],
        "connected_calls_per_day": round(p["dials_per_day"] * p["connect_rate"]),
        "connected_minutes_per_day": round(connected_minutes),
        "usage_cost_per_day": round(connected_minutes * cost["per_connected_minute_usd"], 2),
        "per_minute": cost["per_connected_minute_usd"],
        "ghl_api_writes_low": round(p["dials_per_day"] * 3), "ghl_api_writes_high": round(p["dials_per_day"] * 5),
    }


# ---------------------------------------------------------------- real provider: one authorised test call

def place_test_call(conn: sqlite3.Connection) -> dict:
    """Place ONE real call through Retell to TEST_CALL_NUMBER. Refuses under emergency stop or if not configured."""
    provider = voice.retell()
    if not provider:
        raise RuntimeError("Retell key not found (~/.retell/key).")
    settings = config.load("dialer").get("providers", {}).get("retell", {})
    if not settings.get("test_calls_enabled", False):
        raise RuntimeError(settings.get("status_note") or "Retell test calls are switched off in config/dialer.yaml.")
    if emergency_stopped(conn):
        raise RuntimeError("Emergency stop is active. Clear it before placing a test call.")
    data = provider.place_test_call(first_name="there")
    call_id = str(data.get("call_id") or "")
    if not call_id:
        raise RuntimeError("Retell did not return a call id.")
    with db.tx(conn):
        conn.execute("INSERT INTO voice_calls(provider, provider_call_id, attempt, state, started_at, data_label) VALUES(?,?,?,?,?,?)",
                     ("retell", call_id, 1, "dialing", clock.now_iso(), "LIVE"))
        events.append(conn, source="voice.retell", type="voice.test_call.placed", label="LIVE",
                      idempotency_key=f"retell:placed:{call_id}", payload={"provider_call_id": call_id, "to": "TEST_CALL_NUMBER"})
    return db.one(conn, "SELECT * FROM voice_calls WHERE provider_call_id=?", (call_id,))


def refresh_test_call(conn: sqlite3.Connection, call_row_id: int) -> dict | None:
    """Poll Retell for a real test call and record its outcome. A qualified, booked call goes through Module 2 allocation."""
    row = db.one(conn, "SELECT * FROM voice_calls WHERE id=? AND provider='retell'", (call_row_id,))
    provider = voice.retell()
    if not row or not provider or row["state"] in ("completed", "failed", "cancelled"):
        return row
    mapped = voice.map_retell_call(provider.get_call(row["provider_call_id"]))
    with db.tx(conn):
        if mapped["state"] in ("dialing", "in_progress"):
            if mapped["state"] != row["state"]:
                conn.execute("UPDATE voice_calls SET state=?, answered_at=COALESCE(answered_at, ?) WHERE id=?",
                             (mapped["state"], clock.now_iso(), row["id"]))
            return db.one(conn, "SELECT * FROM voice_calls WHERE id=?", (row["id"],))
        appointment_ext, transcript = None, mapped["transcript"]
        if mapped["disposition"] == "appointment_booked" and mapped["qualified"]:
            analysis = mapped["analysis"]
            # The test number itself is never stored: the lead is a fixed placeholder contact.
            profile = {"monthly_revenue": analysis.get("monthly_revenue"), "problem": analysis.get("main_problem")}
            result = allocation.submit_application(conn, contact={"id": "retell_test_contact", "name": "Retell test call"},
                                                   answers=profile, source="AI setter (Retell test call)", label="LIVE",
                                                   allocate_now=False, use_llm=False)
            decision = allocation.allocate(conn, lead_id=result["lead"]["id"], grade="B", score=result["grading"]["score"],
                                           application_id=result["application_id"], trigger="ai_setter", set_by="ai_setter",
                                           label="LIVE")
            appointment_ext = decision["appointment_ext_id"]
            transcript = transcript + [{"role": "system", "text": f"Module 2 allocation: {decision['reason']}"}]
        started = clock.parse_loose(mapped["start_ms"])
        ended = clock.parse_loose(mapped["end_ms"]) or clock.now()
        conn.execute("UPDATE voice_calls SET state=?, disposition=?, answered_at=?, ended_at=?, duration_s=?, transcript=?,"
                     " cost_cents=?, appointment_ext_id=?, plan=? WHERE id=?",
                     (mapped["state"], mapped["disposition"], clock.iso(started) if started and mapped["answered"] else None,
                      clock.iso(ended), mapped["duration_s"], db.j(transcript), mapped["cost_cents"] or 0, appointment_ext,
                      db.j({"analysis": mapped["analysis"], "summary": mapped["summary"]}), row["id"]))
        events.append(conn, source="voice.retell", type="voice.call.completed", label="LIVE",
                      idempotency_key=f"voice:{row['provider_call_id']}",
                      payload={"provider_call_id": row["provider_call_id"], "disposition": mapped["disposition"],
                               "duration_s": mapped["duration_s"], "appointment_id": appointment_ext})
    return db.one(conn, "SELECT * FROM voice_calls WHERE id=?", (row["id"],))


# ---------------------------------------------------------------- real provider: ElevenLabs browser conversations

def sync_elevenlabs(conn: sqlite3.Connection) -> dict:
    """Pull the agent's conversations from ElevenLabs into the call log (LIVE). Idempotent: one row per
    conversation id, and a conversation is only booked once, when it first arrives complete."""
    provider = voice.elevenlabs()
    if not provider:
        return {"configured": False, "new": 0, "updated": 0, "booked": 0}
    new = updated = booked = 0
    for item in provider.list_conversations():
        conversation_id = str(item.get("conversation_id") or "")
        if not conversation_id:
            continue
        row = db.one(conn, "SELECT * FROM voice_calls WHERE provider_call_id=?", (conversation_id,))
        if row and row["state"] in ("completed", "failed", "cancelled"):
            continue                                   # already final: never processed twice
        mapped = voice.map_elevenlabs_conversation(provider.get_conversation(conversation_id))
        started = clock.parse_loose(mapped["start_unix"] or item.get("start_time_unix_secs")) or clock.now()
        with db.tx(conn):
            if not row:
                conn.execute("INSERT INTO voice_calls(provider, provider_call_id, attempt, state, started_at, answered_at, data_label)"
                             " VALUES(?,?,?,?,?,?,?)", ("elevenlabs", conversation_id, 1, "in_progress", clock.iso(started),
                                                        clock.iso(started), "LIVE"))
                row = db.one(conn, "SELECT * FROM voice_calls WHERE provider_call_id=?", (conversation_id,))
                new += 1
            if mapped["state"] == "in_progress":
                continue
            appointment_ext, transcript, disposition = None, list(mapped["transcript"]), mapped["disposition"]
            if disposition == "appointment_booked" and (mapped["qualified"] or mapped["booked_ok"]):
                data = mapped["data"]
                name = (mapped["first_name"] or "Browser caller").strip()[:60] or "Browser caller"
                result = allocation.submit_application(
                    conn, contact={"id": f"elevenlabs_{conversation_id}", "name": f"{name} (live browser call)"},
                    answers={"monthly_revenue": data.get("monthly_revenue"), "problem": data.get("main_problem")},
                    source="AI setter (ElevenLabs live browser call)", label="LIVE", allocate_now=False, use_llm=False)
                grade = result["grading"]["grade"]
                decision = allocation.allocate(conn, lead_id=result["lead"]["id"], grade=grade if grade in ("A", "B") else "B",
                                               score=result["grading"]["score"], application_id=result["application_id"],
                                               trigger="ai_setter", set_by="ai_setter", label="LIVE")
                appointment_ext = decision["appointment_ext_id"]
                said = data.get("booked_slot")
                transcript.append({"role": "system", "text": (f"The agent told the caller: {said}. " if said else "")
                                   + f"Module 2 allocation: {decision['reason']}"})
                if appointment_ext:
                    booked += 1
                else:
                    disposition = "qualified"
            if disposition == "opted_out":
                transcript.append({"role": "system", "text": "Opt-out recorded. Browser calls have no phone number to suppress."})
            duration = int(mapped["duration_s"] or 0)
            conn.execute("UPDATE voice_calls SET state=?, disposition=?, ended_at=?, duration_s=?, transcript=?, appointment_ext_id=?,"
                         " plan=? WHERE id=?",
                         (mapped["state"], disposition, clock.iso(started + timedelta(seconds=duration)), duration,
                          db.j(transcript), appointment_ext, db.j({"analysis": mapped["data"], "summary": mapped["summary"]}), row["id"]))
            events.append(conn, source="voice.elevenlabs", type="voice.call.completed", label="LIVE",
                          idempotency_key=f"voice:elevenlabs:{conversation_id}",
                          payload={"provider_call_id": conversation_id, "disposition": disposition, "duration_s": duration,
                                   "appointment_id": appointment_ext, "channel": "browser"})
            updated += 1
    db.set_setting(conn, "elevenlabs.last_sync", clock.now_iso())
    return {"configured": True, "new": new, "updated": updated, "booked": booked}


# ---------------------------------------------------------------- background engine

class Engine:
    """Drives running campaigns on a simulated clock. One thread, its own DB connection."""

    def __init__(self):
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="dialer-engine", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)

    def _run(self) -> None:
        conn = db.connect()
        last = time.monotonic()
        last_poll = 0.0
        while not self._stop.is_set():
            time.sleep(0.4)
            now = time.monotonic()
            real_dt, last = min(now - last, 2.0), now
            poll_every = float(config.load("dialer").get("providers", {}).get("elevenlabs", {}).get("poll_seconds", 30))
            if now - last_poll >= poll_every:
                last_poll = now
                try:
                    sync_elevenlabs(conn)
                except Exception as exc:  # noqa: BLE001 - provider hiccup: try again on the next poll
                    print(f"elevenlabs sync failed: {type(exc).__name__}")
            try:
                speed = float(config.load("dialer")["simulator"]["speed"])
                for campaign in db.rows(conn, "SELECT * FROM campaigns WHERE status IN ('running','paused','stopped') AND sim_now IS NOT NULL"):
                    if campaign["status"] != "running":
                        flying = db.scalar(conn, "SELECT COUNT(*) FROM voice_calls WHERE campaign_id=? AND state IN ('dialing','in_progress')",
                                           (campaign["id"],))
                        if not flying:
                            continue
                    cspeed = float((db.unj(campaign["config"], {}) or {}).get("speed") or speed)
                    sim_dt = real_dt * cspeed
                    tick(conn, campaign["id"], clock.parse(campaign["sim_now"]) + timedelta(seconds=sim_dt), sim_dt)
            except Exception:  # noqa: BLE001 - the engine must survive a bad tick
                import traceback
                traceback.print_exc()
        conn.close()


engine = Engine()
