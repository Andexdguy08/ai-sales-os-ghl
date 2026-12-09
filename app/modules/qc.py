"""Module 1: conversation QC, follow-up detection and reply suggestions.

Measurable categories (response speed, follow-up quality) are calculated from timestamps. The judged
categories use transparent keyword rules by default ("rule-based v1") and every score quotes the message
it is based on. Nothing here ever sends a message: suggestions wait for a human decision.
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta

from .. import clock, config, db, events, leads
from ..adapters import ghl, llm

MODEL_VERSION = "rule-based v1"
STOPWORDS = set("about after again their there these those which while would could should thanks thank really "
                "something anything everything because before little people right going still think having "
                "though through great sounds better looking please today tomorrow".split())


def _quote(text: str, limit: int = 140) -> str:
    text = " ".join(text.split())
    return "“" + (text if len(text) <= limit else text[: limit - 1] + "…") + "”"


def _has(text: str, needles: list[str]) -> str | None:
    lowered = text.lower()
    return next((n for n in needles if n in lowered), None)


def _fmt_minutes(minutes: float) -> str:
    if minutes < 60:
        return f"{minutes:.0f} min"
    if minutes < 1440:
        return f"{minutes / 60:.1f} h"
    return f"{minutes / 1440:.1f} days"


def response_intervals(messages: list[dict]) -> list[dict]:
    """For each prospect turn (first inbound after the closer spoke), minutes until the closer's next message."""
    out, waiting = [], None
    for m in messages:
        if m["direction"] == "inbound":
            if waiting is None:
                waiting = m
        elif waiting is not None:
            minutes = (clock.parse(m["sent_at"]) - clock.parse(waiting["sent_at"])).total_seconds() / 60
            out.append({"inbound": waiting, "reply": m, "minutes": minutes})
            waiting = None
    return out


def follow_up_state(messages: list[dict], now: datetime, rubric: dict, closed: bool = False) -> dict:
    """Where the conversation stands right now. Computed from timestamps only."""
    sla = rubric["sla"]
    if not messages:
        return {"state": "empty", "label": "No messages", "hours": 0, "attention": False, "stage": None}
    last = messages[-1]
    hours = (now - clock.parse(last["sent_at"])).total_seconds() / 3600
    if closed:
        return {"state": "closed", "label": "Closed", "hours": hours, "attention": False, "stage": None}
    if last["direction"] == "inbound":
        if hours * 60 > sla["reply_minutes"]:
            return {"state": "awaiting_closer_overdue", "label": f"Prospect waiting {_fmt_minutes(hours * 60)} (SLA {sla['reply_minutes']} min)",
                    "hours": hours, "attention": True, "stage": "reply"}
        return {"state": "awaiting_closer", "label": "Prospect waiting (within SLA)", "hours": hours,
                "attention": False, "stage": "reply"}
    trailing = 0
    for m in reversed(messages):
        if m["direction"] != "outbound":
            break
        trailing += 1
    if hours >= sla["stalled_days"] * 24:
        return {"state": "inactive", "label": f"Inactive {hours / 24:.0f} days, no reply to {trailing} closer message(s)",
                "hours": hours, "attention": True, "stage": "revive"}
    if hours >= sla["follow_up_hours"]:
        return {"state": "follow_up_overdue", "label": f"Follow-up overdue: silent {_fmt_minutes(hours * 60)} since the closer's last message",
                "hours": hours, "attention": True, "stage": f"follow_up_{min(trailing, 3)}"}
    return {"state": "awaiting_prospect", "label": "Waiting on prospect", "hours": hours, "attention": False, "stage": None}


def follow_up_record(messages: list[dict], now: datetime, rubric: dict, closed: bool = False) -> dict:
    """Count the follow-ups that were required (prospect silent past the window) and how many were sent on time.
    A closed conversation (booked or finished) needs no follow-up after its final message."""
    window = timedelta(hours=rubric["sla"]["follow_up_hours"])
    required = done = late = 0
    evidence = None
    for i, m in enumerate(messages):
        if m["direction"] != "outbound":
            continue
        nxt = messages[i + 1] if i + 1 < len(messages) else None
        if nxt is None and closed:
            continue
        sent = clock.parse(m["sent_at"])
        gap = (clock.parse(nxt["sent_at"]) if nxt else now) - sent
        if gap < window:
            continue
        if nxt and nxt["direction"] == "inbound":
            continue  # the prospect eventually replied on their own; no follow-up was sent, and none is counted as done
        required += 1
        if nxt and gap <= window * 2:
            done += 1
        elif nxt:
            late += 1
            evidence = evidence or (m, f"next closer message came {_fmt_minutes(gap.total_seconds() / 60)} later")
        else:
            evidence = (m, f"no follow-up for {_fmt_minutes(gap.total_seconds() / 60)}")
    return {"required": required, "done": done, "late": late, "missed": required - done - late, "evidence": evidence}


def find_objection(messages: list[dict], rubric: dict) -> dict | None:
    for i, m in enumerate(messages):
        if m["direction"] != "inbound":
            continue
        for kind, needles in rubric["objections"].items():
            hit = _has(m["body"], needles)
            if hit:
                replies = []
                for nxt in messages[i + 1:]:
                    if nxt["direction"] == "inbound":
                        break
                    replies.append(nxt)
                return {"kind": kind, "message": m, "matched": hit, "replies": replies}
    return None


def evaluate(messages: list[dict], lead: dict, now: datetime, closed: bool = False) -> dict:
    """Score one conversation against the rubric. Each category gets a score, a reason and the message it cites."""
    rubric = config.load("rubric")
    weights = rubric["weights"]
    outbound = [m for m in messages if m["direction"] == "outbound"]
    first_name = (lead.get("name") or "").split(" ")[0]
    cats: dict[str, dict] = {}
    weaknesses: list[str] = []

    def put(key, score, reason, message=None, method="judged"):
        cats[key] = {"key": key, "label": rubric["labels"][key], "weight": weights[key],
                     "score": None if score is None else max(0, min(100, round(score))), "reason": reason,
                     "evidence_message_id": message["ext_id"] if message else None,
                     "evidence_quote": _quote(message["body"]) if message else None, "method": method}

    # 1. Response speed (calculated)
    intervals = response_intervals(messages)
    if intervals:
        avg = sum(i["minutes"] for i in intervals) / len(intervals)
        slowest = max(intervals, key=lambda i: i["minutes"])
        score = next(b["score"] for b in rubric["response_speed_bands"] if avg <= b["max_minutes"])
        put("response_speed", score, f"Average reply time {_fmt_minutes(avg)} over {len(intervals)} prospect turn(s). "
            f"Slowest: {_fmt_minutes(slowest['minutes'])} to answer the message quoted.", slowest["inbound"], "calculated")
        if score <= 40:
            weaknesses.append("slow replies")
    else:
        put("response_speed", None, "Not applicable: the closer has not yet had a prospect message to reply to.", None, "calculated")

    # 2. Personalisation
    if outbound:
        named = next((m for m in outbound if first_name and re.search(rf"\b{re.escape(first_name.lower())}\b", m["body"].lower())), None)
        echoed, heard = [], set()
        for m in messages:  # only details the prospect had already shared before the closer's message count
            if m["direction"] == "inbound":
                heard |= set(re.findall(r"[a-z0-9$%]{6,}", m["body"].lower())) - STOPWORDS
            elif any(w in m["body"].lower() for w in heard):
                echoed.append(m)
        score = 10 + (40 if named else 0) + (25 if echoed else 0) + (25 if len(echoed) >= 2 else 0)
        if named or echoed:
            put("personalisation", score, ("Uses the prospect's name. " if named else "Never uses the prospect's name. ")
                + (f"Refers back to the prospect's own details in {len(echoed)} message(s)." if echoed
                   else "Does not refer back to anything the prospect said."), (echoed or [named])[0])
        else:
            put("personalisation", score, "Generic: no name and no reference to anything the prospect said.", outbound[0])
            weaknesses.append("generic, unpersonalised messages")
    else:
        put("personalisation", None, "Not applicable: no closer messages yet.")

    # 3. Discovery
    if outbound:
        questions = [m for m in outbound if "?" in m["body"] and _has(m["body"], rubric["discovery_keywords"])]
        score = {0: 10, 1: 45, 2: 70}.get(len(questions), 95)
        if questions:
            put("discovery", score, f"{len(questions)} discovery question(s) asked.", questions[0])
        else:
            put("discovery", score, "No discovery question asked: the closer never asked about goals, numbers or the problem.", outbound[0])
            weaknesses.append("no discovery questions")
    else:
        put("discovery", None, "Not applicable: no closer messages yet.")

    # 4. Objection handling
    objection = find_objection(messages, rubric)
    if objection is None:
        put("objection_handling", None, "Not applicable: the prospect raised no objection. Its weight is redistributed.")
    elif not objection["replies"]:
        put("objection_handling", 0, f"The prospect raised a {objection['kind']} objection ({_quote(objection['message']['body'], 90)}) "
            "and it has not been answered.", objection["message"])
        weaknesses.append(f"{objection['kind']} objection left unanswered")
    else:
        reply_text = " ".join(r["body"] for r in objection["replies"])
        rules = rubric["objection_reply"]
        score, notes = 45, []
        ack, reframe = _has(reply_text, rules["acknowledge"]), _has(reply_text, rules["reframe"])
        discount, pressure, dismissive = _has(reply_text, rules["discount"]), _has(reply_text, rules["pressure"]), _has(reply_text, rules["dismissive"])
        isolates = "?" in reply_text
        if ack:
            score += 20; notes.append(f"acknowledges the concern (“{ack}”)")
        else:
            notes.append("does not acknowledge the concern")
        if isolates:
            score += 20; notes.append("asks a question to isolate the real objection")
        else:
            notes.append("asks nothing to find the real objection")
        if reframe:
            score += 15; notes.append(f"reframes on value (“{reframe}”)")
        if discount:
            score -= 35; notes.append(f"drops the price straight away (“{discount}”)")
            weaknesses.append(f"discounts as the first response to a {objection['kind']} objection")
        if pressure:
            score -= 25; notes.append(f"uses pressure (“{pressure}”)")
            weaknesses.append("uses pressure instead of handling the objection")
        if dismissive:
            score -= 25; notes.append(f"is dismissive (“{dismissive}”)")
            weaknesses.append("dismissive reply to an objection")
        if not ack and not isolates and not discount and not pressure and not dismissive:
            weaknesses.append(f"{objection['kind']} objection not acknowledged or explored")
        put("objection_handling", score, f"{objection['kind'].capitalize()} objection: {_quote(objection['message']['body'], 90)}. "
            f"The reply {', '.join(notes)}.", objection["replies"][0])

    # 5. Value communication
    if outbound:
        valued = [m for m in outbound if _has(m["body"], rubric["value_keywords"])]
        proof = next((m for m in outbound if _has(m["body"], rubric["proof_keywords"])), None)
        score = {0: 15, 1: 50, 2: 70}.get(len(valued), 85) + (10 if proof else 0)
        if valued:
            put("value_communication", score, f"{len(valued)} message(s) connect the offer to an outcome"
                + (", with proof (a client result)." if proof else ", but no proof or client example is given."), proof or valued[0])
        else:
            put("value_communication", score, "No message explains what the prospect gets or why it matters to them.", outbound[-1])
            weaknesses.append("no value communicated")
    else:
        put("value_communication", None, "Not applicable: no closer messages yet.")

    # 6. Follow-up quality (calculated)
    record = follow_up_record(messages, now, rubric, closed)
    state = follow_up_state(messages, now, rubric, closed)
    if record["required"] == 0 and state["state"] != "awaiting_closer_overdue":
        put("follow_up_quality", None, "Not applicable: no follow-up has been required yet (the prospect never went silent past "
            f"the {rubric['sla']['follow_up_hours']} h window).", None, "calculated")
    else:
        score = 100 * (record["done"] + 0.5 * record["late"]) / record["required"] if record["required"] else 100
        reason = f"{record['done']} of {record['required']} required follow-ups sent on time" if record["required"] \
            else "No earlier follow-up was required"
        if record["late"]:
            reason += f", {record['late']} late"
        if record["missed"]:
            reason += f", {record['missed']} missed"
        message = record["evidence"][0] if record["evidence"] else None
        if record["evidence"]:
            reason += f" ({record['evidence'][1]} after the message quoted)"
        if state["state"] == "awaiting_closer_overdue":
            score = min(score, 30)
            reason += f". The prospect's last message has been waiting {_fmt_minutes(state['hours'] * 60)}"
            message = messages[-1]
        put("follow_up_quality", score, reason + ".", message, "calculated")
        if score < 60:
            weaknesses.append("missed or late follow-ups")

    # 7. Call to action
    if outbound:
        strong = next((m for m in reversed(outbound) if _has(m["body"], rubric["cta_strong"])), None)
        soft = next((m for m in reversed(outbound) if _has(m["body"], rubric["cta_soft"])), None)
        if strong:
            put("call_to_action", 95 if strong is outbound[-1] else 75, "Clear next step offered"
                + ("." if strong is outbound[-1] else ", but not in the closer's latest message."), strong)
        elif soft:
            put("call_to_action", 45, "Only a soft, open-ended ask; no specific next step.", soft)
            weaknesses.append("weak call to action")
        else:
            put("call_to_action", 10, "The closer's messages contain no next step at all.", outbound[-1])
            weaknesses.append("no call to action")
    else:
        put("call_to_action", None, "Not applicable: no closer messages yet.")

    # 8. Process compliance
    if outbound:
        claim = next((m for m in outbound if _has(m["body"], rubric["forbidden_claims"])), None)
        first_price = next((i for i, m in enumerate(messages) if m["direction"] == "outbound" and re.search(r"\$\s?\d", m["body"])), None)
        first_question = next((i for i, m in enumerate(messages) if m["direction"] == "outbound" and "?" in m["body"]), None)
        score, notes, message = 100, [], None
        if claim:
            score -= 60; notes.append(f"makes a claim the approved process forbids (“{_has(claim['body'], rubric['forbidden_claims'])}”)"); message = claim
            weaknesses.append("non-compliant claim")
        if first_price is not None and (first_question is None or first_price < first_question):
            score -= 30; notes.append("quotes a price before any discovery question"); message = message or messages[first_price]
        put("process_compliance", score, ("The closer " + " and ".join(notes) + ".") if notes else
            "No forbidden claims; price was not quoted before discovery.", message)
    else:
        put("process_compliance", None, "Not applicable: no closer messages yet.")

    applicable = [c for c in cats.values() if c["score"] is not None]
    weight_sum = sum(c["weight"] for c in applicable)
    total = round(sum(c["score"] * c["weight"] for c in applicable) / weight_sum, 1) if weight_sum else 0.0
    for c in cats.values():
        c["effective_weight"] = round(100 * c["weight"] / weight_sum, 1) if c["score"] is not None and weight_sum else 0
    # Confidence is a stated heuristic: more messages and more applicable categories give more to go on.
    confidence = round(min(0.9, 0.35 + 0.05 * len(messages)) * (len(applicable) / len(cats)), 2) if cats else 0.0
    return {"total": total, "confidence": confidence, "categories": [cats[k] for k in weights], "weaknesses": weaknesses,
            "state": state, "follow_ups": {k: v for k, v in record.items() if k != "evidence"},
            "objection": {"kind": objection["kind"], "message_id": objection["message"]["ext_id"]} if objection else None,
            "rubric_version": rubric["version"], "model_version": MODEL_VERSION, "message_count": len(messages)}


REPLY_TEMPLATES = {
    "price": ("{name}, that's a fair concern and I'd rather you raise it than sit on it. Can I ask, is it the total "
              "investment, or not yet being sure it will pay for itself? {goal_line}If it helps, I can walk you through how a "
              "client in a similar spot got their return, and the payment plan options. Does a quick 15 minutes tomorrow work?"),
    "think": ("Totally fair, {name}. When people say they want to think it over it is usually one of three things: "
              "the fit, the timing or the money. Which one is it for you? {goal_line}Happy to answer it directly, and if it "
              "is easier we can book 10 minutes so you have everything you need to decide."),
    "partner": ("Makes sense to decide together, {name}. What do you think their main question will be? {goal_line}"
                "If it helps, we can book a short call with both of you so they can ask me directly. Does tomorrow or Thursday suit?"),
    "timing": ("Understood, {name}, timing matters. Can I ask what would need to be true for it to be the right time? "
               "{goal_line}If waiting costs you another quarter at the same numbers, it may be worth 15 minutes to map it out. "
               "Want me to send a couple of times?"),
    "trust": ("That's a healthy question to ask, {name}. What would you need to see to feel confident? {goal_line}"
              "I can send two case studies from clients in your space and introduce you to one of them. Shall I send those over and book a short call to go through them?"),
    "reply": ("Thanks {name}, good question, and sorry for the wait. {goal_line}The quickest way to answer it properly is a "
              "short call. Does tomorrow morning or afternoon suit you better?"),
    "follow_up_1": ("Hi {name}, following up on my last message. {goal_line}Is this still a priority for you this month? "
                    "If so, grab a time here and we will map out the plan: [booking link]"),
    "follow_up_2": ("{name}, I don't want to crowd your inbox. {goal_line}One question: has something changed, or has it just been "
                    "a busy week? Either answer is fine. If it's still on, I have two slots left this week. Want me to hold one?"),
    "follow_up_3": ("{name}, I'll assume the timing isn't right and close your file for now so I'm not chasing you. "
                    "{goal_line}If that's wrong, reply with 'still in' and I will book you straight in."),
    "revive": ("Hi {name}, it's been a little while. {goal_line}We've just helped a client in a similar position, so you came to mind. "
               "Is it worth a fresh 15-minute conversation? I can send a couple of times."),
}


def suggest(messages: list[dict], lead: dict, evaluation: dict, goal: str | None = None) -> dict | None:
    """Draft the next message for the closer to approve, edit or reject. Returns None when no message is needed."""
    rubric = config.load("rubric")
    state = evaluation["state"]
    objection = find_objection(messages, rubric)
    objection_score = next((c["score"] for c in evaluation["categories"] if c["key"] == "objection_handling"), None)
    # An objection that was handled badly (or not at all) takes priority over a generic follow-up.
    unresolved = objection is not None and objection_score is not None and objection_score < 60 \
        and state["state"] != "closed"
    if unresolved:
        stage = objection["kind"]
        rationale = (f"The {objection['kind']} objection scored {objection_score}/100. This reply acknowledges it, asks one "
                     "question to isolate the real concern, reframes on value and ends with a specific next step. No discount.")
        basis = objection["message"]
    elif state["stage"]:
        stage = state["stage"]
        rationale = f"{state['label']}. Suggested next step for this stage."
        basis = messages[-1]
    else:
        return None
    name = (lead.get("name") or "there").split(" ")[0]
    goal_line = f"You told us your goal: “{goal.rstrip('.')}”. " if goal else ""
    text = REPLY_TEMPLATES[stage].format(name=name, goal_line=goal_line)
    model = MODEL_VERSION + " template"
    drafted = llm.get().draft_reply({"stage": stage, "prospect_first_name": name, "goal": goal,
                                     "last_messages": [{"from": m["direction"], "text": m["body"]} for m in messages[-8:]]})
    if drafted:
        text, model = drafted["text"], drafted["model"]
        rationale = drafted["rationale"] or rationale
    return {"stage": stage, "text": text, "rationale": rationale, "model_version": model,
            "basis_message_ext_id": basis["ext_id"]}


def load_conversation(conn: sqlite3.Connection, conversation_id: int) -> tuple[dict, list[dict], dict]:
    conv = db.one(conn, "SELECT * FROM conversations WHERE id=?", (conversation_id,))
    messages = db.rows(conn, "SELECT * FROM messages WHERE conversation_id=? ORDER BY sent_at, id", (conversation_id,))
    lead = db.one(conn, "SELECT * FROM leads WHERE id=?", (conv["lead_id"],))
    return conv, messages, lead


def review(conn: sqlite3.Connection, conversation_id: int) -> dict:
    """Evaluate a conversation, store the evaluation, refresh the pending suggestion and raise one-off alerts."""
    conv, messages, lead = load_conversation(conn, conversation_id)
    now = clock.now()
    result = evaluate(messages, lead, now, bool(conv["closed"]))
    app = db.one(conn, "SELECT grading FROM applications WHERE lead_id=? ORDER BY id DESC LIMIT 1", (lead["id"],))
    goal = ((db.unj(app["grading"], {}) or {}).get("answers", {}).get("goal")) if app else None
    with db.tx(conn):
        conn.execute(
            "INSERT INTO evaluations(conversation_id, created_at, rubric_version, model_version, total, confidence, categories,"
            " weaknesses, state, message_count) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (conversation_id, clock.iso(now), result["rubric_version"], result["model_version"], result["total"],
             result["confidence"], db.j(result["categories"]), db.j(result["weaknesses"]), db.j(result["state"]),
             len(messages)))
        draft = suggest(messages, lead, result, goal)
        pending = db.one(conn, "SELECT * FROM suggestions WHERE conversation_id=? AND status='pending'", (conversation_id,))
        if draft and not (pending and pending["basis_message_ext_id"] == draft["basis_message_ext_id"]
                          and pending["stage"] == draft["stage"]):
            already = db.one(conn, "SELECT id FROM suggestions WHERE conversation_id=? AND basis_message_ext_id=? AND stage=?"
                                   " AND status!='pending'", (conversation_id, draft["basis_message_ext_id"], draft["stage"]))
            if pending:
                conn.execute("UPDATE suggestions SET status='superseded', decided_at=? WHERE id=?", (clock.iso(now), pending["id"]))
            if not already:
                conn.execute(
                    "INSERT INTO suggestions(conversation_id, created_at, stage, text, rationale, model_version, basis_message_ext_id)"
                    " VALUES(?,?,?,?,?,?,?)", (conversation_id, clock.iso(now), draft["stage"], draft["text"],
                                               draft["rationale"], draft["model_version"], draft["basis_message_ext_id"]))
        elif not draft and pending:
            conn.execute("UPDATE suggestions SET status='superseded', decided_at=? WHERE id=?", (clock.iso(now), pending["id"]))
        if result["state"]["attention"] and messages:
            # One alert per (conversation, state, last message): re-running the review never duplicates it.
            conn.execute("INSERT OR IGNORE INTO alerts(dedup_key, created_at, kind, audience, subject, link) VALUES(?,?,?,?,?,?)",
                         (f"conv:{conversation_id}:{result['state']['state']}:{messages[-1]['ext_id']}", clock.iso(now),
                          result["state"]["state"], "closer+manager", f"{lead['name']}: {result['state']['label']}",
                          f"/conversations/{conversation_id}"))
    return result


def review_all(conn: sqlite3.Connection) -> int:
    ids = [r["id"] for r in db.rows(conn, "SELECT id FROM conversations ORDER BY id")]
    for cid in ids:
        review(conn, cid)
    return len(ids)


def decide_suggestion(conn: sqlite3.Connection, suggestion_id: int, action: str, by: str, text: str | None = None) -> dict:
    """Record the closer's decision. Only 'approve' and 'edit' hand a message to the GHL adapter; 'reject' sends nothing."""
    if action not in ("approve", "edit", "reject"):
        raise ValueError("action must be approve, edit or reject")
    with db.tx(conn):
        s = db.one(conn, "SELECT * FROM suggestions WHERE id=?", (suggestion_id,))
        if not s or s["status"] != "pending":
            raise ValueError("suggestion is not pending")
        conv, _, lead = load_conversation(conn, s["conversation_id"])
        final = (text or "").strip() if action == "edit" else s["text"]
        if action == "edit" and not final:
            raise ValueError("edited text is empty")
        status = {"approve": "approved", "edit": "edited", "reject": "rejected"}[action]
        sent, result = 0, None
        if action != "reject":
            # Seeded demo contacts are never written to a real account, whatever mode the adapter is in.
            result = ghl.write(conn, operation="message.send", target=lead["ext_id"],
                               payload={"body": final, "channel": conv["channel"]},
                               idempotency_key=f"suggestion:{suggestion_id}:send", force_mock=lead["data_label"] == "MOCKED")
            sent = 1 if result["status"] in ("ok", "mocked") else 0
            if sent:
                at = clock.now_iso()
                conn.execute("INSERT INTO messages(ext_id, conversation_id, direction, body, sent_at) VALUES(?,?,?,?,?)",
                             (f"sug_{suggestion_id}_out", s["conversation_id"], "outbound", final, at))
        conn.execute("UPDATE suggestions SET status=?, final_text=?, decided_at=?, decided_by=?, sent=? WHERE id=?",
                     (status, final if action != "reject" else None, clock.now_iso(), by, sent, suggestion_id))
        events.append(conn, source="os.qc", type="suggestion.decided", idempotency_key=f"suggestion:{suggestion_id}:{status}",
                      payload={"suggestion_id": suggestion_id, "conversation_id": s["conversation_id"], "decision": status,
                               "by": by, "edited": action == "edit", "send_result": result})
    if sent:
        review(conn, s["conversation_id"])
    return db.one(conn, "SELECT * FROM suggestions WHERE id=?", (suggestion_id,))


@events.handler("message.received")
def on_message(conn: sqlite3.Connection, event: dict) -> dict:
    """A message from GHL (inbound or outbound): add it to the conversation and re-run QC and follow-up detection."""
    p = event["payload"]
    contact = dict(p.get("contact") or {})
    contact.setdefault("id", p.get("contact_id"))
    lead = leads.resolve(conn, contact, label=event["data_label"], source=p.get("source"))
    conv_ext = str(p.get("conversation_id") or f"conv:{lead['ext_id']}")
    conv = db.one(conn, "SELECT * FROM conversations WHERE ext_id=?", (conv_ext,)) or \
        db.one(conn, "SELECT * FROM conversations WHERE lead_id=? ORDER BY id DESC LIMIT 1", (lead["id"],))
    if not conv:
        closer = leads.closer_by_ref(conn, p.get("closer_key") or p.get("closer"))
        conn.execute("INSERT INTO conversations(ext_id, lead_id, closer_id, channel) VALUES(?,?,?,?)",
                     (conv_ext, lead["id"], closer["id"] if closer else lead.get("assigned_closer_id"), p.get("channel") or "SMS"))
        conv = db.one(conn, "SELECT * FROM conversations WHERE ext_id=?", (conv_ext,))
    message_ext = str(p.get("message_id") or event["event_id"])
    if db.one(conn, "SELECT id FROM messages WHERE ext_id=?", (message_ext,)):
        return {"conversation": conv["id"], "action": "duplicate message ignored"}
    direction = "inbound" if str(p.get("direction") or "inbound").lower().startswith("in") else "outbound"
    conn.execute("INSERT INTO messages(ext_id, conversation_id, direction, body, sent_at) VALUES(?,?,?,?,?)",
                 (message_ext, conv["id"], direction, str(p.get("body") or ""),
                  clock.iso(clock.parse_loose(p.get("at")) or clock.parse(event["occurred_at"]))))
    result = review(conn, conv["id"])
    return {"conversation": conv["id"], "action": "message added", "state": result["state"]["state"], "score": result["total"]}


def scorecards(conn: sqlite3.Connection) -> dict:
    """Closer scorecards and the manager view, built from the latest evaluation of each conversation."""
    rubric = config.load("rubric")
    latest = db.rows(conn, """
        SELECT e.*, c.closer_id, c.lead_id, c.scenario, l.name AS lead_name FROM evaluations e
        JOIN conversations c ON c.id=e.conversation_id JOIN leads l ON l.id=c.lead_id
        WHERE e.id IN (SELECT MAX(id) FROM evaluations GROUP BY conversation_id) ORDER BY e.conversation_id""")
    now = clock.now()
    for e in latest:
        e["categories"] = db.unj(e["categories"], [])
        e["weaknesses"] = db.unj(e["weaknesses"], [])
        # Nothing to score yet (for example only the prospect has written): shown as n/a, kept out of every average.
        e["scorable"] = any(c["score"] is not None for c in e["categories"])
        if not e["scorable"]:
            e["total"] = None
        messages = db.rows(conn, "SELECT * FROM messages WHERE conversation_id=? ORDER BY sent_at, id", (e["conversation_id"],))
        closed = bool(db.scalar(conn, "SELECT closed FROM conversations WHERE id=?", (e["conversation_id"],)))
        e["state"] = follow_up_state(messages, now, rubric, closed)   # always current, not as of the stored evaluation
        e["intervals"] = [i["minutes"] for i in response_intervals(messages)]
        e["follow_ups"] = {k: v for k, v in follow_up_record(messages, now, rubric, closed).items() if k != "evidence"}
        e["last_at"] = messages[-1]["sent_at"] if messages else None
    decisions = db.rows(conn, "SELECT c.closer_id, s.status, COUNT(*) AS n FROM suggestions s JOIN conversations c"
                              " ON c.id=s.conversation_id GROUP BY c.closer_id, s.status")
    cards = []
    for closer in db.rows(conn, "SELECT * FROM closers ORDER BY id"):
        mine = [e for e in latest if e["closer_id"] == closer["id"]]
        scored = [e for e in mine if e["scorable"]]
        if not mine:
            cards.append({"closer": closer, "conversations": 0})
            continue
        intervals = [m for e in mine for m in e["intervals"]]
        required = sum(e["follow_ups"]["required"] for e in mine)
        done = sum(e["follow_ups"]["done"] for e in mine)
        cat_avgs = {}
        for key in rubric["weights"]:
            scores = [c["score"] for e in mine for c in e["categories"] if c["key"] == key and c["score"] is not None]
            cat_avgs[key] = round(sum(scores) / len(scores)) if scores else None
        weak: dict[str, int] = {}
        for e in mine:
            for w in e["weaknesses"]:
                weak[w] = weak.get(w, 0) + 1
        ordered = sorted(scored, key=lambda e: e["last_at"] or "")
        half = len(ordered) // 2
        trend = None
        if len(ordered) >= 4:
            earlier = sum(e["total"] for e in ordered[:half]) / half
            later = sum(e["total"] for e in ordered[half:]) / (len(ordered) - half)
            trend = round(later - earlier, 1)
        lowest = min(((k, v) for k, v in cat_avgs.items() if v is not None), key=lambda kv: kv[1], default=None)
        cards.append({
            "closer": closer, "conversations": len(mine),
            "avg_score": round(sum(e["total"] for e in scored) / len(scored), 1) if scored else None,
            "avg_response_min": round(sum(intervals) / len(intervals), 1) if intervals else None,
            "avg_response_label": _fmt_minutes(sum(intervals) / len(intervals)) if intervals else "n/a",
            "follow_ups_required": required, "follow_ups_done": done,
            "follow_up_rate": round(100 * done / required) if required else None,
            "missed_follow_ups": sum(e["follow_ups"]["missed"] for e in mine),
            "needs_attention": sum(1 for e in mine if e["state"]["attention"]),
            "category_avgs": cat_avgs, "lowest": lowest, "weaknesses": sorted(weak.items(), key=lambda kv: -kv[1])[:3],
            "trend": trend,
            "suggestions": {d["status"]: d["n"] for d in decisions if d["closer_id"] == closer["id"]},
            "coaching": _coaching(lowest, sorted(weak.items(), key=lambda kv: -kv[1])),
        })
    attention = sorted([e for e in latest if e["state"]["attention"]], key=lambda e: -e["state"]["hours"])
    team_cats = {}
    for key in rubric["weights"]:
        scores = [c["score"] for e in latest for c in e["categories"] if c["key"] == key and c["score"] is not None]
        team_cats[key] = round(sum(scores) / len(scores)) if scores else None
    return {"cards": cards, "attention": attention, "team_categories": team_cats, "labels": rubric["labels"],
            "evaluations": latest}


COACHING = {
    "objection_handling": "Role-play the acknowledge, isolate, reframe sequence. Ban discounting until the real objection is known.",
    "follow_up_quality": "Agree a follow-up cadence (24 h, 72 h, 7 days) and work the overdue list first thing each morning.",
    "response_speed": "Set conversation notifications and a reply-time target; batch-checking the inbox is costing replies.",
    "discovery": "Ask at least two questions about the prospect's numbers and goal before describing the offer.",
    "value_communication": "Tie each feature to the prospect's stated goal and bring one relevant client result.",
    "call_to_action": "End every message with one specific next step: a time, a link or a yes/no question.",
    "personalisation": "Open with the prospect's name and repeat one detail from their application.",
    "process_compliance": "Review the approved claims list; no income or result guarantees, no price before discovery.",
}


def _coaching(lowest, weaknesses) -> str | None:
    if not lowest:
        return None
    note = COACHING[lowest[0]]
    if weaknesses:
        note += f" Most frequent issue: {weaknesses[0][0]} ({weaknesses[0][1]} conversation(s))."
    return note
