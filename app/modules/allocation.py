"""Module 2b: closer allocation. Every decision stores its inputs, every candidate with scores, and the reason."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

from .. import clock, config, db, events
from . import calendar, revenue


def _performance(conn: sqlite3.Connection) -> dict:
    """Closer performance comes from Module 3 (real dispositions and cash), never from typed-in numbers."""
    snap = revenue.snapshot(conn)
    team_by_grade: dict[str, dict] = {}
    for c in snap["closers"]:
        for grade, stats in c["by_grade"].items():
            slot = team_by_grade.setdefault(grade, {"attended": 0, "won": 0})
            slot["attended"] += stats["attended"]
            slot["won"] += stats["won"]
    best_cash = max([c["cash_per_attended_call"] or 0 for c in snap["closers"]] or [0])
    return {"closers": {c["id"]: c for c in snap["closers"]}, "team_by_grade": team_by_grade,
            "team_rate": (snap["org"]["deals"] / snap["org"]["calls_attended"]) if snap["org"]["calls_attended"] else 0.0,
            "best_cash_per_call": best_cash}


def _close_rate_feature(perf: dict, closer_id: int, grade: str, min_sample: int) -> tuple[float, str, bool]:
    stats = perf["closers"].get(closer_id)
    in_grade = (stats or {}).get("by_grade", {}).get(grade, {"attended": 0, "won": 0})
    if in_grade["attended"] >= min_sample:
        rate = in_grade["won"] / in_grade["attended"]
        return rate, f"closes {rate:.0%} of {grade}-grade calls ({in_grade['won']}/{in_grade['attended']})", False
    if stats and stats["calls_attended"] >= min_sample:
        rate = stats["deals"] / stats["calls_attended"]
        return rate, (f"only {in_grade['attended']} {grade}-grade calls (under the minimum of {min_sample}), so the "
                      f"overall close rate of {rate:.0%} ({stats['deals']}/{stats['calls_attended']}) is used"), True
    team = perf["team_by_grade"].get(grade, {"attended": 0, "won": 0})
    rate = team["won"] / team["attended"] if team["attended"] >= min_sample else perf["team_rate"]
    attended = stats["calls_attended"] if stats else 0
    return rate, (f"only {attended} attended calls in total (under the minimum of {min_sample}), so the team "
                  f"average of {rate:.0%} is used instead of treating a handful of calls as proof"), True


def build_candidates(conn: sqlite3.Connection, grade: str, business_type: str | None, now: datetime,
                     exclude: tuple[int, ...] = (), ignore_grade: bool = False) -> list[dict]:
    policy = config.load("allocation")
    perf = _performance(conn)
    min_sample = int(policy["min_sample_calls"])
    last_assigned = {r["chosen_closer_id"]: r["last"] for r in db.rows(
        conn, "SELECT chosen_closer_id, MAX(id) AS last FROM allocation_decisions WHERE chosen_closer_id IS NOT NULL"
              " GROUP BY chosen_closer_id")}
    out = []
    for closer in db.rows(conn, "SELECT * FROM closers ORDER BY id"):
        specs = db.unj(closer["specialisations"], [])
        free, total = calendar.capacity(conn, closer, now)
        rate, rate_basis, small = _close_rate_feature(perf, closer["id"], grade, min_sample)
        stats = perf["closers"].get(closer["id"]) or {}
        cash = stats.get("cash_per_attended_call") or 0
        excluded = None
        if closer["id"] in exclude:
            excluded = "excluded for this decision (being reassigned away from this closer)"
        elif not closer["active"]:
            excluded = "inactive"
        elif closer.get("unavailable_until") and clock.parse(closer["unavailable_until"]) > now and free == 0:
            excluded = f"unavailable: {closer.get('unavailable_reason') or 'out of office'} until {closer['unavailable_until'][:16].replace('T', ' ')} UTC"
        elif not ignore_grade and grade not in db.unj(closer["grades"], []):
            excluded = f"does not take {grade}-grade leads"
        elif free == 0:
            excluded = f"calendar full: no free slot under the daily cap of {closer['daily_cap']} in the next {policy['booking_horizon_days']} days"
        spec_score = 1.0 if business_type and business_type in specs else 0.5 if "generalist" in specs else 0.0
        out.append({
            "closer_id": closer["id"], "closer_key": closer["key"], "name": closer["name"],
            "eligible": excluded is None, "excluded_reason": excluded,
            "features": {
                "grade_close_rate": round(rate, 4),
                "cash_per_call": round(cash / perf["best_cash_per_call"], 4) if perf["best_cash_per_call"] else 0.0,
                "specialisation": spec_score,
                "capacity": round(free / total, 4) if total else 0.0,
            },
            "notes": {
                "grade_close_rate": rate_basis,
                "cash_per_call": f"${cash / 100:,.0f} net cash per attended call",
                "specialisation": (f"specialises in {business_type}" if spec_score == 1.0 else
                                   "generalist" if spec_score == 0.5 else f"no {business_type or 'matching'} specialisation"),
                "capacity": f"{free} of {total} bookable slots free",
            },
            "small_sample": small, "free_slots": free, "last_assigned": last_assigned.get(closer["id"], 0),
        })
    return out


def rank(candidates: list[dict], strategy: str, weights: dict) -> tuple[list[dict], str]:
    """Score and order the eligible candidates. Pure function of its inputs, so a stored decision can be replayed."""
    policy = config.load("allocation")
    eligible = [c for c in candidates if c["eligible"]]
    for c in candidates:
        c["score"] = round(sum(weights.get(k, 0) * v for k, v in c["features"].items()), 4)
    used = strategy
    scores = {c["score"] for c in eligible}
    if strategy == "round_robin" or (len(eligible) > 1 and len(scores) == 1):
        used = policy["fallback_strategy"] if strategy != "round_robin" else "round_robin"
        ordered = sorted(eligible, key=lambda c: (c["last_assigned"], c["closer_id"]))
    else:
        ordered = sorted(eligible, key=lambda c: (-c["score"], c["last_assigned"], c["closer_id"]))
    return ordered, used


def replay_decision(decision: dict) -> int | None:
    """Re-run a stored decision from its recorded inputs. Must return the closer the engine tried first."""
    inputs = db.unj(decision["inputs"], {})
    candidates = db.unj(decision["candidates"], [])
    ordered, _ = rank(candidates, inputs.get("strategy", "round_robin"), inputs.get("weights", {}))
    return ordered[0]["closer_id"] if ordered else None


def _record(conn, *, application_id, lead_id, strategy, inputs, candidates, chosen, outcome, reason, appointment,
            override_of=None, decided_by="engine", trigger="application") -> dict:
    policy = config.load("allocation")
    cur = conn.execute(
        "INSERT INTO allocation_decisions(application_id, lead_id, created_at, strategy, policy_version, inputs, candidates,"
        " chosen_closer_id, outcome, reason, appointment_ext_id, override_of, decided_by, trigger) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (application_id, lead_id, clock.now_iso(), strategy, policy["version"], db.j(inputs), db.j(candidates),
         chosen["closer_id"] if chosen else None, outcome, reason, appointment["ext_id"] if appointment else None,
         override_of, decided_by, trigger))
    if chosen:
        conn.execute("UPDATE leads SET assigned_closer_id=? WHERE id=?", (chosen["closer_id"], lead_id))
    decision = db.one(conn, "SELECT * FROM allocation_decisions WHERE id=?", (cur.lastrowid,))
    events.append(conn, source="os.allocation", type="allocation.decided",
                  idempotency_key=f"allocation:{decision['id']}:{decision['created_at']}",
                  payload={"decision_id": decision["id"], "lead_id": lead_id, "outcome": outcome, "strategy": strategy,
                           "closer": chosen["closer_key"] if chosen else None,
                           "appointment_id": appointment["ext_id"] if appointment else None})
    return decision


def _queue(conn, lead_id: int, application_id: int | None, queue: str, reason: str) -> None:
    open_entry = db.one(conn, "SELECT id FROM waiting_queue WHERE lead_id=? AND queue=? AND status='waiting'", (lead_id, queue))
    if not open_entry:
        conn.execute("INSERT INTO waiting_queue(lead_id, application_id, queue, reason, created_at) VALUES(?,?,?,?,?)",
                     (lead_id, application_id, queue, reason, clock.now_iso()))


def allocate(conn: sqlite3.Connection, *, lead_id: int, grade: str, score: float | None = None,
             business_type: str | None = None, application_id: int | None = None, exclude: tuple[int, ...] = (),
             trigger: str = "application", preferred_start: datetime | None = None, replaces: str | None = None,
             set_by: str = "application", label: str = "MOCKED") -> dict:
    """Route one graded lead: pick the best eligible closer, book a slot atomically, or queue with a reason."""
    policy = config.load("allocation")
    now = clock.now()
    route = policy["routes"].get(grade) or policy["routes"]["Review"]
    with db.tx(conn):
        if route["action"] != "book":
            _queue(conn, lead_id, application_id, route["queue"], route["reason"])
            inputs = {"grade": grade, "score": score, "business_type": business_type, "strategy": "none", "weights": {},
                      "at": clock.iso(now)}
            return _record(conn, application_id=application_id, lead_id=lead_id, strategy="none", inputs=inputs,
                           candidates=[], chosen=None, outcome=f"queued:{route['queue']}", reason=route["reason"],
                           appointment=None, trigger=trigger)
        strategy = route["strategy"]
        weights = policy["strategies"][strategy]["weights"]
        candidates = build_candidates(conn, grade, business_type, now, exclude)
        ordered, used = rank(candidates, strategy, weights)
        inputs = {"grade": grade, "score": score, "business_type": business_type, "strategy": strategy,
                  "weights": weights, "min_sample_calls": policy["min_sample_calls"], "at": clock.iso(now),
                  "strategy_used": used, "excluded_closers": list(exclude)}
        appointment, chosen, attempts = None, None, []
        for candidate in ordered:
            closer = db.one(conn, "SELECT * FROM closers WHERE id=?", (candidate["closer_id"],))
            slots = calendar.free_slots(conn, closer, now)
            if preferred_start and preferred_start in slots:
                slots = [preferred_start] + [s for s in slots if s != preferred_start]
            for start in slots[:4]:
                try:
                    appointment = calendar.book(conn, lead_id=lead_id, closer_id=closer["id"], start=start,
                                                set_by=set_by, replaces=replaces, label=label)
                    chosen = candidate
                    break
                except calendar.BookingError as exc:
                    attempts.append(f"{candidate['name']} {clock.iso(start)}: {exc}")
            if appointment:
                break
        inputs["booking_attempts_failed"] = attempts
        excluded = [f"{c['name']} ({c['excluded_reason']})" for c in candidates if not c["eligible"]]
        if not chosen:
            reason = ("No eligible closer has a free slot. " + ("Excluded: " + "; ".join(excluded) + ". " if excluded else "")
                      + "The lead is in the waiting queue and will be retried.")
            _queue(conn, lead_id, application_id, "no_capacity", reason)
            return _record(conn, application_id=application_id, lead_id=lead_id, strategy=used, inputs=inputs,
                           candidates=candidates, chosen=None, outcome="queued:no_capacity", reason=reason,
                           appointment=None, trigger=trigger)
        notes = chosen["notes"]
        if used == "round_robin" and strategy != "round_robin":
            how = f"The {strategy} scores could not separate the candidates, so the round-robin fallback picked the least recently assigned closer"
        elif used == "round_robin":
            how = "Round robin: least recently assigned eligible closer"
        else:
            parts = [notes[k] for k, w in sorted(weights.items(), key=lambda kv: -kv[1]) if w > 0]
            how = f"Highest {strategy.replace('_', ' ')} score ({chosen['score']:.2f}) of {len(ordered)} eligible closers: " + "; ".join(parts)
        if ordered[0]["closer_id"] != chosen["closer_id"]:
            how += f". First choice {ordered[0]['name']} had no bookable slot at booking time"
        reason = f"{chosen['name']} for this {grade}-grade lead. {how}."
        if excluded:
            reason += " Excluded: " + "; ".join(excluded) + "."
        conn.execute("UPDATE waiting_queue SET status='resolved', resolved_at=? WHERE lead_id=? AND status='waiting'",
                     (clock.now_iso(), lead_id))
        return _record(conn, application_id=application_id, lead_id=lead_id, strategy=used, inputs=inputs,
                       candidates=candidates, chosen=chosen, outcome="booked", reason=reason, appointment=appointment,
                       trigger=trigger)


def override(conn: sqlite3.Connection, *, decision_id: int, closer_id: int, by: str, why: str) -> dict:
    """Manager override: move the lead to a named closer. Caps and double-booking rules still apply."""
    now = clock.now()
    with db.tx(conn):
        original = db.one(conn, "SELECT * FROM allocation_decisions WHERE id=?", (decision_id,))
        closer = db.one(conn, "SELECT * FROM closers WHERE id=?", (closer_id,))
        if not original or not closer:
            raise calendar.BookingError("unknown decision or closer")
        slots = calendar.free_slots(conn, closer, now)
        if not slots:
            raise calendar.BookingError(f"{closer['name']} has no free slot under the daily cap; override not applied")
        old = db.one(conn, "SELECT * FROM appointments WHERE ext_id=?", (original["appointment_ext_id"],)) \
            if original["appointment_ext_id"] else None
        movable = old and old["status"] in ("booked", "confirmed") and clock.parse(old["start_utc"]) > now
        preferred = clock.parse(old["start_utc"]) if movable else None
        start = preferred if preferred in slots else slots[0]
        appointment = calendar.book(conn, lead_id=original["lead_id"], closer_id=closer_id, start=start,
                                    set_by="manual_override", replaces=old["ext_id"] if movable else None)
        if movable:
            calendar.set_status(conn, old["ext_id"], "reassigned", note=f"manual override by {by}")
        inputs = db.unj(original["inputs"], {})
        candidates = build_candidates(conn, inputs.get("grade") or "B", inputs.get("business_type"), now, ignore_grade=True)
        rank(candidates, "manual_override", {})          # no weights: a person chose, the scores are recorded as zero
        chosen = next(c for c in candidates if c["closer_id"] == closer_id)
        inputs.update({"strategy": "manual_override", "weights": {}, "at": clock.iso(now)})
        conn.execute("UPDATE waiting_queue SET status='resolved', resolved_at=? WHERE lead_id=? AND status='waiting'",
                     (clock.now_iso(), original["lead_id"]))
        return _record(conn, application_id=original["application_id"], lead_id=original["lead_id"],
                       strategy="manual_override", inputs=inputs, candidates=candidates, chosen=chosen, outcome="booked",
                       reason=f"Manual override by {by}: {why or 'no reason given'}. Engine decision #{decision_id} was replaced.",
                       appointment=appointment, override_of=decision_id, decided_by=by, trigger="manual_override")


def set_unavailable(conn: sqlite3.Connection, closer_id: int, until: datetime | None, why: str = "out of office") -> list[dict]:
    """Mark a closer unavailable (or available again with until=None) and move their affected appointments."""
    now = clock.now()
    moved = []
    with db.tx(conn):
        conn.execute("UPDATE closers SET unavailable_until=?, unavailable_reason=? WHERE id=?",
                     (clock.iso(until) if until else None, why if until else None, closer_id))
        if not until:
            return moved
        affected = db.rows(conn, "SELECT * FROM appointments WHERE closer_id=? AND status IN ('booked','confirmed')"
                                 " AND start_utc>? AND start_utc<? ORDER BY start_utc", (closer_id, clock.iso(now), clock.iso(until)))
        for appt in affected:
            app = db.one(conn, "SELECT * FROM applications WHERE lead_id=? ORDER BY id DESC LIMIT 1", (appt["lead_id"],))
            answers = (db.unj(app["grading"], {}) or {}).get("answers", {}) if app else {}
            decision = allocate(conn, lead_id=appt["lead_id"], grade=(app["grade"] if app and app["grade"] in ("A", "B") else "B"),
                                score=app["score"] if app else None, business_type=answers.get("business_type"),
                                application_id=app["id"] if app else None, exclude=(closer_id,),
                                trigger="closer_unavailable", preferred_start=clock.parse(appt["start_utc"]),
                                replaces=appt["ext_id"], set_by=appt["set_by"])
            calendar.set_status(conn, appt["ext_id"], "reassigned" if decision["outcome"] == "booked" else "cancelled",
                                note=f"closer unavailable: {why}")
            moved.append({"appointment": appt["ext_id"], "lead_id": appt["lead_id"], "decision_id": decision["id"],
                          "outcome": decision["outcome"]})
    return moved


def submit_application(conn: sqlite3.Connection, *, contact: dict, answers: dict, source: str = "form",
                       label: str = "MOCKED", submitted_at: str | None = None, allocate_now: bool = True,
                       use_llm: bool = True) -> dict:
    """The full Module 2 workflow for one application: identify contact, grade, allocate, book. Returns everything."""
    from .. import leads as lead_store
    from . import grading
    started = datetime.now(clock.UTC)
    with db.tx(conn):
        lead = lead_store.resolve(conn, contact, label=label, source=source)
        result = grading.grade(answers, use_llm=use_llm)
        at = submitted_at or clock.now_iso()
        cur = conn.execute(
            "INSERT INTO applications(lead_id, submitted_at, source, answers, grade, score, grading, graded_at, status)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (lead["id"], at, source, db.j(answers), result["grade"], result["score"], db.j(result), clock.now_iso(), "graded"))
        application_id = cur.lastrowid
        events.append(conn, source="os.grading", type="application.graded", label=label,
                      idempotency_key=f"graded:{application_id}:{at}",
                      payload={"application_id": application_id, "contact_id": lead["ext_id"], "grade": result["grade"],
                               "score": result["score"], "rule_version": result["rule_version"],
                               "model_version": result["model_version"]})
        decision = None
        if allocate_now:
            decision = allocate(conn, lead_id=lead["id"], grade=result["grade"], score=result["score"],
                                business_type=result["answers"].get("business_type"), application_id=application_id,
                                label=label)
        elapsed_ms = int((datetime.now(clock.UTC) - started) / timedelta(milliseconds=1))
    appointment = db.one(conn, "SELECT * FROM appointments WHERE ext_id=?", (decision["appointment_ext_id"],)) \
        if decision and decision["appointment_ext_id"] else None
    closer = db.one(conn, "SELECT * FROM closers WHERE id=?", (decision["chosen_closer_id"],)) \
        if decision and decision["chosen_closer_id"] else None
    return {"lead": db.one(conn, "SELECT * FROM leads WHERE id=?", (lead["id"],)), "application_id": application_id,
            "grading": result, "decision": decision, "appointment": appointment, "closer": closer,
            "elapsed_ms": elapsed_ms}
