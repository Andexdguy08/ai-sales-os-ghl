"""Provision the TEST GHL sub-account with what the AI Sales OS needs, plus clearly fake mock data.
Idempotent: looks things up by name / email first. Writes ghl-setup/out/provision.json (ids for the app to use).

Safety:
- mock contacts use example.com emails and +1 555-01xx numbers (reserved fictional range) and are created with DND on all channels,
  so no SMS / email / call can reach a real person even if another workflow in the account fires.
- tags every mock record with 'ai-os-mock' so it can be found and deleted (cleanup.py).
- nothing is sent; no workflows are published here.

Usage: python3 ghl-setup/provision.py [--dry-run] [--skip-contacts]
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from ghl import GHL, GHLError  # noqa: E402

OUT = Path(__file__).parent / "out"; OUT.mkdir(exist_ok=True)
dry = "--dry-run" in sys.argv
g = GHL(); L = g.loc
state = {"location_id": L, "custom_fields": {}, "tags": [], "pipeline": None, "calendars": {}, "contacts": {}, "opportunities": {}, "appointments": {}, "errors": []}


def log(msg):
    print(msg, flush=True)


def safe(label, fn):
    try:
        return fn()
    except GHLError as e:
        state["errors"].append({"step": label, "status": e.status, "error": e.body[:300]})
        log(f"  ! {label}: {e.status} {e.body[:160]}")
        return None


# 1. custom fields (contact model unless noted)
FIELDS = [
    ("ai_grade", "TEXT"), ("ai_score", "NUMERICAL"), ("ai_grade_reason", "LARGE_TEXT"), ("ai_assigned_closer", "TEXT"),
    ("ai_next_action", "TEXT"), ("ai_missing_info", "LARGE_TEXT"),
    ("app_business_type", "TEXT"), ("app_monthly_revenue", "NUMERICAL"), ("app_budget", "NUMERICAL"), ("app_problem", "LARGE_TEXT"),
    ("app_urgency", "TEXT"), ("app_desired_outcome", "LARGE_TEXT"), ("app_decision_maker", "TEXT"), ("app_previous_experience", "TEXT"),
    ("last_disposition", "TEXT"), ("cash_collected_total", "MONETORY"), ("setter_last_outcome", "TEXT"),
]
log("1. custom fields")
existing = safe("list custom fields", lambda: g.get(f"/locations/{L}/customFields")) or {}
by_name = {f.get("name"): f for f in existing.get("customFields", [])}
for name, dtype in FIELDS:
    if name in by_name:
        state["custom_fields"][name] = by_name[name].get("id"); continue
    if dry:
        log(f"  would create {name} ({dtype})"); continue
    r = safe(f"create field {name}", lambda: g.post(f"/locations/{L}/customFields", {"name": name, "dataType": dtype, "model": "contact"}))
    if r:
        state["custom_fields"][name] = (r.get("customField") or r).get("id"); log(f"  created {name}")

# 2. tags
TAGS = ["ai-os-mock", "ai-os-application", "ai-grade-a", "ai-grade-b", "ai-grade-c", "ai-grade-d", "ai-grade-review", "ai-setter-queue", "ai-setter-booked", "ai-optout"]
log("2. tags")
have = {t.get("name") for t in (safe("list tags", lambda: g.get(f"/locations/{L}/tags")) or {}).get("tags", [])}
for t in TAGS:
    if t not in have and not dry:
        safe(f"create tag {t}", lambda: g.post(f"/locations/{L}/tags", {"name": t}))
    state["tags"].append(t)

# 3. pipeline (API create may not be available; then build by hand per BUILD-SHEET)
log("3. pipeline 'AI Sales OS'")
pls = (safe("list pipelines", lambda: g.get("/opportunities/pipelines", params={"locationId": L})) or {}).get("pipelines", [])
pl = next((p for p in pls if p.get("name") == "AI Sales OS"), None)
STAGES = ["Application received", "Graded - qualified", "Call booked", "Call held", "Offer made", "Won", "Lost", "Nurture"]
if not pl and not dry:
    pl = safe("create pipeline", lambda: g.post("/opportunities/pipelines", {"name": "AI Sales OS", "locationId": L, "stages": [{"name": s, "position": i} for i, s in enumerate(STAGES)]}))
    pl = (pl or {}).get("pipeline") or pl
if pl and pl.get("id"):
    state["pipeline"] = {"id": pl["id"], "stages": {s.get("name"): s.get("id") for s in pl.get("stages", [])}}
    log(f"  pipeline ok ({len(state['pipeline']['stages'])} stages)")
else:
    log("  pipeline missing -> create it by hand (BUILD-SHEET step 2), then re-run")

# 4. users -> closers; one calendar per closer
log("4. closers + calendars")
users = (safe("list users", lambda: g.get("/users/", params={"locationId": L})) or {}).get("users", [])
state["users"] = [{"id": u.get("id"), "name": u.get("name") or f"{u.get('firstName','')} {u.get('lastName','')}".strip()} for u in users]
cals = (safe("list calendars", lambda: g.get("/calendars/", params={"locationId": L}, version="2021-04-15")) or {}).get("calendars", [])
for u in state["users"][:5]:
    cname = f"AI OS - {u['name']}"
    c = next((c for c in cals if c.get("name") == cname), None) or next(
        (c for c in cals if any(t.get("userId") == u["id"] for t in c.get("teamMembers", [])) and c.get("calendarType") in ("personal", "round_robin")), None)
    if c:
        cname = c.get("name")
    if not c and not dry:
        c = safe(f"create calendar {cname}", lambda: g.post("/calendars/", {
            "locationId": L, "name": cname, "calendarType": "personal", "slotDuration": 45, "slotDurationUnit": "mins",
            "slotInterval": 60, "slotIntervalUnit": "mins", "teamMembers": [{"userId": u["id"], "priority": 0.5, "isPrimary": True}],
            "openHours": [{"daysOfTheWeek": [1, 2, 3, 4, 5], "hours": [{"openHour": 9, "openMinute": 0, "closeHour": 17, "closeMinute": 0}]}],
            "description": "AI Sales OS demo calendar (test)"}, version="2021-04-15"))
        c = (c or {}).get("calendar") or c
    if c and c.get("id"):
        state["calendars"][u["id"]] = {"id": c["id"], "name": cname}
log(f"  {len(state['users'])} users, {len(state['calendars'])} closer calendars")

# 5. mock contacts (fake, DND on)
if "--skip-contacts" not in sys.argv:
    log("5. mock contacts")
    sys.path.insert(0, str(Path(__file__).parent))
    from mock_leads import LEADS  # noqa: E402
    for i, lead in enumerate(LEADS):
        email = lead["email"]
        found = safe("search contact", lambda: g.get("/contacts/", params={"locationId": L, "query": email}))
        hit = next((c for c in (found or {}).get("contacts", []) if (c.get("email") or "").lower() == email), None)
        if hit:
            state["contacts"][email] = hit["id"]; continue
        if dry:
            log(f"  would create {email}"); continue
        body = {"locationId": L, "firstName": lead["first"], "lastName": lead["last"], "email": email, "phone": lead["phone"],
                "tags": ["ai-os-mock"], "source": "AI OS mock data", "dnd": True,
                "dndSettings": {ch: {"status": "active", "message": "AI OS mock contact - never contact"} for ch in ("Call", "Email", "SMS", "WhatsApp", "GMB", "FB")},
                "customFields": [{"id": state["custom_fields"][k], "field_value": v} for k, v in lead.get("fields", {}).items() if state["custom_fields"].get(k)]}
        r = safe(f"create contact {email}", lambda: g.post("/contacts/", body))
        if r:
            state["contacts"][email] = (r.get("contact") or r).get("id")
    log(f"  {len(state['contacts'])} mock contacts")

(OUT / "provision.json").write_text(json.dumps(state, indent=1))
log(f"\nDone. API calls {g.calls}. Errors {len(state['errors'])}. Saved {OUT/'provision.json'}")
