"""Voice adapters.

SimulatorVoice: deterministic scripted outcomes for campaign simulation. Labelled SIMULATED everywhere.
RetellVoice: the real provider. It can place exactly one kind of call: to TEST_CALL_NUMBER. It takes no
phone-number argument at all, so no code path can point it at a lead.
"""
from __future__ import annotations

import hashlib
import random

import httpx

from .. import config

RETELL_BASE = "https://api.retellai.com"
DISPOSITIONS = ("no_answer", "busy", "failed", "voicemail", "connected", "interested", "not_interested",
                "qualified", "unqualified", "appointment_booked", "callback_requested", "opted_out", "human_escalation")
ANSWERED = ("connected", "interested", "not_interested", "qualified", "unqualified", "appointment_booked",
            "callback_requested", "opted_out", "human_escalation")

SCRIPTS = {
    "not_interested": [("agent", "Hi {name}, this is Ava, an AI assistant calling on behalf of Northwind Growth about the enquiry you sent us. This call is recorded. Do you have two minutes?"),
                       ("user", "No thanks, I'm not interested."),
                       ("agent", "No problem at all. Thanks for your time, {name}. Have a good day.")],
    "opted_out": [("agent", "Hi {name}, this is Ava, an AI assistant calling on behalf of Northwind Growth. This call is recorded."),
                  ("user", "Please take me off your list and don't call again."),
                  ("agent", "Understood. I've removed your number and you won't be called again. Goodbye.")],
    "human_escalation": [("agent", "Hi {name}, this is Ava, an AI assistant calling on behalf of Northwind Growth. This call is recorded."),
                         ("user", "I'd rather talk to a real person about this."),
                         ("agent", "Of course. I'm flagging this for a member of the team to call you back today.")],
    "connected": [("agent", "Hi {name}, this is Ava, an AI assistant calling on behalf of Northwind Growth. This call is recorded."),
                  ("user", "Sorry, I can't talk right now."), ("agent", "No problem, thanks {name}.")],
    "interested": [("agent", "Hi {name}, this is Ava, an AI assistant calling on behalf of Northwind Growth about your enquiry. This call is recorded. Is now a good time?"),
                   ("user", "Sure, but I only have a minute. Can you send me some information?"),
                   ("agent", "Absolutely. I'll send the overview to the email we have on file. Is there one result you're most hoping for?"),
                   ("user", "More consistent sales calls, I guess. Send it over and I'll take a look.")],
    "unqualified": [("agent", "Hi {name}, this is Ava, an AI assistant calling on behalf of Northwind Growth about your enquiry. This call is recorded. Is now a good time?"),
                    ("user", "Yeah, go ahead."),
                    ("agent", "Great. Roughly what does the business bring in each month at the moment?"),
                    ("user", "{revenue_line}"),
                    ("agent", "Thanks for being straight with me. And is there a budget set aside to work on this?"),
                    ("user", "{budget_line}"),
                    ("agent", "Understood. Based on that, our programme wouldn't be the right fit just yet. I'll send some free resources instead.")],
    "callback_requested": [("agent", "Hi {name}, this is Ava, an AI assistant calling on behalf of Northwind Growth about your enquiry. This call is recorded. Is now a good time?"),
                           ("user", "I'm interested but I'm driving. Can you call me back in half an hour?"),
                           ("agent", "Of course. I'll call you back then. Speak soon, {name}.")],
    "qualified": [("agent", "Hi {name}, this is Ava, an AI assistant calling on behalf of Northwind Growth about your enquiry. This call is recorded. Is now a good time?"),
                  ("user", "Yes, I've got a few minutes."),
                  ("agent", "Roughly what does the business bring in each month at the moment?"), ("user", "{revenue_line}"),
                  ("agent", "And what's the main thing holding you back?"), ("user", "{problem}"),
                  ("agent", "That's exactly what our advisors help with. Can I book you a strategy call?"),
                  ("user", "I need to check my diary first. Email me the link.")],
    "appointment_booked": [("agent", "Hi {name}, this is Ava, an AI assistant calling on behalf of Northwind Growth about your enquiry. This call is recorded. Is now a good time?"),
                           ("user", "Yes, go ahead."),
                           ("agent", "Roughly what does the business bring in each month at the moment?"), ("user", "{revenue_line}"),
                           ("agent", "And what's the main thing holding you back?"), ("user", "{problem}"),
                           ("agent", "Is there a budget set aside to fix that, and are you the decision maker?"), ("user", "{budget_line} And yes, it's my call."),
                           ("user", "How much is it though?"),
                           ("agent", "Fair question. The advisor will go through options once they understand your numbers; the call itself is free. Shall I find you a time?"),
                           ("user", "OK, yes."),
                           ("agent", "{booking_line}")],
}


def render_transcript(disposition: str, contact: dict, profile: dict, booking_line: str = "") -> list[dict]:
    if disposition == "voicemail":
        return [{"role": "system", "text": "Answering machine detected. No voicemail left (voicemail drop is off)."}]
    script = SCRIPTS.get(disposition)
    if not script:
        return []
    revenue = profile.get("monthly_revenue")
    budget = profile.get("budget")
    values = {"name": contact["name"].split(" ")[0],
              "revenue_line": f"Around ${float(revenue):,.0f} a month." if revenue else "I'd rather not say.",
              "budget_line": f"We could put about ${float(budget):,.0f} into it." if budget else "Not really, no.",
              "problem": profile.get("problem") or "Getting consistent leads.", "booking_line": booking_line}
    return [{"role": role, "text": text.format(**values)} for role, text in script]


class SimulatorVoice:
    """Scripted, seeded outcomes. `plan` is a pure function of (seed, contact, attempt)."""
    mode = "simulator"
    label = "SIMULATED"
    provider = "simulator"

    def plan(self, seed: int, contact_id: int, attempt: int, sim_cfg: dict, qualifies: bool) -> dict:
        digest = hashlib.sha256(f"{seed}:{contact_id}:{attempt}".encode()).hexdigest()
        rng = random.Random(int(digest[:16], 16))

        def pick(table: dict) -> str:
            roll, acc = rng.random() * sum(table.values()), 0.0
            for key, weight in table.items():
                acc += weight
                if roll <= acc:
                    return key
            return next(reversed(table))

        outcome = pick(sim_cfg["outcomes"])
        if outcome == "connected":
            outcome = pick(sim_cfg["connected"])
            if outcome == "qualification":
                outcome = pick(sim_cfg["qualified_path"]) if qualifies else "unqualified"
        answered = outcome in ANSWERED
        lo, hi = sim_cfg["durations"][outcome]
        ring_lo, ring_hi = sim_cfg["ring_seconds"]
        return {"disposition": outcome, "answered": answered or outcome == "voicemail",
                "ring_s": rng.randint(ring_lo, ring_hi) if (answered or outcome == "voicemail") else 0,
                "talk_s": rng.randint(lo, hi),
                "provider_call_id": f"sim_{digest[:18]}"}

    def health(self) -> dict:
        return {"ok": True, "detail": "Campaign calls are simulated in-process. No telephony is involved."}


class RetellVoice:
    mode = "live"
    label = "LIVE"
    provider = "retell"

    def __init__(self, key: str):
        self._key = key

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        response = httpx.request(method, RETELL_BASE + path, json=body, timeout=20,
                                 headers={"Authorization": f"Bearer {self._key}"})
        response.raise_for_status()
        return response.json() if response.content else {}

    def readiness(self) -> dict:
        missing = [name for name, value in (("TEST_CALL_NUMBER (env or ~/.retell/test_number)", config.test_call_number()),
                                            ("from number (~/.retell/from_number)", config.retell_from_number()),
                                            ("agent id (~/.retell/agent_id)", config.retell_agent_id())) if not value]
        return {"ready": not missing, "missing": missing}

    def place_test_call(self, first_name: str = "there") -> dict:
        """Dial TEST_CALL_NUMBER, and only that number. There is deliberately no way to pass another number in."""
        ready = self.readiness()
        if not ready["ready"]:
            raise RuntimeError("Test call not configured: missing " + ", ".join(ready["missing"]))
        return self._request("POST", "/v2/create-phone-call", {
            "from_number": config.retell_from_number(), "to_number": config.test_call_number(),
            "override_agent_id": config.retell_agent_id(),
            "retell_llm_dynamic_variables": {"first_name": first_name}})

    def get_call(self, call_id: str) -> dict:
        return self._request("GET", f"/v2/get-call/{call_id}")

    def concurrency(self) -> dict:
        return self._request("GET", "/get-concurrency")

    def health(self) -> dict:
        try:
            data = self.concurrency()
            return {"ok": True, "concurrency": data,
                    "detail": f"Key accepted. Account concurrency: {data.get('current_concurrency', '?')} in use of "
                              f"{data.get('concurrency_limit', '?')} lines."}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "detail": f"Retell API check failed ({type(exc).__name__})."}


def map_retell_call(call: dict) -> dict:
    """Map a Retell call object onto the Module 4 state and dispositions. Parses defensively."""
    status = str(call.get("call_status") or "").lower()
    reason = str(call.get("disconnection_reason") or "").lower()
    analysis = call.get("call_analysis") or {}
    custom = analysis.get("custom_analysis_data") or {}
    outcome = str(custom.get("setter_outcome") or "").lower()
    qualified = custom.get("qualified") in (True, "true", "True", 1, "yes")
    answered = bool(call.get("transcript")) or bool(call.get("transcript_object"))
    if status in ("registered", "ongoing", "not_connected") and not call.get("end_timestamp"):
        state, disposition = ("in_progress" if status == "ongoing" else "dialing"), None
    elif status == "error" or "error" in reason or reason in ("dial_failed", "invalid_destination", "concurrency_limit_reached"):
        state, disposition = "failed", "failed"
    elif reason == "dial_busy":
        state, disposition = "completed", "busy"
    elif reason == "dial_no_answer":
        state, disposition = "completed", "no_answer"
    elif reason == "voicemail_reached" or outcome == "voicemail" or analysis.get("in_voicemail"):
        state, disposition = "completed", "voicemail"
    elif outcome in ("appointment_booked", "callback_requested", "not_interested", "unqualified", "opted_out", "human_escalation"):
        state, disposition = "completed", outcome
    elif qualified:
        state, disposition = "completed", "qualified"
    elif outcome == "no_conversation" or not outcome:
        state, disposition = "completed", ("connected" if answered else "no_answer")
        if not analysis and status == "ended" and answered:
            disposition = None  # ended, but Retell's post-call analysis has not arrived yet: keep polling
            state = "in_progress"
    else:
        state, disposition = "completed", "connected"
    turns = [{"role": t.get("role", "?"), "text": t.get("content", "")} for t in (call.get("transcript_object") or [])
             if isinstance(t, dict)]
    if not turns and call.get("transcript"):
        turns = [{"role": "transcript", "text": str(call["transcript"])}]
    cost = call.get("call_cost") or {}
    return {"state": state, "disposition": disposition, "qualified": qualified, "analysis": custom,
            "summary": analysis.get("call_summary"), "transcript": turns,
            "start_ms": call.get("start_timestamp"), "end_ms": call.get("end_timestamp"),
            "duration_s": int((call.get("duration_ms") or 0) / 1000) or None,
            "cost_cents": cost.get("combined_cost"), "answered": answered}


ELEVENLABS_BASE = "https://api.elevenlabs.io"


class ElevenLabsVoice:
    """ElevenLabs Conversational AI. Read-only here: conversations happen in the browser widget, and this
    adapter pulls their transcripts and analysis afterwards. It cannot place a phone call."""
    mode = "live"
    label = "LIVE"
    provider = "elevenlabs"

    def __init__(self, key: str, agent_id: str):
        self._key = key
        self.agent_id = agent_id

    def _get(self, path: str, params: dict | None = None) -> dict:
        response = httpx.get(ELEVENLABS_BASE + path, params=params, timeout=20, headers={"xi-api-key": self._key})
        response.raise_for_status()
        return response.json()

    def list_conversations(self, page_size: int = 30) -> list[dict]:
        data = self._get("/v1/convai/conversations", {"agent_id": self.agent_id, "page_size": page_size})
        return [c for c in data.get("conversations", []) if isinstance(c, dict)]

    def get_conversation(self, conversation_id: str) -> dict:
        return self._get(f"/v1/convai/conversations/{conversation_id}")

    def health(self) -> dict:
        try:
            found = self.list_conversations(page_size=1)
            return {"ok": True, "detail": "Key accepted; the agent's conversations are readable."
                    + (" At least one conversation exists." if found else " No conversations yet.")}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "detail": f"ElevenLabs API check failed ({type(exc).__name__})."}


def setter_disposition(outcome: str, qualified: bool, answered: bool, booked_ok: bool = False) -> str:
    """Map the agent's setter_outcome onto the 13 Module 4 dispositions."""
    outcome = (outcome or "").strip().lower()
    if outcome in ("appointment_booked", "callback_requested", "not_interested", "unqualified", "opted_out",
                   "human_escalation", "voicemail"):
        return outcome
    if booked_ok:
        return "appointment_booked"
    if qualified:
        return "qualified"
    return "connected" if answered else "no_answer"


def _collected(results: dict, key: str):
    item = (results or {}).get(key)
    return item.get("value") if isinstance(item, dict) else item


def map_elevenlabs_conversation(detail: dict) -> dict:
    """Map an ElevenLabs conversation onto the Module 4 call record. Parses defensively."""
    status = str(detail.get("status") or "").lower()
    metadata = detail.get("metadata") if isinstance(detail.get("metadata"), dict) else {}
    analysis = detail.get("analysis") if isinstance(detail.get("analysis"), dict) else {}
    collected = analysis.get("data_collection_results") if isinstance(analysis.get("data_collection_results"), dict) else {}
    criteria = analysis.get("evaluation_criteria_results") if isinstance(analysis.get("evaluation_criteria_results"), dict) else {}
    turns = [{"role": t.get("role", "?"), "text": t.get("message") or ""} for t in (detail.get("transcript") or [])
             if isinstance(t, dict) and (t.get("message") or "").strip()]
    answered = any(t["role"] == "user" for t in turns)
    data = {k: _collected(collected, k) for k in ("setter_outcome", "qualified", "booked_slot", "monthly_revenue",
                                                  "main_problem", "objections")}
    qualified = str(data["qualified"]).lower() in ("true", "1", "yes")
    booked_criterion = criteria.get("qualified_and_booked")
    booked_ok = isinstance(booked_criterion, dict) and str(booked_criterion.get("result")).lower() == "success"
    if status == "failed":
        state, disposition = "failed", "failed"
    elif status != "done":
        state, disposition = "in_progress", None      # initiated / in-progress / processing: analysis not ready yet
    else:
        state, disposition = "completed", setter_disposition(str(data["setter_outcome"] or ""), qualified, answered, booked_ok)
    client = detail.get("conversation_initiation_client_data")
    variables = (client or {}).get("dynamic_variables") if isinstance(client, dict) else {}
    return {"state": state, "disposition": disposition, "qualified": qualified, "booked_ok": booked_ok, "data": data,
            "summary": analysis.get("transcript_summary"), "transcript": turns, "answered": answered,
            "start_unix": metadata.get("start_time_unix_secs"), "duration_s": metadata.get("call_duration_secs"),
            "first_name": (variables or {}).get("first_name") if isinstance(variables, dict) else None}


def elevenlabs() -> ElevenLabsVoice | None:
    key, agent_id = config.elevenlabs_key(), config.elevenlabs_agent_id()
    return ElevenLabsVoice(key, agent_id) if key and agent_id else None


_simulator = SimulatorVoice()


def simulator() -> SimulatorVoice:
    return _simulator


def retell() -> RetellVoice | None:
    key = config.retell_key()
    return RetellVoice(key) if key else None
