"""Module 3: dispositions, payments, attribution and metrics.

Everything here is derived from the event log. Projections are idempotent and order-independent:
appointment status uses last-write-wins on event time, payments dedupe on transaction id and
attribution is recomputed for the whole lead whenever its calls or payments change.
"""
from __future__ import annotations

import re
import sqlite3
from datetime import timedelta

from .. import clock, config, db, events, leads

FINAL_APPOINTMENT_STATUSES = ("showed", "noshow", "cancelled", "rescheduled", "reassigned", "duplicate")
STATUS_ALIASES = {
    "new": "booked", "booked": "booked", "active": "booked", "confirmed": "confirmed",
    "showed": "showed", "show": "showed", "attended": "showed", "completed": "showed",
    "noshow": "noshow", "no_show": "noshow", "no-show": "noshow", "no show": "noshow",
    "cancelled": "cancelled", "canceled": "cancelled", "invalid": "cancelled",
    "rescheduled": "rescheduled", "reassigned": "reassigned",
}
PAYMENT_STATUS_ALIASES = {
    "succeeded": "succeeded", "success": "succeeded", "successful": "succeeded", "paid": "succeeded",
    "completed": "succeeded", "captured": "succeeded",
    "failed": "failed", "declined": "failed", "error": "failed",
    "pending": "pending", "processing": "pending",
    "refunded": "refunded", "refund": "refunded", "partially_refunded": "refunded",
}


def parse_cents(value) -> int | None:
    """Money of unknown shape ("$1,000.00", 1000, "1000.5") to integer cents. None when it is not a number."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(round(float(value) * 100))
    cleaned = re.sub(r"[^\d.\-]", "", str(value))
    if cleaned in ("", "-", ".", "-."):
        return None
    try:
        return int(round(float(cleaned) * 100))
    except ValueError:
        return None


def normalise_appointment_status(value) -> str | None:
    return STATUS_ALIASES.get(str(value or "").strip().lower())


def map_disposition(raw: str) -> dict:
    wanted = re.sub(r"[^a-z0-9]", "", str(raw or "").lower())
    for label, mapped in config.load("dispositions")["map"].items():
        if re.sub(r"[^a-z0-9]", "", label.lower()) == wanted or mapped["status"].replace("_", "") == wanted:
            return {"label": label, **mapped}
    return {"label": str(raw), "status": "unmapped", "attended": None, "qualified": None, "won": False,
            "attributable": False}


def _lead_for(conn, payload: dict, label: str) -> dict | None:
    contact = dict(payload.get("contact") or {})
    contact.setdefault("id", payload.get("contact_id"))
    if not (contact.get("id") or contact.get("email") or contact.get("phone")):
        return None
    return leads.resolve(conn, contact, label=label, source=payload.get("source"))


# ---------------------------------------------------------------- projections

@events.handler("appointment.booked")
def on_appointment_booked(conn: sqlite3.Connection, event: dict) -> dict:
    p = event["payload"]
    ext_id = str(p["appointment_id"])
    lead = _lead_for(conn, p, event["data_label"])
    closer = leads.closer_by_ref(conn, p.get("closer_key") or p.get("closer"))
    status = normalise_appointment_status(p.get("status")) or "booked"
    start = clock.iso(clock.parse_loose(p.get("start")) or clock.parse(event["occurred_at"]))
    existing = db.one(conn, "SELECT * FROM appointments WHERE ext_id=?", (ext_id,))
    if existing:
        # Either a replay of the booking or the booking arriving after a status event (out of order).
        if existing["note"] == "stub: status arrived before booking":
            conn.execute("UPDATE appointments SET closer_id=COALESCE(?, closer_id), start_utc=?, duration_min=?, set_by=?,"
                         " booked_at=?, note=NULL WHERE id=?",
                         (closer["id"] if closer else None, start, int(p.get("duration_min") or 45),
                          p.get("set_by") or "application", event["occurred_at"], existing["id"]))
            return {"appointment": ext_id, "action": "completed stub"}
        return {"appointment": ext_id, "action": "already present"}
    if not lead:
        raise ValueError("appointment.booked without a resolvable contact")
    values = (ext_id, lead["id"], closer["id"] if closer else None, start, int(p.get("duration_min") or 45),
              status, event["occurred_at"], event["occurred_at"], p.get("set_by") or "application",
              p.get("replaces"), p.get("note"))
    sql = ("INSERT INTO appointments(ext_id, lead_id, closer_id, start_utc, duration_min, status, status_at, booked_at,"
           " set_by, replaces_ext_id, note) VALUES(?,?,?,?,?,?,?,?,?,?,?)")
    try:
        conn.execute(sql, values)
        action = "created"
    except sqlite3.IntegrityError:
        # A second booking for a slot the closer already holds: keep the record, exclude it from every metric.
        dup = list(values)
        dup[5], dup[10] = "duplicate", "duplicate booking of an occupied slot"
        conn.execute(sql, dup)
        action = "stored as duplicate"
    if closer and lead and not lead.get("assigned_closer_id"):
        conn.execute("UPDATE leads SET assigned_closer_id=? WHERE id=?", (closer["id"], lead["id"]))
    return {"appointment": ext_id, "action": action}


@events.handler("appointment.status")
def on_appointment_status(conn: sqlite3.Connection, event: dict) -> dict:
    p = event["payload"]
    ext_id = str(p["appointment_id"])
    status = normalise_appointment_status(p.get("status"))
    new_start = clock.parse_loose(p.get("start"))
    row = db.one(conn, "SELECT * FROM appointments WHERE ext_id=?", (ext_id,))
    if not row:
        lead = _lead_for(conn, p, event["data_label"])
        if not lead:
            raise ValueError(f"status for unknown appointment {ext_id} and no contact to attach it to")
        closer = leads.closer_by_ref(conn, p.get("closer_key") or p.get("closer"))
        conn.execute(
            "INSERT INTO appointments(ext_id, lead_id, closer_id, start_utc, status, status_at, booked_at, set_by, note)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (ext_id, lead["id"], closer["id"] if closer else None, clock.iso(new_start or clock.parse(event["occurred_at"])),
             status or "booked", event["occurred_at"], event["occurred_at"], p.get("set_by") or "external",
             "stub: status arrived before booking"))
        return {"appointment": ext_id, "action": "created from status event", "status": status or "booked"}
    if event["occurred_at"] < row["status_at"]:
        return {"appointment": ext_id, "action": "ignored older status", "status": row["status"]}
    if row["status"] == "duplicate":
        return {"appointment": ext_id, "action": "ignored (duplicate booking)", "status": "duplicate"}
    if status is None:
        raise ValueError(f"unknown appointment status {p.get('status')!r}")
    sets, params = ["status=?", "status_at=?"], [status, event["occurred_at"]]
    if new_start and status in ("booked", "confirmed"):
        sets.append("start_utc=?")
        params.append(clock.iso(new_start))
    try:
        conn.execute(f"UPDATE appointments SET {', '.join(sets)} WHERE id=?", (*params, row["id"]))
    except sqlite3.IntegrityError:
        conn.execute("UPDATE appointments SET status='duplicate', status_at=?, note=? WHERE id=?",
                     (event["occurred_at"], "moved onto an occupied slot", row["id"]))
        return {"appointment": ext_id, "action": "marked duplicate", "status": "duplicate"}
    return {"appointment": ext_id, "action": "updated", "status": status}


@events.handler("call.disposition")
def on_call_disposition(conn: sqlite3.Connection, event: dict) -> dict:
    p = event["payload"]
    lead = _lead_for(conn, p, event["data_label"])
    appointment = None
    if p.get("appointment_id"):
        appointment = db.one(conn, "SELECT * FROM appointments WHERE ext_id=?", (str(p["appointment_id"]),))
    if not appointment and lead:
        # Workflow form submissions often carry no appointment id: use the lead's latest appointment that has started.
        appointment = db.one(
            conn, "SELECT a.* FROM appointments a LEFT JOIN sales_calls c ON c.appointment_ext_id=a.ext_id"
                  " WHERE a.lead_id=? AND a.start_utc<=? AND a.status NOT IN ('cancelled','rescheduled','reassigned','duplicate')"
                  " ORDER BY (c.id IS NULL) DESC, a.start_utc DESC LIMIT 1", (lead["id"], event["occurred_at"]))
    if not lead and appointment:
        lead = db.one(conn, "SELECT * FROM leads WHERE id=?", (appointment["lead_id"],))
    if not lead:
        raise ValueError("call.disposition without a resolvable contact or appointment")
    mapped = map_disposition(p.get("disposition"))
    closer = leads.closer_by_ref(conn, p.get("closer_key") or p.get("closer"))
    closer_id = closer["id"] if closer else (appointment["closer_id"] if appointment else lead.get("assigned_closer_id"))
    appointment_key = appointment["ext_id"] if appointment else f"noappt:{event['event_id']}"
    occurred = appointment["start_utc"] if appointment else event["occurred_at"]
    existing = db.one(conn, "SELECT * FROM sales_calls WHERE appointment_ext_id=?", (appointment_key,))
    if existing and existing["recorded_at"] > event["occurred_at"]:
        return {"call": existing["id"], "action": "ignored older disposition"}
    flag = lambda v: None if v is None else int(bool(v))  # noqa: E731
    values = (lead["id"], closer_id, occurred, p.get("duration_min"), str(p.get("disposition") or ""),
              mapped["status"], flag(mapped["attended"]), flag(mapped["qualified"]), int(bool(mapped["won"])),
              int(bool(mapped["attributable"])), parse_cents(p.get("cash_collected_on_call")), p.get("offer"),
              p.get("notes"), event["occurred_at"])
    if existing:
        conn.execute("UPDATE sales_calls SET lead_id=?, closer_id=?, occurred_at=?, duration_min=?, disposition_raw=?,"
                     " disposition=?, attended=?, qualified=?, won=?, attributable=?, cash_reported_cents=?, offer=?,"
                     " notes=?, recorded_at=? WHERE id=?", (*values, existing["id"]))
        call_id, action = existing["id"], "updated"
    else:
        cur = conn.execute(
            "INSERT INTO sales_calls(appointment_ext_id, lead_id, closer_id, occurred_at, duration_min, disposition_raw,"
            " disposition, attended, qualified, won, attributable, cash_reported_cents, offer, notes, recorded_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (appointment_key, *values))
        call_id, action = cur.lastrowid, "created"
    recompute_attribution(conn, lead["id"])
    return {"call": call_id, "action": action, "disposition": mapped["status"]}


@events.handler("opportunity.status")
def on_opportunity_status(conn: sqlite3.Connection, event: dict) -> dict:
    p = event["payload"]
    lead = _lead_for(conn, p, event["data_label"])
    if not lead:
        raise ValueError("opportunity.status without a resolvable contact")
    ext_id = str(p.get("opportunity_id") or f"opp:{lead['ext_id']}")
    status = str(p.get("status") or "open").strip().lower()
    if status not in ("open", "won", "lost", "abandoned"):
        raise ValueError(f"unknown opportunity status {status!r}")
    value = parse_cents(p.get("monetary_value")) or 0
    closer = leads.closer_by_ref(conn, p.get("closer_key") or p.get("closer"))
    closer_id = closer["id"] if closer else lead.get("assigned_closer_id")
    existing = db.one(conn, "SELECT * FROM opportunities WHERE ext_id=?", (ext_id,))
    if existing:
        if event["occurred_at"] < existing["status_at"]:
            return {"opportunity": ext_id, "action": "ignored older status"}
        conn.execute("UPDATE opportunities SET status=?, value_cents=?, status_at=?, closer_id=COALESCE(?, closer_id) WHERE id=?",
                     (status, value, event["occurred_at"], closer_id, existing["id"]))
        return {"opportunity": ext_id, "action": "updated", "status": status}
    conn.execute("INSERT INTO opportunities(ext_id, lead_id, closer_id, status, value_cents, status_at) VALUES(?,?,?,?,?,?)",
                 (ext_id, lead["id"], closer_id, status, value, event["occurred_at"]))
    return {"opportunity": ext_id, "action": "created", "status": status}


@events.handler("payment.received")
def on_payment(conn: sqlite3.Connection, event: dict) -> dict:
    p = event["payload"]
    transaction_id = str(p.get("transaction_id") or "").strip()
    if not transaction_id:
        raise ValueError("payment.received without a transaction id")
    lead = _lead_for(conn, p, event["data_label"])
    amount = p.get("amount_cents")
    amount = int(amount) if amount is not None else parse_cents(p.get("amount"))
    status = PAYMENT_STATUS_ALIASES.get(str(p.get("status") or "succeeded").strip().lower())
    if status is None:
        raise ValueError(f"unknown payment status {p.get('status')!r}")
    kind = str(p.get("kind") or "payment").strip().lower()
    currency = str(p.get("currency") or config.load("attribution")["currency"]).upper()
    paid_at = clock.iso(clock.parse_loose(p.get("at")) or clock.parse(event["occurred_at"]))
    contact_ext = lead["ext_id"] if lead else p.get("contact_id")
    lead_id = lead["id"] if lead else None
    refund_amount = parse_cents(p.get("refund_amount"))
    refund_of = p.get("refund_of")

    def insert(txn, cents, st, kd, ref):
        conn.execute(
            "INSERT INTO payments(transaction_id, lead_id, contact_ext_id, amount_cents, currency, status, kind, refund_of,"
            " paid_at, source_event_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (txn, lead_id, contact_ext, cents, currency, st, kd, ref, paid_at, event["event_id"]))

    existing = db.one(conn, "SELECT * FROM payments WHERE transaction_id=?", (transaction_id,))
    if kind == "refund" or (refund_of and status in ("succeeded", "refunded")):
        # A refund reported as its own transaction.
        if existing:
            return {"transaction": transaction_id, "action": "duplicate transaction ignored"}
        if amount is None:
            raise ValueError("refund without an amount")
        insert(transaction_id, abs(amount), "succeeded", "refund", refund_of)
        action = "refund recorded"
    elif status == "refunded":
        # The original transaction re-sent with a refunded status: keep the original, add one refund row.
        if not existing:
            if amount is None:
                raise ValueError("payment without an amount")
            insert(transaction_id, abs(amount), "succeeded", kind, None)
        refund_txn = f"{transaction_id}:refund"
        if db.one(conn, "SELECT id FROM payments WHERE transaction_id=?", (refund_txn,)):
            return {"transaction": transaction_id, "action": "duplicate refund ignored"}
        original = existing["amount_cents"] if existing else abs(amount)
        insert(refund_txn, abs(refund_amount) if refund_amount else original, "succeeded", "refund", transaction_id)
        action = "refund recorded against original"
    elif existing:
        if existing["status"] in ("pending", "failed") and status == "succeeded" and paid_at >= existing["paid_at"]:
            conn.execute("UPDATE payments SET status='succeeded', paid_at=? WHERE id=?", (paid_at, existing["id"]))
            action = "status updated to succeeded"
        else:
            return {"transaction": transaction_id, "action": "duplicate transaction ignored"}
    else:
        if amount is None:
            raise ValueError("payment without an amount")
        insert(transaction_id, abs(amount), status, kind, None)
        action = f"{status} payment recorded"
    if lead_id:
        recompute_attribution(conn, lead_id)
    return {"transaction": transaction_id, "action": action}


# ---------------------------------------------------------------- attribution

def recompute_attribution(conn: sqlite3.Connection, lead_id: int) -> None:
    """Attribute every cash movement of one lead to at most one sales call, following config/attribution.yaml."""
    policy = config.load("attribution")
    rules = policy["call_attribution"]
    version = policy["version"]
    calls = db.rows(conn, "SELECT * FROM sales_calls WHERE lead_id=? ORDER BY occurred_at, id", (lead_id,))
    payments = db.rows(conn, "SELECT * FROM payments WHERE lead_id=? ORDER BY (kind='refund'), paid_at, id", (lead_id,))
    conn.execute("DELETE FROM attributions WHERE payment_id IN (SELECT id FROM payments WHERE lead_id=?)", (lead_id,))
    by_txn: dict[str, tuple] = {}
    window = timedelta(days=int(rules.get("fallback_window_days", 30)))
    for pay in payments:
        if pay["status"] != "succeeded":
            continue  # failed and pending payments are not cash, so there is nothing to attribute
        call, rule, why = None, "unattributed", ""
        if pay["kind"] == "refund":
            original = by_txn.get(pay["refund_of"] or "")
            if original and original[0]:
                call, rule = original[0], "follows_original_payment"
                why = f"Refund of {pay['refund_of']}, so it reduces the same call the original payment was attributed to."
            elif original:
                why = f"Refund of {pay['refund_of']}, which is itself unattributed."
            else:
                why = "Refund with no matching original payment on record."
        else:
            closing = [c for c in calls if c["attributable"] and c["occurred_at"] <= pay["paid_at"]]
            attended = [c for c in calls if c["attended"] == 1 and c["occurred_at"] <= pay["paid_at"]]
            if closing:
                call, rule = closing[-1], "closing_call"
                why = (f"Most recent closing call at or before the payment: {call['disposition_raw']} on "
                       f"{call['occurred_at'][:10]}. Later calls do not take credit for this deal's payments.")
            elif attended and rules.get("fallback") == "last_attended_call" and \
                    clock.parse(pay["paid_at"]) - clock.parse(attended[-1]["occurred_at"]) <= window:
                call, rule = attended[-1], "fallback_last_attended_call"
                why = (f"No closing disposition on record. Fallback: last attended call before the payment "
                       f"({call['disposition_raw']} on {call['occurred_at'][:10]}), within {window.days} days. Review.")
            elif calls:
                why = "The lead has calls, but none that closed or was attended before this payment within the policy window."
            else:
                why = "No sales call on record for this lead, so the cash is not credited to any call or closer."
        by_txn[pay["transaction_id"]] = (call,)
        conn.execute(
            "INSERT INTO attributions(payment_id, sales_call_id, closer_id, rule, explanation, policy_version) VALUES(?,?,?,?,?,?)",
            (pay["id"], call["id"] if call else None, call["closer_id"] if call else None, rule, why, version))


# ---------------------------------------------------------------- metrics

def appointment_outcome(appt: dict, call: dict | None, now_iso: str, use_disposition: bool = True) -> tuple[str, str]:
    """Return (outcome, basis). Outcome: showed | noshow | unknown | upcoming | cancelled | rescheduled | duplicate."""
    status = appt["status"]
    if status == "duplicate":
        return "duplicate", "duplicate booking"
    if status == "cancelled":
        return "cancelled", "appointment status"
    if status in ("rescheduled", "reassigned"):
        return "rescheduled", "appointment status (the replacement appointment counts)"
    if status in ("showed", "noshow"):
        return status, "appointment status"
    if appt["start_utc"] > now_iso:
        return "upcoming", "scheduled time has not passed"
    if use_disposition and call and call["attended"] is not None:
        return ("showed" if call["attended"] else "noshow"), "closer disposition (appointment status was never set)"
    return "unknown", "past appointment with no attendance recorded"


def _pct(numerator: float, denominator: float) -> float | None:
    return round(100.0 * numerator / denominator, 1) if denominator else None


def _in_range(value: str, date_from: str | None, date_to: str | None) -> bool:
    day = value[:10]
    return (not date_from or day >= date_from) and (not date_to or day <= date_to)


def snapshot(conn: sqlite3.Connection, date_from: str | None = None, date_to: str | None = None) -> dict:
    """Compute every Module 3 number from the derived tables. Time basis: appointments and calls by
    scheduled start, payments by payment time (all UTC dates)."""
    policy = config.load("attribution")
    use_disp = bool(policy["show_rate"].get("use_disposition_when_status_missing", True))
    now_iso = clock.now_iso()
    closers = db.rows(conn, "SELECT * FROM closers ORDER BY id")
    all_leads = db.rows(conn, "SELECT * FROM leads ORDER BY id")
    lead_by_id = {l["id"]: l for l in all_leads}
    grade_by_lead = {r["lead_id"]: r["grade"] for r in db.rows(
        conn, "SELECT lead_id, grade FROM applications WHERE grade IS NOT NULL ORDER BY submitted_at, id")}
    calls = [c for c in db.rows(conn, "SELECT * FROM sales_calls ORDER BY occurred_at, id")
             if _in_range(c["occurred_at"], date_from, date_to)]
    call_by_appt = {c["appointment_ext_id"]: c for c in db.rows(conn, "SELECT * FROM sales_calls")}
    appointments = [a for a in db.rows(conn, "SELECT * FROM appointments ORDER BY start_utc, id")
                    if _in_range(a["start_utc"], date_from, date_to)]
    payments = [p for p in db.rows(
        conn, "SELECT p.*, a.sales_call_id, a.closer_id AS attributed_closer_id, a.rule, a.explanation"
              " FROM payments p LEFT JOIN attributions a ON a.payment_id=p.id ORDER BY p.paid_at, p.id")
        if _in_range(p["paid_at"], date_from, date_to)]

    def blank_counts():
        return {"booked": 0, "showed": 0, "noshow": 0, "unknown": 0, "upcoming": 0, "cancelled": 0,
                "rescheduled": 0, "duplicate": 0}

    org_appts = blank_counts()
    closer_appts = {c["id"]: blank_counts() for c in closers}
    appt_rows = []
    for a in appointments:
        outcome, basis = appointment_outcome(a, call_by_appt.get(a["ext_id"]), now_iso, use_disp)
        call = call_by_appt.get(a["ext_id"])
        conflict = None
        if call and call["attended"] is not None and a["status"] in ("showed", "noshow") and \
                bool(call["attended"]) != (a["status"] == "showed"):
            conflict = f"appointment status says {a['status']} but the disposition is “{call['disposition_raw']}”"
        appt_rows.append({**a, "outcome": outcome, "basis": basis, "conflict": conflict,
                          "lead_name": lead_by_id.get(a["lead_id"], {}).get("name", "?")})
        for bucket in (org_appts, closer_appts.get(a["closer_id"])):
            if bucket is None:
                continue
            if outcome != "duplicate":
                bucket["booked"] += 1
            bucket[outcome] += 1

    def show_rate(counts):
        eligible = counts["showed"] + counts["noshow"]
        with_unknown = eligible + counts["unknown"]
        return {
            "numerator": counts["showed"], "denominator": eligible, "rate": _pct(counts["showed"], eligible),
            "unknown": counts["unknown"], "upcoming": counts["upcoming"], "cancelled": counts["cancelled"],
            "rescheduled": counts["rescheduled"], "duplicate": counts["duplicate"],
            "excluded": counts["cancelled"] + counts["rescheduled"] + counts["duplicate"] + counts["upcoming"],
            # Honest bounds: what the rate would be if every unknown were a no-show / a show.
            "low": _pct(counts["showed"], with_unknown), "high": _pct(counts["showed"] + counts["unknown"], with_unknown),
        }

    gross = sum(p["amount_cents"] for p in payments if p["status"] == "succeeded" and p["kind"] != "refund")
    refunds = sum(p["amount_cents"] for p in payments if p["status"] == "succeeded" and p["kind"] == "refund")
    failed = [p for p in payments if p["status"] == "failed"]
    pending = [p for p in payments if p["status"] == "pending"]

    def signed(p):
        return -p["amount_cents"] if p["kind"] == "refund" else p["amount_cents"]

    cash_rows = [p for p in payments if p["status"] == "succeeded"]
    unattributed = [p for p in cash_rows if p["sales_call_id"] is None]
    attributed_net = sum(signed(p) for p in cash_rows if p["sales_call_id"] is not None)
    unattributed_net = sum(signed(p) for p in unattributed)

    call_cash: dict[int, dict] = {}
    for p in cash_rows:
        if p["sales_call_id"] is None:
            continue
        slot = call_cash.setdefault(p["sales_call_id"], {"gross": 0, "refunds": 0, "payments": 0})
        if p["kind"] == "refund":
            slot["refunds"] += p["amount_cents"]
        else:
            slot["gross"] += p["amount_cents"]
            slot["payments"] += 1

    closer_name = {c["id"]: c["name"] for c in closers}
    call_rows = []
    for c in calls:
        cash = call_cash.get(c["id"], {"gross": 0, "refunds": 0, "payments": 0})
        call_rows.append({**c, "lead_name": lead_by_id.get(c["lead_id"], {}).get("name", "?"),
                          "closer_name": closer_name.get(c["closer_id"], "Unassigned"),
                          "grade": grade_by_lead.get(c["lead_id"]),
                          "cash_gross": cash["gross"], "cash_refunds": cash["refunds"],
                          "cash_net": cash["gross"] - cash["refunds"], "payment_count": cash["payments"]})
    attended_calls = [c for c in call_rows if c["attended"] == 1]
    deals = [c for c in call_rows if c["won"]]

    closer_rows = []
    for c in closers:
        mine = [r for r in call_rows if r["closer_id"] == c["id"]]
        mine_attended = [r for r in mine if r["attended"] == 1]
        mine_deals = [r for r in mine if r["won"]]
        cgross = sum(p["amount_cents"] for p in cash_rows if p["attributed_closer_id"] == c["id"] and p["kind"] != "refund")
        crefund = sum(p["amount_cents"] for p in cash_rows if p["attributed_closer_id"] == c["id"] and p["kind"] == "refund")
        net = cgross - crefund
        by_grade = {}
        for r in mine_attended:
            g = by_grade.setdefault(r["grade"] or "ungraded", {"attended": 0, "won": 0})
            g["attended"] += 1
            g["won"] += 1 if r["won"] else 0
        counts = closer_appts[c["id"]]
        closer_rows.append({
            "id": c["id"], "key": c["key"], "name": c["name"], "appointments": counts, "show": show_rate(counts),
            "calls_attended": len(mine_attended), "qualified": sum(1 for r in mine if r["qualified"] == 1),
            "deals": len(mine_deals), "cash_gross": cgross, "refunds": crefund, "cash_net": net,
            "cash_per_attended_call": round(net / len(mine_attended)) if mine_attended else None,
            "conversion": _pct(len(mine_deals), len(mine_attended)),
            "avg_deal": round(net / len(mine_deals)) if mine_deals else None, "by_grade": by_grade,
        })

    lead_rows = []
    pay_by_lead: dict[int | None, list] = {}
    for p in payments:
        pay_by_lead.setdefault(p["lead_id"], []).append(p)
    calls_by_lead: dict[int, list] = {}
    for c in call_rows:
        calls_by_lead.setdefault(c["lead_id"], []).append(c)
    appts_by_lead: dict[int, int] = {}
    for a in appt_rows:
        if a["outcome"] != "duplicate":
            appts_by_lead[a["lead_id"]] = appts_by_lead.get(a["lead_id"], 0) + 1
    opps = db.rows(conn, "SELECT * FROM opportunities")
    won_by_lead: dict[int, int] = {}
    for o in opps:
        if o["status"] == "won":
            won_by_lead[o["lead_id"]] = won_by_lead.get(o["lead_id"], 0) + o["value_cents"]
    for l in all_leads:
        mine = [p for p in pay_by_lead.get(l["id"], []) if p["status"] == "succeeded"]
        lgross = sum(p["amount_cents"] for p in mine if p["kind"] != "refund")
        lrefund = sum(p["amount_cents"] for p in mine if p["kind"] == "refund")
        closed_value = won_by_lead.get(l["id"], 0)
        lead_rows.append({
            "id": l["id"], "ext_id": l["ext_id"], "name": l["name"], "source": l["source"], "data_label": l["data_label"],
            "closer_name": closer_name.get(l["assigned_closer_id"], "Unassigned"), "grade": grade_by_lead.get(l["id"]),
            "appointments": appts_by_lead.get(l["id"], 0),
            "calls": len([c for c in calls_by_lead.get(l["id"], []) if c["attended"] == 1]),
            "cash_gross": lgross, "refunds": lrefund, "cash_net": lgross - lrefund,
            "closed_value": closed_value,
            # Outstanding = deal value not yet received. A refund does not reopen a balance, so gross is used.
            "outstanding": max(closed_value - lgross, 0) if closed_value else None,
        })

    by_source: dict[str, int] = {}
    for p in cash_rows:
        src = lead_by_id.get(p["lead_id"], {}).get("source") or "unknown"
        by_source[src] = by_source.get(src, 0) + signed(p)

    dispositions: dict[str, int] = {}
    for c in call_rows:
        dispositions[c["disposition_raw"]] = dispositions.get(c["disposition_raw"], 0) + 1

    # Data-quality flags: conflicts, missing dispositions, cash reported by the closer that the processor does not show.
    flags = []
    due = clock.iso(clock.now() - timedelta(hours=float(policy["data_quality"]["disposition_due_hours"])))
    for a in appt_rows:
        if a["conflict"]:
            flags.append({"kind": "Conflicting attendance", "lead_id": a["lead_id"], "lead_name": a["lead_name"],
                          "detail": a["conflict"] + ". Appointment status is used; fix one of them."})
        if a["status"] == "showed" and a["ext_id"] not in call_by_appt and a["start_utc"] < due:
            flags.append({"kind": "Missing disposition", "lead_id": a["lead_id"], "lead_name": a["lead_name"],
                          "detail": f"Attended call on {a['start_utc'][:10]} has no closer disposition."})
        if a["outcome"] == "unknown":
            flags.append({"kind": "Unknown attendance", "lead_id": a["lead_id"], "lead_name": a["lead_name"],
                          "detail": f"Appointment on {a['start_utc'][:10]} has passed with no showed/no-show status. "
                                    "It is excluded from the show rate until someone records it."})
    for c in call_rows:
        if c["disposition"] == "unmapped":
            flags.append({"kind": "Unmapped disposition", "lead_id": c["lead_id"], "lead_name": c["lead_name"],
                          "detail": f"“{c['disposition_raw']}” is not in config/dispositions.yaml."})
        if c["cash_reported_cents"] and c["cash_reported_cents"] > c["cash_gross"]:
            flags.append({"kind": "Reported cash not found", "lead_id": c["lead_id"], "lead_name": c["lead_name"],
                          "detail": f"Closer reported ${c['cash_reported_cents'] / 100:,.2f} collected on the call; "
                                    f"the processor shows ${c['cash_gross'] / 100:,.2f} attributed to it."})

    net = gross - refunds
    org_show = show_rate(org_appts)
    return {
        "range": {"from": date_from, "to": date_to},
        "policy_version": policy["version"],
        "org": {
            "leads": len(all_leads),
            "cash_gross": gross, "refunds": refunds, "cash_net": net,
            "attributed_net": attributed_net, "unattributed_net": unattributed_net,
            "unattributed_count": len(unattributed),
            "failed_count": len(failed), "failed_amount": sum(p["amount_cents"] for p in failed),
            "pending_count": len(pending),
            "appointments": org_appts, "show": org_show,
            "calls_attended": len(attended_calls), "deals": len(deals),
            "qualified_calls": sum(1 for c in call_rows if c["qualified"] == 1),
            "conversion": _pct(len(deals), len(attended_calls)),
            "cash_per_lead": round(net / len(all_leads)) if all_leads else None,
            "paying_leads": sum(1 for l in lead_rows if l["cash_gross"] > 0),
            "cash_per_call": round(attributed_net / len(attended_calls)) if attended_calls else None,
            "expected_revenue": sum(o["value_cents"] for o in opps if o["status"] == "open"),
            "closed_revenue": sum(o["value_cents"] for o in opps if o["status"] == "won"),
            "by_source": dict(sorted(by_source.items(), key=lambda kv: -kv[1])),
            "dispositions": dict(sorted(dispositions.items(), key=lambda kv: -kv[1])),
        },
        "closers": closer_rows, "leads": lead_rows, "calls": call_rows, "appointments": appt_rows,
        "payments": [{**p, "lead_name": lead_by_id.get(p["lead_id"], {}).get("name", "Unknown contact"),
                      "closer_name": closer_name.get(p["attributed_closer_id"]), "signed_cents": signed(p) if p["status"] == "succeeded" else 0}
                     for p in payments],
        "flags": flags,
    }


def reconciliation(conn: sqlite3.Connection) -> dict:
    """Compare our cash with the payment processor's ledger and list every difference with a reason."""
    ours = {p["transaction_id"]: p for p in db.rows(conn, "SELECT * FROM payments")}
    theirs = {p["transaction_id"]: p for p in db.rows(conn, "SELECT * FROM processor_ledger")}
    mismatches = []
    for txn, row in theirs.items():
        mine = ours.get(txn)
        if not mine:
            mismatches.append({"transaction_id": txn, "kind": "Missing in OS", "amount_cents": row["amount_cents"],
                               "reason": row.get("note") or "The processor has this transaction but no webhook was received.",
                               "fixable": True})
        elif mine["amount_cents"] != row["amount_cents"] or mine["status"] != row["status"]:
            mismatches.append({"transaction_id": txn, "kind": "Differs", "amount_cents": row["amount_cents"],
                               "reason": f"OS has {mine['status']} {mine['amount_cents'] / 100:,.2f}; processor has "
                                         f"{row['status']} {row['amount_cents'] / 100:,.2f}.", "fixable": False})
    for txn, row in ours.items():
        if txn not in theirs:
            mismatches.append({"transaction_id": txn, "kind": "Not in processor ledger", "amount_cents": row["amount_cents"],
                               "reason": "Recorded from a webhook, but the processor ledger does not list it.",
                               "fixable": False})

    def totals(rows):
        ok = [r for r in rows if r["status"] == "succeeded"]
        gross = sum(r["amount_cents"] for r in ok if r["kind"] != "refund")
        refund = sum(r["amount_cents"] for r in ok if r["kind"] == "refund")
        return {"gross": gross, "refunds": refund, "net": gross - refund, "count": len(rows),
                "failed": sum(1 for r in rows if r["status"] == "failed")}

    payment_events = db.scalar(conn, "SELECT COUNT(*) FROM events WHERE type='payment.received'")
    duplicates = db.scalar(conn, "SELECT COUNT(*) FROM deliveries WHERE duplicate=1")
    dup_txn = db.scalar(conn, "SELECT COUNT(*) FROM event_processing WHERE result LIKE '%duplicate transaction ignored%'"
                              " OR result LIKE '%duplicate refund ignored%'")
    o, t = totals(list(ours.values())), totals(list(theirs.values()))
    return {"ours": o, "processor": t, "difference": o["net"] - t["net"], "mismatches": mismatches,
            "payment_events": payment_events, "duplicate_deliveries": duplicates, "duplicate_transactions": dup_txn,
            "has_ledger": bool(theirs)}


def pull_missing_from_processor(conn: sqlite3.Connection) -> int:
    """Scheduled-reconciliation step: ingest processor transactions we never received a webhook for."""
    pulled = 0
    for row in db.rows(conn, "SELECT l.* FROM processor_ledger l LEFT JOIN payments p ON p.transaction_id=l.transaction_id"
                             " WHERE p.id IS NULL ORDER BY l.created_at"):
        _, is_new, _ = events.record(
            conn, source="reconciliation", type="payment.received", idempotency_key=f"recon:{row['transaction_id']}",
            occurred_at=row["created_at"],
            payload={"transaction_id": row["transaction_id"], "contact_id": row["contact_ext_id"],
                     "amount_cents": row["amount_cents"], "currency": row["currency"], "status": row["status"],
                     "kind": row["kind"], "refund_of": row["refund_of"], "at": row["created_at"]})
        pulled += 1 if is_new else 0
    return pulled
