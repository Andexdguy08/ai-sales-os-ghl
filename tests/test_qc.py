"""Module 1: calculated response times, evidence-backed scores, configurable weights, and no send without approval."""
from datetime import timedelta

import pytest

from app import clock, config, db
from app.modules import qc
from tests.conftest import NOW

LEAD = {"name": "Ryan Mitchell"}


def msgs(script):
    return [{"ext_id": f"m{i}", "direction": "inbound" if d == "i" else "outbound", "body": body, "sent_at": clock.iso(NOW - timedelta(hours=h))}
            for i, (h, d, body) in enumerate(script, start=1)]


BAD = msgs([(30, "o", "Hi, here's the programme breakdown. It's $6,000 for the 12 weeks."),
            (26, "i", "Honestly $6,000 seems really expensive for what it is."),
            (22, "o", "It is what it is, that's the price. I can knock off 20% if you sign up today only."),
            (21.5, "i", "Hmm. Not sure. Let me think about it.")])
GOOD = msgs([(10, "i", "Hi, we do $60k/month on Shopify but ad costs keep climbing."),
             (9.95, "o", "Hi Ryan, thanks. $60k/month on Shopify is a strong base. What's your ROAS right now, and what is the revenue goal for 90 days?"),
             (9, "i", "ROAS 1.8, goal is $100k. But it sounds expensive."),
             (8.95, "o", "That's fair, Ryan, I understand. Is it the total investment, or whether it will pay for itself? A client of ours went from $55k to $110k in 90 days."),
             (8, "i", "Whether it pays for itself."),
             (7.95, "o", "Makes sense. Let's map the return on a call. Does tomorrow at 10am work? Here's my calendar link.")])


def test_response_time_is_calculated_from_timestamps():
    intervals = qc.response_intervals(BAD)
    assert [round(i["minutes"]) for i in intervals] == [240]
    assert [round(i["minutes"]) for i in qc.response_intervals(GOOD)] == [3, 3, 3]
    category = next(c for c in qc.evaluate(BAD, LEAD, NOW)["categories"] if c["key"] == "response_speed")
    assert category["method"] == "calculated" and category["score"] == 40 and "4.0 h" in category["reason"]


def test_waiting_and_follow_up_states_are_computed_not_judged():
    rubric = config.load("rubric")
    assert qc.follow_up_state(BAD, NOW, rubric)["state"] == "awaiting_closer_overdue"
    assert qc.follow_up_state(BAD[:3], NOW, rubric)["state"] == "awaiting_prospect"                       # closer replied 22 h ago
    assert qc.follow_up_state(BAD[:3], NOW + timedelta(hours=10), rubric)["state"] == "follow_up_overdue"   # 32 h of silence
    assert qc.follow_up_state(BAD[:3], NOW + timedelta(days=6), rubric)["state"] == "inactive"
    assert qc.follow_up_state(BAD[:2], NOW - timedelta(hours=25.5), rubric)["state"] == "awaiting_closer"    # 30 min wait: inside SLA
    assert qc.follow_up_state(GOOD, NOW, rubric, closed=True)["state"] == "closed"


def test_poor_objection_handling_is_scored_low_with_quoted_evidence():
    result = qc.evaluate(BAD, LEAD, NOW)
    objection = next(c for c in result["categories"] if c["key"] == "objection_handling")
    assert objection["score"] == 0 and objection["evidence_message_id"] == "m3"
    assert "knock off" in objection["reason"] and "seems really expensive" in objection["reason"]
    assert any("discount" in w for w in result["weaknesses"])
    assert result["total"] < 35 and result["rubric_version"] and result["model_version"] == "rule-based v1"
    assert 0 < result["confidence"] <= 1


def test_good_conversation_scores_high_and_every_score_cites_a_real_message():
    good, bad = qc.evaluate(GOOD, LEAD, NOW), qc.evaluate(BAD, LEAD, NOW)
    assert good["total"] > 80 > bad["total"]
    ids = {m["ext_id"] for m in GOOD}
    for category in good["categories"]:
        assert category["reason"]
        if category["evidence_message_id"]:
            assert category["evidence_message_id"] in ids
            body = next(m["body"] for m in GOOD if m["ext_id"] == category["evidence_message_id"])
            assert category["evidence_quote"].strip("“”…")[:40] in body


def test_weights_are_the_spec_weights_and_changing_them_changes_the_total(config_copy):
    weights = config.load("rubric")["weights"]
    assert weights == {"response_speed": 10, "personalisation": 10, "discovery": 15, "objection_handling": 20,
                       "value_communication": 15, "follow_up_quality": 15, "call_to_action": 10, "process_compliance": 5}
    before = qc.evaluate(BAD, LEAD, NOW)["total"]
    path = config_copy / "rubric.yaml"
    path.write_text(path.read_text().replace("  process_compliance: 5\n", "  process_compliance: 60\n", 1))
    after = qc.evaluate(BAD, LEAD, NOW)["total"]
    assert after > before                                           # compliance (70) now dominates the weighted average


def test_suggested_reply_addresses_the_objection_without_discounting():
    result = qc.evaluate(BAD, LEAD, NOW)
    draft = qc.suggest(BAD, LEAD, result, goal="Sign 4 new clients a month")
    assert draft["stage"] == "price" and draft["text"].startswith("Ryan")
    assert "?" in draft["text"] and "discount" not in draft["text"].lower() and "% off" not in draft["text"]
    assert qc.suggest(GOOD, LEAD, qc.evaluate(GOOD, LEAD, NOW, closed=True)) is None       # nothing to send on a closed thread


def scenario_a(seeded):
    conv = db.one(seeded, "SELECT * FROM conversations WHERE scenario='scenario_a'")
    suggestion = db.one(seeded, "SELECT * FROM suggestions WHERE conversation_id=? AND status='pending'", (conv["id"],))
    return conv, suggestion


def sends(seeded):
    return db.scalar(seeded, "SELECT COUNT(*) FROM ghl_writes WHERE operation='message.send'")


def test_nothing_is_sent_to_a_prospect_without_an_approval(seeded):
    conv, suggestion = scenario_a(seeded)
    assert suggestion["stage"] == "price" and suggestion["sent"] == 0
    assert db.scalar(seeded, "SELECT COUNT(*) FROM suggestions WHERE status='pending'") >= 5
    assert sends(seeded) == 0                                                        # seeding and scoring sent nothing
    outbound = db.scalar(seeded, "SELECT COUNT(*) FROM messages WHERE direction='outbound'")
    qc.review_all(seeded)                                                            # re-scoring everything still sends nothing
    assert sends(seeded) == 0 and db.scalar(seeded, "SELECT COUNT(*) FROM messages WHERE direction='outbound'") == outbound


def test_reject_sends_nothing_and_the_decision_is_recorded(seeded):
    conv, suggestion = scenario_a(seeded)
    done = qc.decide_suggestion(seeded, suggestion["id"], "reject", by="Tom")
    assert (done["status"], done["sent"], done["decided_by"]) == ("rejected", 0, "Tom")
    assert sends(seeded) == 0
    assert db.scalar(seeded, "SELECT COUNT(*) FROM events WHERE type='suggestion.decided'") == 1
    with pytest.raises(ValueError):
        qc.decide_suggestion(seeded, suggestion["id"], "approve", by="Tom")           # cannot be decided twice


def test_approve_and_edit_send_once_through_the_mock_adapter(seeded):
    conv, suggestion = scenario_a(seeded)
    done = qc.decide_suggestion(seeded, suggestion["id"], "edit", by="Tom", text="Ryan, fair point. What would make it a clear yes?")
    assert (done["status"], done["sent"]) == ("edited", 1) and done["final_text"].startswith("Ryan, fair point")
    write = db.one(seeded, "SELECT * FROM ghl_writes WHERE operation='message.send'")
    assert write["mode"] == "mock" and write["status"] == "mocked" and sends(seeded) == 1
    last = db.one(seeded, "SELECT * FROM messages WHERE conversation_id=? ORDER BY sent_at DESC, id DESC LIMIT 1", (conv["id"],))
    assert last["direction"] == "outbound" and last["body"] == done["final_text"]


def test_alerts_fire_once_per_event(seeded):
    before = db.scalar(seeded, "SELECT COUNT(*) FROM alerts")
    assert before >= 5
    qc.review_all(seeded)
    qc.review_all(seeded)
    assert db.scalar(seeded, "SELECT COUNT(*) FROM alerts") == before


def test_seed_contains_the_module_1_demo_cases_and_comparative_scorecards(seeded):
    data = qc.scorecards(seeded)
    states = {e["scenario"]: e["state"]["state"] for e in data["evaluations"]}
    assert states["missed_follow_up"] == "follow_up_overdue" and states["inactive"] == "inactive"
    assert states["scenario_a"] == "awaiting_closer_overdue" and states["high_quality"] == "closed"
    totals = {e["scenario"]: e["total"] for e in data["evaluations"]}
    assert totals["high_quality"] > 80 and totals["scenario_a"] < 35
    cards = {c["closer"]["key"]: c for c in data["cards"]}
    assert len(cards) == 5 and cards["maya"]["avg_score"] > cards["tom"]["avg_score"]
    assert cards["tom"]["avg_response_min"] > cards["maya"]["avg_response_min"]
    # Scorecard numbers equal a recomputation from the stored evaluations.
    mine = [e["total"] for e in data["evaluations"] if e["closer_id"] == cards["tom"]["closer"]["id"]]
    assert cards["tom"]["avg_score"] == round(sum(mine) / len(mine), 1)
