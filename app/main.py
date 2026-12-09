"""AI Sales OS: FastAPI app. Server-rendered pages (Jinja2), a small JSON API, webhooks and an SSE stream."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import os
from contextlib import asynccontextmanager
from datetime import timedelta
from urllib.parse import parse_qsl, quote
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import clock, config, db, events, scenarios, seed, webhooks, writeback
from .adapters import ghl, llm, voice
from .modules import allocation, calendar, dialer, grading, qc, revenue

APP_DIR = os.path.dirname(os.path.abspath(__file__))
templates = Jinja2Templates(directory=os.path.join(APP_DIR, "templates"))

NAV = [
    ("Overview", "/", "overview"),
    ("Conversations", "/conversations", "m1"), ("Closer Intelligence", "/closer-intelligence", "m1"),
    ("Applications", "/applications", "m2"), ("Lead Allocation", "/allocation", "m2"), ("Calendars", "/calendars", "m2"),
    ("Sales Performance", "/sales", "m3"), ("Revenue Attribution", "/revenue", "m3"),
    ("AI Phone Setter", "/setter", "m4"), ("Campaigns", "/campaigns", "m4"),
    ("Integrations", "/integrations", "sys"), ("Settings", "/settings", "sys"),
]
NAV_GROUPS = {"overview": "", "m1": "Closer QC", "m2": "Grading and allocation", "m3": "Revenue", "m4": "AI setter", "sys": "System"}


# ---------------------------------------------------------------- template helpers

def money(cents, decimals: bool = False) -> str:
    if cents is None:
        return "n/a"
    value = cents / 100
    text = f"{abs(value):,.2f}" if decimals else f"{abs(value):,.0f}"
    return f"-${text}" if value < 0 else f"${text}"


def fmt_dt(value, tz: str = "UTC", fmt: str = "%d %b %H:%M") -> str:
    if not value:
        return ""
    try:
        parsed = clock.parse(value) if isinstance(value, str) else value
        return parsed.astimezone(ZoneInfo(tz)).strftime(fmt)
    except (ValueError, KeyError):
        return str(value)


def ago(value) -> str:
    if not value:
        return ""
    seconds = (clock.now() - clock.parse(value)).total_seconds()
    future = seconds < 0
    seconds = abs(seconds)
    text = f"{seconds / 60:.0f} min" if seconds < 3600 else f"{seconds / 3600:.0f} h" if seconds < 172800 else f"{seconds / 86400:.0f} days"
    return f"in {text}" if future else f"{text} ago"


def pct(value) -> str:
    return "n/a" if value is None else f"{value:.1f}%"


def duration(seconds) -> str:
    if seconds is None:
        return "n/a"
    seconds = int(seconds)
    return f"{seconds // 60}m {seconds % 60:02d}s"


templates.env.filters.update({"money": money, "dt": fmt_dt, "ago": ago, "pct": pct, "duration": duration,
                              "unj": lambda v: db.unj(v, {}), "tojson_pretty": lambda v: json.dumps(v, indent=2, default=str)})

BADGE_HELP = {
    "LIVE": "Real data from the client's live account or a real provider call.",
    "SANDBOX": "Real GHL data from the test sub-account.",
    "SIMULATED": "Produced by the in-process simulator. No real calls, no real people.",
    "MOCKED": "Seeded demo data through the mock adapters. Nothing left this machine.",
}


def page(request: Request, name: str, conn, badges: list[str] | None = None, **ctx):
    labels = list(badges or ["MOCKED"])
    extra = db.rows(conn, "SELECT data_label, COUNT(*) AS n FROM leads WHERE data_label IN ('SANDBOX','LIVE') GROUP BY data_label")
    for row in extra:
        if row["data_label"] not in labels:
            labels.append(row["data_label"])
    context = {
        "nav": NAV, "nav_groups": NAV_GROUPS, "path": request.url.path, "badges": labels, "badge_help": BADGE_HELP,
        "ghl_mode": config.ghl_mode(), "msg": request.query_params.get("msg"), "err": request.query_params.get("err"),
        "emergency_stop": dialer.emergency_stopped(conn), "now": clock.now(), **ctx,
    }
    return templates.TemplateResponse(request, name, context)


async def form(request: Request) -> dict:
    return dict(parse_qsl((await request.body()).decode("utf-8", errors="replace"), keep_blank_values=True))


def back(url: str, msg: str | None = None, err: str | None = None) -> RedirectResponse:
    """Redirect after a POST, carrying a one-line flash message. The query goes before any #fragment."""
    url, _, fragment = url.partition("#")
    if msg or err:
        url += ("&" if "?" in url else "?") + ("msg=" + quote(msg) if msg else "err=" + quote(err or ""))
    return RedirectResponse(url + (f"#{fragment}" if fragment else ""), status_code=303)


# ---------------------------------------------------------------- app

@asynccontextmanager
async def lifespan(_: FastAPI):
    with db.session() as conn:
        seed.ensure(conn)
    if os.environ.get("OS_DISABLE_ENGINE") != "1":
        dialer.engine.start()
    yield
    dialer.engine.stop()


app = FastAPI(title="AI Sales OS", lifespan=lifespan, docs_url="/api/docs", redoc_url=None)
app.mount("/static", StaticFiles(directory=os.path.join(APP_DIR, "static")), name="static")
app.include_router(webhooks.router)


@app.middleware("http")
async def remote_guard(request: Request, call_next):
    """The dashboard has no login, so anything arriving through a tunnel/proxy may only reach the webhook
    receivers (which authenticate themselves) or the JSON API with the shared secret. Set OS_ALLOW_REMOTE_UI=1
    to lift this deliberately."""
    forwarded = any(h in request.headers for h in ("cf-connecting-ip", "x-forwarded-for", "x-real-ip", "forwarded"))
    if forwarded and os.environ.get("OS_ALLOW_REMOTE_UI") != "1":
        path = request.url.path
        allowed = path.startswith("/webhooks/") or path == "/healthz" or (
            path.startswith("/api/") and webhooks.secret_ok(request.headers.get("x-os-secret")))
        if not allowed and _ui_password_ok(request):
            allowed = True
        if not allowed:
            if _ui_password():
                return Response("Login required", status_code=401, headers={"WWW-Authenticate": 'Basic realm="AI Sales OS demo"'})
            return JSONResponse({"ok": False, "error": "not available through the public tunnel"}, status_code=403)
    return await call_next(request)


def _ui_password() -> str:
    """Remote dashboard password (HTTP Basic, any username): env OS_UI_PASSWORD or file ~/.ghl/ui_password."""
    p = os.environ.get("OS_UI_PASSWORD")
    if not p:
        f = os.path.expanduser("~/.ghl/ui_password")
        p = open(f).read().strip() if os.path.exists(f) else ""
    return p


def _ui_password_ok(request: Request) -> bool:
    import base64, hmac
    want = _ui_password()
    auth = request.headers.get("authorization", "")
    if not want or not auth.lower().startswith("basic "):
        return False
    try:
        _user, _, pw = base64.b64decode(auth[6:]).decode().partition(":")
    except Exception:
        return False
    return hmac.compare_digest(pw, want)


@app.get("/healthz")
def healthz():
    with db.session() as conn:
        return {"ok": True, "events": db.scalar(conn, "SELECT COUNT(*) FROM events"), "ghl_mode": config.ghl_mode()}


# ---------------------------------------------------------------- overview

@app.get("/")
def overview(request: Request):
    with db.session() as conn:
        snap = revenue.snapshot(conn)
        cards = qc.scorecards(conn)
        grades = {r["grade"]: r["n"] for r in db.rows(conn, "SELECT grade, COUNT(*) AS n FROM applications GROUP BY grade")}
        campaign = db.one(conn, "SELECT * FROM campaigns WHERE name!='GHL workflow queue' ORDER BY (status='running') DESC, started_at DESC, id DESC LIMIT 1")
        return page(request, "overview.html", conn, badges=["MOCKED", "SIMULATED"], snap=snap, org=snap["org"],
                    attention=cards["attention"], grades=grades,
                    qualified=db.scalar(conn, "SELECT COUNT(DISTINCT lead_id) FROM applications WHERE grade IN ('A','B')"),
                    setter=dialer.stats(conn, campaign["id"]) if campaign else None,
                    scenario_titles=scenarios.TITLES,
                    reports={k: scenarios.last_report(conn, k) for k in scenarios.TITLES},
                    upcoming=snap["org"]["appointments"]["upcoming"])


@app.post("/scenarios/{key}/run")
def scenario_run(key: str):
    with db.session() as conn:
        try:
            scenarios.run(conn, key)
        except KeyError:
            raise HTTPException(404) from None
    return RedirectResponse(f"/scenarios/{key}", status_code=303)


@app.get("/scenarios/{key}")
def scenario_view(request: Request, key: str):
    if key not in scenarios.TITLES:
        raise HTTPException(404)
    with db.session() as conn:
        report = scenarios.last_report(conn, key)
        return page(request, "scenario.html", conn, badges=["SIMULATED" if key == "e" else "MOCKED"], key=key,
                    title=scenarios.TITLES[key], report=report)


# ---------------------------------------------------------------- module 1

@app.get("/conversations")
def conversations(request: Request, state: str = "", closer: str = "", q: str = ""):
    with db.session() as conn:
        data = qc.scorecards(conn)
        rows = data["evaluations"]
        closers = db.rows(conn, "SELECT * FROM closers ORDER BY id")
        names = {c["id"]: c["name"] for c in closers}
        for r in rows:
            r["closer_name"] = names.get(r["closer_id"], "Unassigned")
        if state == "attention":
            rows = [r for r in rows if r["state"]["attention"]]
        elif state:
            rows = [r for r in rows if r["state"]["state"] == state]
        if closer:
            rows = [r for r in rows if str(r["closer_id"]) == closer]
        if q:
            rows = [r for r in rows if q.lower() in r["lead_name"].lower()]
        rows = sorted(rows, key=lambda r: (not r["state"]["attention"], r["total"] if r["total"] is not None else 101))
        return page(request, "conversations.html", conn, rows=rows, closers=closers, f_state=state, f_closer=closer, f_q=q)


@app.get("/conversations/{conversation_id}")
def conversation_detail(request: Request, conversation_id: int):
    with db.session() as conn:
        conv = db.one(conn, "SELECT * FROM conversations WHERE id=?", (conversation_id,))
        if not conv:
            raise HTTPException(404)
        _, messages, lead = qc.load_conversation(conn, conversation_id)
        evaluation = db.one(conn, "SELECT * FROM evaluations WHERE conversation_id=? ORDER BY id DESC LIMIT 1", (conversation_id,))
        if evaluation:
            evaluation["categories"] = db.unj(evaluation["categories"], [])
            evaluation["weaknesses"] = db.unj(evaluation["weaknesses"], [])
            evaluation["scorable"] = any(c["score"] is not None for c in evaluation["categories"])
        state = qc.follow_up_state(messages, clock.now(), config.load("rubric"), bool(conv["closed"]))
        cited: dict[str, str] = {}
        for c in (evaluation or {}).get("categories", []):
            if c["evidence_message_id"]:
                cited[c["evidence_message_id"]] = ", ".join(filter(None, [cited.get(c["evidence_message_id"]), c["label"]]))
        return page(request, "conversation.html", conn, badges=[lead["data_label"]], conv=conv, messages=messages, lead=lead,
                    evaluation=evaluation, state=state, cited=cited,
                    closer=db.one(conn, "SELECT * FROM closers WHERE id=?", (conv["closer_id"],)),
                    suggestions=db.rows(conn, "SELECT * FROM suggestions WHERE conversation_id=? AND status!='superseded' ORDER BY id DESC", (conversation_id,)),
                    history=db.scalar(conn, "SELECT COUNT(*) FROM evaluations WHERE conversation_id=?", (conversation_id,)))


@app.post("/suggestions/{suggestion_id}/decide")
async def suggestion_decide(request: Request, suggestion_id: int):
    data = await form(request)
    with db.session() as conn:
        s = db.one(conn, "SELECT conversation_id FROM suggestions WHERE id=?", (suggestion_id,))
        if not s:
            raise HTTPException(404)
        url = f"/conversations/{s['conversation_id']}"
        try:
            done = qc.decide_suggestion(conn, suggestion_id, data.get("action", ""), by=data.get("by") or "demo manager", text=data.get("text"))
        except ValueError as exc:
            return back(url, err=str(exc))
    note = {"approved": "Approved.", "edited": "Edited version approved.", "rejected": "Rejected. Nothing was sent."}[done["status"]]
    if done["status"] != "rejected":
        note += " Handed to the GHL adapter (mock: recorded, not sent to anyone)." if done["sent"] else " Not sent: live sending is switched off."
    return back(url, msg=note)


@app.post("/conversations/{conversation_id}/review")
def conversation_review(conversation_id: int):
    with db.session() as conn:
        qc.review(conn, conversation_id)
    return back(f"/conversations/{conversation_id}", msg="Conversation re-scored with the current rubric.")


@app.get("/closer-intelligence")
def closer_intelligence(request: Request):
    with db.session() as conn:
        data = qc.scorecards(conn)
        return page(request, "closer_intelligence.html", conn, data=data, rubric=config.load("rubric"),
                    alerts=db.rows(conn, "SELECT * FROM alerts ORDER BY id DESC LIMIT 12"))


# ---------------------------------------------------------------- module 2

@app.get("/applications")
def applications(request: Request, grade: str = ""):
    with db.session() as conn:
        rows = db.rows(conn, """
            SELECT a.*, l.name AS lead_name, l.source AS lead_source, l.data_label,
                   (SELECT d.outcome FROM allocation_decisions d WHERE d.application_id=a.id ORDER BY d.id DESC LIMIT 1) AS outcome,
                   (SELECT c.name FROM allocation_decisions d JOIN closers c ON c.id=d.chosen_closer_id WHERE d.application_id=a.id ORDER BY d.id DESC LIMIT 1) AS closer_name
            FROM applications a JOIN leads l ON l.id=a.lead_id ORDER BY a.submitted_at DESC, a.id DESC""")
        counts: dict[str, int] = {}
        for r in rows:
            counts[r["grade"]] = counts.get(r["grade"], 0) + 1
        if grade:
            rows = [r for r in rows if r["grade"] == grade]
        return page(request, "applications.html", conn, rows=rows[:120], total=len(rows), counts=counts, f_grade=grade,
                    rules=config.load("grading"))


@app.post("/applications/new")
async def application_new(request: Request):
    data = await form(request)
    name = (data.pop("name", "") or "").strip()
    email = (data.pop("email", "") or "").strip()
    if not name or not email:
        return back("/applications", err="Name and email are required.")
    with db.session() as conn:
        result = allocation.submit_application(conn, contact={"name": name, "email": email}, answers=data, source="Demo form")
        writeback.application_result(conn, result, key=f"wb:app:{result['application_id']}")
    return back(f"/applications/{result['application_id']}", msg=f"Graded {result['grading']['grade']} in {result['elapsed_ms']} ms.")


@app.get("/applications/{application_id}")
def application_detail(request: Request, application_id: int):
    with db.session() as conn:
        app_row = db.one(conn, "SELECT * FROM applications WHERE id=?", (application_id,))
        if not app_row:
            raise HTTPException(404)
        lead = db.one(conn, "SELECT * FROM leads WHERE id=?", (app_row["lead_id"],))
        decisions = db.rows(conn, "SELECT d.*, c.name AS closer_name FROM allocation_decisions d LEFT JOIN closers c ON c.id=d.chosen_closer_id"
                                  " WHERE d.application_id=? ORDER BY d.id DESC", (application_id,))
        return page(request, "application.html", conn, badges=[lead["data_label"]], app=app_row, lead=lead,
                    grading=db.unj(app_row["grading"], {}), answers=db.unj(app_row["answers"], {}), decisions=decisions,
                    writes=db.rows(conn, "SELECT * FROM ghl_writes WHERE target=? ORDER BY id DESC LIMIT 10", (lead["ext_id"],)),
                    other_apps=db.scalar(conn, "SELECT COUNT(*) FROM applications WHERE lead_id=?", (lead["id"],)))


@app.get("/allocation")
def allocation_page(request: Request, show: str = ""):
    with db.session() as conn:
        # By default the log shows decisions where a closer was chosen or capacity ran out; routing to the
        # qualification / disqualified / review queues is one click away.
        where = "" if show == "all" else "WHERE d.chosen_closer_id IS NOT NULL OR d.outcome='queued:no_capacity'"
        decisions = db.rows(conn, f"""SELECT d.*, l.name AS lead_name, c.name AS closer_name FROM allocation_decisions d
            JOIN leads l ON l.id=d.lead_id LEFT JOIN closers c ON c.id=d.chosen_closer_id {where} ORDER BY d.id DESC LIMIT 80""")
        total_decisions = db.scalar(conn, "SELECT COUNT(*) FROM allocation_decisions")
        for d in decisions:
            d["inputs"] = db.unj(d["inputs"], {})
        queue = db.rows(conn, """SELECT w.*, l.name AS lead_name, a.grade FROM waiting_queue w JOIN leads l ON l.id=w.lead_id
            LEFT JOIN applications a ON a.id=w.application_id WHERE w.status='waiting' ORDER BY w.id DESC""")
        perf = {c["id"]: c for c in revenue.snapshot(conn)["closers"]}
        closers = db.rows(conn, "SELECT * FROM closers ORDER BY id")
        now = clock.now()
        for c in closers:
            c["free"], c["capacity"] = calendar.capacity(conn, c, now)
            c["perf"] = perf.get(c["id"])
            c["specialisations"] = db.unj(c["specialisations"], [])
            c["grades"] = db.unj(c["grades"], [])
            c["available"] = calendar.is_available(c, now)
        return page(request, "allocation.html", conn, decisions=decisions, queue=queue, closers=closers,
                    policy=config.load("allocation"), show=show, total_decisions=total_decisions,
                    queue_counts={r["queue"]: r["n"] for r in db.rows(conn, "SELECT queue, COUNT(*) AS n FROM waiting_queue WHERE status='waiting' GROUP BY queue")})


@app.get("/allocation/{decision_id}")
def allocation_detail(request: Request, decision_id: int):
    with db.session() as conn:
        d = db.one(conn, "SELECT d.*, l.name AS lead_name, c.name AS closer_name FROM allocation_decisions d JOIN leads l ON l.id=d.lead_id"
                         " LEFT JOIN closers c ON c.id=d.chosen_closer_id WHERE d.id=?", (decision_id,))
        if not d:
            raise HTTPException(404)
        replayed = allocation.replay_decision(d)
        d["inputs"] = db.unj(d["inputs"], {})
        d["candidates"] = sorted(db.unj(d["candidates"], []), key=lambda c: (not c["eligible"], -c.get("score", 0)))
        first = next((c for c in d["candidates"] if c["closer_id"] == replayed), None)
        return page(request, "allocation_detail.html", conn, d=d, replayed=first,
                    appointment=db.one(conn, "SELECT * FROM appointments WHERE ext_id=?", (d["appointment_ext_id"],)) if d["appointment_ext_id"] else None,
                    closers=db.rows(conn, "SELECT * FROM closers WHERE active=1 ORDER BY id"),
                    overrides=db.rows(conn, "SELECT d.*, c.name AS closer_name FROM allocation_decisions d LEFT JOIN closers c ON c.id=d.chosen_closer_id WHERE d.override_of=?", (decision_id,)))


@app.post("/allocation/{decision_id}/override")
async def allocation_override(request: Request, decision_id: int):
    data = await form(request)
    with db.session() as conn:
        try:
            new = allocation.override(conn, decision_id=decision_id, closer_id=int(data.get("closer_id") or 0),
                                      by=data.get("by") or "demo manager", why=data.get("why") or "")
        except (calendar.BookingError, ValueError, StopIteration) as exc:
            return back(f"/allocation/{decision_id}", err=str(exc) or "Override failed.")
    return back(f"/allocation/{new['id']}", msg="Override applied and recorded as a new decision.")


@app.post("/queue/{entry_id}/retry")
def queue_retry(entry_id: int):
    with db.session() as conn:
        entry = db.one(conn, "SELECT w.*, a.grade, a.score, a.grading FROM waiting_queue w LEFT JOIN applications a ON a.id=w.application_id WHERE w.id=?", (entry_id,))
        if not entry:
            raise HTTPException(404)
        if entry["queue"] != "no_capacity":
            return back("/allocation", err="Only the no-capacity queue is retried automatically; other queues need a human decision.")
        answers = (db.unj(entry["grading"], {}) or {}).get("answers", {})
        d = allocation.allocate(conn, lead_id=entry["lead_id"], grade=entry["grade"] or "B", score=entry["score"],
                                business_type=answers.get("business_type"), application_id=entry["application_id"], trigger="queue_retry")
    return back(f"/allocation/{d['id']}", msg=f"Retry result: {d['outcome']}.")


@app.get("/calendars")
def calendars(request: Request):
    with db.session() as conn:
        now = clock.now()
        closers = db.rows(conn, "SELECT * FROM closers ORDER BY id")
        lead_names = {r["id"]: r["name"] for r in db.rows(conn, "SELECT id, name FROM leads")}
        for c in closers:
            c["plan"] = calendar.day_plan(conn, c, now)
            c["available"] = calendar.is_available(c, now)
            for day in c["plan"]:
                for slot in day["slots"]:
                    slot["local"] = slot["start"].strftime("%H:%M")
                    if slot["appointment"]:
                        slot["lead_name"] = lead_names.get(slot["appointment"]["lead_id"], "?")
        return page(request, "calendars.html", conn, closers=closers, policy=config.load("allocation"),
                    reassigned=db.rows(conn, """SELECT a.*, l.name AS lead_name, c.name AS closer_name FROM appointments a JOIN leads l ON l.id=a.lead_id
                        LEFT JOIN closers c ON c.id=a.closer_id WHERE a.status IN ('reassigned','cancelled','rescheduled') AND a.start_utc>? ORDER BY a.status_at DESC LIMIT 10""",
                                       (clock.iso(now),)))


@app.post("/closers/{closer_id}/availability")
async def closer_availability(request: Request, closer_id: int):
    data = await form(request)
    with db.session() as conn:
        if data.get("action") == "available":
            allocation.set_unavailable(conn, closer_id, None)
            return back("/calendars", msg="Closer marked available again.")
        days = max(1, min(int(data.get("days") or 2), 30))
        moved = allocation.set_unavailable(conn, closer_id, clock.now() + timedelta(days=days), data.get("why") or "out of office")
    booked = sum(1 for m in moved if m["outcome"] == "booked")
    return back("/calendars", msg=f"Closer marked unavailable for {days} day(s). {len(moved)} appointment(s) affected: "
                                  f"{booked} moved to another closer, {len(moved) - booked} sent to the waiting queue.")


# ---------------------------------------------------------------- module 3

def _range(request: Request) -> tuple[str | None, str | None]:
    return (request.query_params.get("from") or None, request.query_params.get("to") or None)


@app.get("/sales")
def sales(request: Request):
    date_from, date_to = _range(request)
    with db.session() as conn:
        snap = revenue.snapshot(conn, date_from, date_to)
        return page(request, "sales.html", conn, snap=snap, org=snap["org"], date_from=date_from or "", date_to=date_to or "",
                    policy=config.load("attribution"), dispositions=config.load("dispositions"))


@app.get("/revenue")
def revenue_page(request: Request):
    date_from, date_to = _range(request)
    with db.session() as conn:
        snap = revenue.snapshot(conn, date_from, date_to)
        return page(request, "revenue.html", conn, snap=snap, org=snap["org"], recon=revenue.reconciliation(conn),
                    policy=config.load("attribution"), date_from=date_from or "", date_to=date_to or "",
                    paying=[l for l in snap["leads"] if l["cash_gross"] or l["closed_value"]],
                    cash_calls=[c for c in snap["calls"] if c["cash_gross"] or c["won"] or c["attributable"]],
                    duplicates=db.rows(conn, "SELECT * FROM deliveries WHERE duplicate=1 ORDER BY id DESC LIMIT 10"))


@app.post("/revenue/reconcile/pull")
def revenue_pull():
    with db.session() as conn:
        pulled = revenue.pull_missing_from_processor(conn)
    return back("/revenue#reconciliation", msg=f"Reconciliation pulled {pulled} missing transaction(s) from the processor ledger.")


@app.post("/revenue/replay")
def revenue_replay():
    with db.session() as conn:
        before = json.dumps(revenue.snapshot(conn)["org"], sort_keys=True, default=str)
        result = events.replay(conn)
        same = before == json.dumps(revenue.snapshot(conn)["org"], sort_keys=True, default=str)
    return back("/revenue#reconciliation", msg=f"Rebuilt appointments, calls, payments and attribution from {result['events_replayed']} "
                                                f"events. Every organisation number {'matched exactly' if same else 'CHANGED: investigate'}.")


@app.get("/leads/{lead_id}")
def lead_detail(request: Request, lead_id: int):
    with db.session() as conn:
        lead = db.one(conn, "SELECT l.*, c.name AS closer_name FROM leads l LEFT JOIN closers c ON c.id=l.assigned_closer_id WHERE l.id=?", (lead_id,))
        if not lead:
            raise HTTPException(404)
        snap = revenue.snapshot(conn)
        return page(request, "lead.html", conn, badges=[lead["data_label"]], lead=lead,
                    summary=next(l for l in snap["leads"] if l["id"] == lead_id),
                    appointments=[a for a in snap["appointments"] if a["lead_id"] == lead_id],
                    calls=[c for c in snap["calls"] if c["lead_id"] == lead_id],
                    payments=[p for p in snap["payments"] if p["lead_id"] == lead_id],
                    applications=db.rows(conn, "SELECT * FROM applications WHERE lead_id=? ORDER BY id DESC", (lead_id,)),
                    conversations=db.rows(conn, "SELECT * FROM conversations WHERE lead_id=?", (lead_id,)),
                    lead_events=db.rows(conn, "SELECT e.*, p.status AS p_status, p.result AS p_result FROM events e LEFT JOIN event_processing p ON p.event_id=e.event_id"
                                              " WHERE e.payload LIKE ? ORDER BY e.occurred_at, e.id LIMIT 60", (f'%"{lead["ext_id"]}"%',)))


EXPORTS = {
    "payments": (["transaction_id", "paid_at", "lead_name", "kind", "status", "currency", "amount", "signed_amount",
                  "attributed_call_id", "attributed_closer", "attribution_rule", "refund_of", "source_event_id"],
                 lambda s: [[p["transaction_id"], p["paid_at"], p["lead_name"], p["kind"], p["status"], p["currency"],
                             f"{p['amount_cents'] / 100:.2f}", f"{p['signed_cents'] / 100:.2f}", p["sales_call_id"] or "",
                             p["closer_name"] or "", p["rule"] or "", p["refund_of"] or "", p["source_event_id"]] for p in s["payments"]]),
    "leads": (["lead_id", "name", "source", "grade", "assigned_closer", "appointments", "attended_calls", "cash_gross",
               "refunds", "cash_net", "closed_value", "outstanding", "data_label"],
              lambda s: [[l["ext_id"], l["name"], l["source"], l["grade"] or "", l["closer_name"], l["appointments"], l["calls"],
                          f"{l['cash_gross'] / 100:.2f}", f"{l['refunds'] / 100:.2f}", f"{l['cash_net'] / 100:.2f}",
                          f"{l['closed_value'] / 100:.2f}", "" if l["outstanding"] is None else f"{l['outstanding'] / 100:.2f}",
                          l["data_label"]] for l in s["leads"]]),
    "calls": (["call_id", "appointment_id", "occurred_at", "lead_name", "closer", "grade", "disposition", "internal_status",
               "attended", "won", "cash_gross", "refunds", "cash_net", "payments"],
              lambda s: [[c["id"], c["appointment_ext_id"], c["occurred_at"], c["lead_name"], c["closer_name"], c["grade"] or "",
                          c["disposition_raw"], c["disposition"], c["attended"], c["won"], f"{c['cash_gross'] / 100:.2f}",
                          f"{c['cash_refunds'] / 100:.2f}", f"{c['cash_net'] / 100:.2f}", c["payment_count"]] for c in s["calls"]]),
    "closers": (["closer", "booked", "showed", "no_show", "unknown", "show_rate_pct", "attended_calls", "qualified", "deals",
                 "conversion_pct", "cash_gross", "refunds", "cash_net", "cash_per_attended_call", "avg_deal"],
                lambda s: [[c["name"], c["appointments"]["booked"], c["show"]["numerator"], c["appointments"]["noshow"],
                            c["show"]["unknown"], "" if c["show"]["rate"] is None else c["show"]["rate"], c["calls_attended"],
                            c["qualified"], c["deals"], "" if c["conversion"] is None else c["conversion"],
                            f"{c['cash_gross'] / 100:.2f}", f"{c['refunds'] / 100:.2f}", f"{c['cash_net'] / 100:.2f}",
                            "" if c["cash_per_attended_call"] is None else f"{c['cash_per_attended_call'] / 100:.2f}",
                            "" if c["avg_deal"] is None else f"{c['avg_deal'] / 100:.2f}"] for c in s["closers"]]),
    "appointments": (["appointment_id", "start_utc", "lead_name", "status", "show_rate_outcome", "basis", "set_by"],
                     lambda s: [[a["ext_id"], a["start_utc"], a["lead_name"], a["status"], a["outcome"], a["basis"], a["set_by"]]
                                for a in s["appointments"]]),
}


@app.get("/export/{name}.csv")
def export_csv(request: Request, name: str):
    if name not in EXPORTS:
        raise HTTPException(404)
    date_from, date_to = _range(request)
    with db.session() as conn:
        snap = revenue.snapshot(conn, date_from, date_to)
    header, build = EXPORTS[name]
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(header)
    writer.writerows(build(snap))
    return Response(buffer.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})


# ---------------------------------------------------------------- module 4

def _current_campaign(conn, campaign_id: int | None):
    if campaign_id:
        return db.one(conn, "SELECT * FROM campaigns WHERE id=?", (campaign_id,))
    return db.one(conn, "SELECT * FROM campaigns WHERE name!='GHL workflow queue' ORDER BY (status='running') DESC, started_at DESC, id DESC LIMIT 1")


def _recent_calls(conn, campaign_id: int, limit: int = 14) -> list[dict]:
    return db.rows(conn, """SELECT v.id, v.provider_call_id, v.state, v.disposition, v.attempt, v.duration_s, v.started_at, v.data_label,
        v.appointment_ext_id, c.name, c.timezone FROM voice_calls v JOIN dial_contacts c ON c.id=v.contact_id
        WHERE v.campaign_id=? ORDER BY COALESCE(v.ended_at, v.started_at) DESC, v.id DESC LIMIT ?""", (campaign_id, limit))


@app.get("/setter")
def setter(request: Request, campaign: int | None = None):
    with db.session() as conn:
        current = _current_campaign(conn, campaign)
        provider = voice.retell()
        return page(request, "setter.html", conn, badges=["SIMULATED"], campaign=current,
                    stats=dialer.stats(conn, current["id"]) if current else None,
                    recent=_recent_calls(conn, current["id"]) if current else [],
                    booked=db.rows(conn, """SELECT v.id, c.name, a.start_utc, cl.name AS closer_name FROM voice_calls v JOIN dial_contacts c ON c.id=v.contact_id
                        JOIN appointments a ON a.ext_id=v.appointment_ext_id LEFT JOIN closers cl ON cl.id=a.closer_id
                        WHERE v.campaign_id=? ORDER BY v.id DESC LIMIT 8""", (current["id"],)) if current else [],
                    retell_configured=bool(provider), retell_ready=provider.readiness() if provider else None,
                    retell_settings=config.load("dialer").get("providers", {}).get("retell", {}),
                    eleven_agent_id=config.elevenlabs_agent_id() if voice.elevenlabs() else None,
                    eleven_last_sync=db.get_setting(conn, "elevenlabs.last_sync"),
                    first_name=(request.query_params.get("first_name") or "there").strip()[:40],
                    live_calls=db.rows(conn, "SELECT * FROM voice_calls WHERE provider IN ('elevenlabs','retell') ORDER BY started_at DESC, id DESC LIMIT 10"),
                    sim=config.load("dialer")["simulator"])


@app.get("/api/setter/stats")
def setter_stats(campaign: int):
    with db.session() as conn:
        return {**dialer.stats(conn, campaign), "recent": _recent_calls(conn, campaign)}


@app.get("/events/setter")
async def setter_stream(request: Request, campaign: int):
    async def stream():
        while not await request.is_disconnected():
            with db.session() as conn:
                data = {**dialer.stats(conn, campaign), "recent": _recent_calls(conn, campaign)}
            yield f"data: {json.dumps(data, default=str)}\n\n"
            if data.get("status") in ("completed", "stopped", "draft") and not data.get("in_progress"):
                await asyncio.sleep(3)
            else:
                await asyncio.sleep(0.8)
    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/campaigns/new")
async def campaign_new(request: Request):
    data = await form(request)
    overrides = {}
    for key, cast in (("dials_per_minute", float), ("max_concurrency", int), ("max_attempts", int), ("speed", float)):
        if data.get(key):
            try:
                overrides[key] = cast(data[key])
            except ValueError:
                return back("/campaigns", err=f"{key} must be a number.")
    try:
        contacts = int(data.get("contacts") or 300)
    except ValueError:
        return back("/campaigns", err="Contacts must be a number.")
    if not 200 <= contacts <= 500:
        return back("/campaigns", err="Simulated campaigns take 200 to 500 leads.")
    with db.session() as conn:
        cid = dialer.create_campaign(conn, (data.get("name") or "Simulated campaign").strip()[:80] + " (simulated)", contacts, overrides)
    return back(f"/setter?campaign={cid}", msg="Campaign created in draft. Press Start to begin dialling (simulated).")


@app.post("/campaigns/{campaign_id}/{action}")
def campaign_action(campaign_id: int, action: str):
    with db.session() as conn:
        if action == "start":
            if dialer.emergency_stopped(conn):
                return back(f"/setter?campaign={campaign_id}", err="Emergency stop is active. Clear it first.")
            dialer.start(conn, campaign_id)
        elif action == "pause":
            dialer.pause(conn, campaign_id)
        else:
            raise HTTPException(404)
    return back(f"/setter?campaign={campaign_id}", msg=f"Campaign {action} requested.")


@app.post("/setter/emergency-stop")
def setter_emergency_stop():
    with db.session() as conn:
        dialer.emergency_stop(conn, True)
    return back("/setter", msg="EMERGENCY STOP: all dialling halted and in-flight calls hung up.")


@app.post("/setter/emergency-clear")
def setter_emergency_clear():
    with db.session() as conn:
        dialer.emergency_stop(conn, False)
    return back("/setter", msg="Emergency stop cleared. Stopped campaigns stay stopped; start a new one to dial again.")


@app.post("/setter/elevenlabs/sync")
def setter_elevenlabs_sync():
    with db.session() as conn:
        try:
            result = dialer.sync_elevenlabs(conn)
        except Exception as exc:  # noqa: BLE001 - show the kind of failure, never a secret
            return back("/setter#live", err=f"ElevenLabs sync failed ({type(exc).__name__}).")
    if not result["configured"]:
        return back("/setter#live", err="ElevenLabs is not configured (ELEVENLABS_API_KEY and ~/.elevenlabs/agent_id).")
    return back("/setter#live", msg=f"Synced ElevenLabs: {result['new']} new conversation(s), {result['updated']} completed, "
                                    f"{result['booked']} booked through Module 2 allocation.")


@app.post("/setter/test-call")
def setter_test_call():
    with db.session() as conn:
        try:
            call = dialer.place_test_call(conn)
        except Exception as exc:  # noqa: BLE001 - show the reason, never a stack trace or a secret
            return back("/setter", err=f"Test call not placed: {str(exc)[:200] if isinstance(exc, RuntimeError) else type(exc).__name__}")
    return back(f"/calls/{call['id']}", msg="Real test call placed through Retell to TEST_CALL_NUMBER. Refresh for the outcome.")


@app.get("/calls/{call_id}")
def call_detail(request: Request, call_id: int):
    with db.session() as conn:
        call = db.one(conn, "SELECT * FROM voice_calls WHERE id=?", (call_id,))
        if not call:
            raise HTTPException(404)
        if call["state"] in ("dialing", "in_progress") and call["provider"] in ("retell", "elevenlabs"):
            try:
                if call["provider"] == "retell":
                    dialer.refresh_test_call(conn, call_id)
                else:
                    dialer.sync_elevenlabs(conn)
                call = db.one(conn, "SELECT * FROM voice_calls WHERE id=?", (call_id,))
            except Exception:  # noqa: BLE001 - provider hiccup: show what we have
                pass
        contact = db.one(conn, "SELECT * FROM dial_contacts WHERE id=?", (call["contact_id"],)) if call["contact_id"] else None
        return page(request, "call.html", conn, badges=[call["data_label"]], call=call, contact=contact,
                    transcript=db.unj(call["transcript"], []), plan=db.unj(call["plan"], {}),
                    audit=db.rows(conn, "SELECT * FROM dial_audit WHERE contact_id=? ORDER BY id", (call["contact_id"],)) if contact else [],
                    attempts=db.rows(conn, "SELECT * FROM voice_calls WHERE contact_id=? ORDER BY id", (call["contact_id"],)) if contact else [],
                    appointment=db.one(conn, "SELECT a.*, c.name AS closer_name FROM appointments a LEFT JOIN closers c ON c.id=a.closer_id WHERE a.ext_id=?",
                                       (call["appointment_ext_id"],)) if call["appointment_ext_id"] else None,
                    decision=db.one(conn, "SELECT * FROM allocation_decisions WHERE appointment_ext_id=?", (call["appointment_ext_id"],)) if call["appointment_ext_id"] else None)


@app.get("/campaigns")
def campaigns(request: Request):
    with db.session() as conn:
        rows = db.rows(conn, "SELECT * FROM campaigns ORDER BY id DESC")
        for r in rows:
            r["stats"] = dialer.stats(conn, r["id"])
        return page(request, "campaigns.html", conn, badges=["SIMULATED"], campaigns=rows, cfg=config.load("dialer"),
                    suppressed=db.rows(conn, "SELECT * FROM suppression_list ORDER BY added_at DESC LIMIT 20"),
                    blocked=db.rows(conn, """SELECT a.*, c.name, c.phone, c.timezone FROM dial_audit a JOIN dial_contacts c ON c.id=a.contact_id
                        WHERE a.decision='blocked' ORDER BY a.id DESC LIMIT 15"""))


@app.get("/capacity")
def capacity(request: Request):
    with db.session() as conn:
        return page(request, "capacity.html", conn, badges=["SIMULATED"], est=dialer.capacity_estimate(dict(request.query_params)),
                    cfg=config.load("dialer"))


# ---------------------------------------------------------------- system

def adapter_status(conn) -> list[dict]:
    g = ghl.get()
    provider = voice.retell()
    retell_health = provider.health() if provider else None
    eleven = voice.elevenlabs()
    eleven_health = eleven.health() if eleven else None
    providers = config.load("dialer").get("providers", {})
    retell_enabled = bool(provider) and bool(providers.get("retell", {}).get("test_calls_enabled", False))
    last = lambda prefix: db.one(conn, "SELECT type, received_at FROM events WHERE source LIKE ? ORDER BY id DESC LIMIT 1", (prefix + "%",))  # noqa: E731
    model = llm.get()
    return [
        {"name": "GoHighLevel (CRM, calendars, conversations)", "mode": g.mode, "label": config.ghl_label(), **g.health(),
         "last": last("ghl."), "notes": "Token file: GHL_TOKEN_FILE (default ~/.ghl/test.token). Location: GHL_LOCATION_ID or ~/.ghl/location_id."},
        {"name": "GHL webhooks (workflow Webhook action)", "mode": "ready" if config.webhook_secret() else "closed",
         "label": "SANDBOX" if config.webhook_secret() else "MOCKED", "ok": bool(config.webhook_secret()),
         "detail": "Shared secret configured: POST /webhooks/ghl/workflow accepts X-OS-Secret or an os_secret field." if config.webhook_secret()
         else "No OS_WEBHOOK_SECRET set, so every webhook is rejected (fails closed).", "last": last("ghl.workflow"),
         "notes": "Ed25519 X-GHL-Signature is verified on /webhooks/ghl when GHL_WEBHOOK_PUBLIC_KEY is set: "
                  + ("key configured." if config.ghl_webhook_public_key() else "no key configured, signed deliveries are rejected.")},
        {"name": "LLM (scoring free text, drafting replies)", "mode": model.mode, "label": "LIVE" if model.mode == "live" else "MOCKED",
         **model.health(), "last": None, "notes": f"Evaluator in use: {model.label}."},
        {"name": "Voice: campaign dialler", "mode": "simulator", "label": "SIMULATED", **voice.simulator().health(), "last": last("voice.simulator"),
         "notes": "Campaigns never use the real provider."},
        {"name": "Voice: ElevenLabs (live browser conversations)", "mode": "live" if eleven else "not configured",
         "label": "LIVE" if eleven else None, "ok": bool(eleven_health and eleven_health["ok"]),
         "detail": eleven_health["detail"] if eleven_health else "No ELEVENLABS_API_KEY or no ~/.elevenlabs/agent_id. The live panel is hidden.",
         "last": last("voice.elevenlabs"),
         "notes": "Browser conversations only: this account has no phone numbers, so it cannot dial anyone. Conversations are pulled into the call log every "
                  f"{providers.get('elevenlabs', {}).get('poll_seconds', 30)} s and on demand."},
        {"name": "Voice: Retell (outbound phone, test number only)", "mode": "not connected" if not retell_enabled else "live",
         "label": "LIVE" if provider and retell_enabled else None, "ok": bool(retell_health and retell_health["ok"]) and retell_enabled,
         "detail": (providers.get("retell", {}).get("status_note") if provider and not retell_enabled else
                    retell_health["detail"] if retell_health else "No key at ~/.retell/key. The test-call button is disabled."),
         "last": last("voice.retell"), "concurrency": (retell_health or {}).get("concurrency"),
         "notes": ((retell_health["detail"] + " ") if retell_health else "")
                  + ("Missing for a test call: " + ", ".join(provider.readiness()["missing"]) + "." if provider and not provider.readiness()["ready"] else
                     "Would dial TEST_CALL_NUMBER only." if provider else "")},
        {"name": "Payments (processor ledger)", "mode": "mock", "label": "MOCKED", "ok": True,
         "detail": "Payment events arrive as webhooks; the processor ledger used for reconciliation is a mock table.",
         "last": last("seed.processor"), "notes": "Live: read GHL payments transactions, or Stripe directly if the client bills outside GHL."},
    ]


@app.get("/integrations")
def integrations(request: Request):
    with db.session() as conn:
        return page(request, "integrations.html", conn, adapters=adapter_status(conn),
                    deliveries=db.rows(conn, "SELECT * FROM deliveries ORDER BY id DESC LIMIT 25"),
                    delivery_counts=db.one(conn, "SELECT COUNT(*) AS total, SUM(duplicate) AS duplicates FROM deliveries"),
                    recent=db.rows(conn, "SELECT e.*, p.status AS p_status, p.error AS p_error, p.result AS p_result FROM events e"
                                         " LEFT JOIN event_processing p ON p.event_id=e.event_id ORDER BY e.id DESC LIMIT 30"),
                    failed=db.rows(conn, "SELECT e.event_id, e.type, e.source, e.received_at, p.error FROM event_processing p JOIN events e ON e.event_id=p.event_id"
                                         " WHERE p.status='failed' ORDER BY e.id DESC LIMIT 15"),
                    writes=db.rows(conn, "SELECT * FROM ghl_writes ORDER BY id DESC LIMIT 25"),
                    counts={"events": db.scalar(conn, "SELECT COUNT(*) FROM events"),
                            "by_source": db.rows(conn, "SELECT source, data_label, COUNT(*) AS n FROM events GROUP BY source, data_label ORDER BY n DESC")},
                    mapping=config.ghl_mapping())


@app.get("/events/{event_id}")
def event_detail(request: Request, event_id: str):
    with db.session() as conn:
        event = db.one(conn, "SELECT e.*, p.status AS p_status, p.error AS p_error, p.result AS p_result, p.processed_at FROM events e"
                             " LEFT JOIN event_processing p ON p.event_id=e.event_id WHERE e.event_id=?", (event_id,))
        if not event:
            raise HTTPException(404)
        return page(request, "event.html", conn, badges=[event["data_label"]], event=event,
                    payload=db.unj(event["payload"], {}), result=db.unj(event["p_result"], None),
                    deliveries=db.rows(conn, "SELECT * FROM deliveries WHERE event_id=? ORDER BY id", (event_id,)))


@app.get("/settings")
def settings(request: Request):
    with db.session() as conn:
        return page(request, "settings.html", conn, configs={n: config.raw_text(n) for n in config.CONFIG_NAMES},
                    seeded_at=db.get_setting(conn, "seeded_at"), config_dir=str(config.config_dir()),
                    real_events=real_event_count(conn),
                    counts={t: db.scalar(conn, f"SELECT COUNT(*) FROM {t}") for t in
                            ("closers", "leads", "applications", "conversations", "appointments", "sales_calls", "payments", "events")})


@app.post("/settings/rescore")
def settings_rescore():
    with db.session() as conn:
        n = qc.review_all(conn)
    return back("/closer-intelligence", msg=f"Re-scored {n} conversations with the current rubric.yaml.")


def real_event_count(conn) -> int:
    """Events that did not come from the seed, the scenarios or the simulator: real GHL or live-provider traffic."""
    return db.scalar(conn, "SELECT COUNT(*) FROM events WHERE data_label IN ('SANDBOX','LIVE')") or 0


@app.post("/settings/reset")
def settings_reset():
    with db.session() as conn:
        real = real_event_count(conn)
    if real:
        # The event log is the record of what happened. Once real events are in it, the UI will not wipe it.
        return back("/settings", err=f"Not reset: the event log holds {real} real (SANDBOX/LIVE) event(s). "
                                     "To wipe everything on purpose, stop the app and run `make demo`.")
    dialer.engine.stop()
    db.reset_file()
    with db.session() as conn:
        seed.run(conn)
    if os.environ.get("OS_DISABLE_ENGINE") != "1":
        dialer.engine.start()
    return back("/", msg="Demo data reset to the deterministic seed.")


# ---------------------------------------------------------------- JSON API

@app.post("/api/applications/grade")
async def api_grade(request: Request):
    """Grade an application and (unless allocate=false) allocate a closer and book a slot. See docs/API.md."""
    try:
        body = json.loads(await request.body() or b"{}")
    except ValueError:
        return JSONResponse({"ok": False, "error": "body is not JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "body must be an object"}, status_code=400)
    answers = body.get("answers") if isinstance(body.get("answers"), dict) else {}
    contact = body.get("contact") if isinstance(body.get("contact"), dict) else {}
    if body.get("dry_run"):
        return {"ok": True, "dry_run": True, "grading": grading.grade(answers)}
    if not (contact.get("id") or contact.get("email") or contact.get("phone")):
        return JSONResponse({"ok": False, "error": "contact.id, contact.email or contact.phone is required (or send dry_run=true)"}, status_code=422)
    label = str(body.get("label") or ("SANDBOX" if config.ghl_mode() == "live" else "MOCKED")).upper()
    if label not in ("MOCKED", "SANDBOX", "LIVE"):
        return JSONResponse({"ok": False, "error": "label must be MOCKED, SANDBOX or LIVE"}, status_code=422)
    with db.session() as conn:
        result = allocation.submit_application(conn, contact=contact, answers=answers, source=str(body.get("source") or "API"),
                                               label=label, allocate_now=body.get("allocate", True) is not False)
        writes = writeback.application_result(conn, result, key=f"wb:app:{result['application_id']}") if body.get("write_back") else []
    g, d, appt, closer = result["grading"], result["decision"], result["appointment"], result["closer"]
    return {"ok": True, "application_id": result["application_id"], "lead_id": result["lead"]["id"], "contact_id": result["lead"]["ext_id"],
            "grade": g["grade"], "score": g["score"], "explanation": g["explanation"], "criteria": g["criteria"], "missing": g["missing"],
            "next_action": g["next_action"], "rule_version": g["rule_version"], "model_version": g["model_version"],
            "allocation": None if not d else {"decision_id": d["id"], "outcome": d["outcome"], "strategy": d["strategy"], "reason": d["reason"],
                                              "closer": {"key": closer["key"], "name": closer["name"]} if closer else None},
            "slot": None if not appt else {"appointment_id": appt["ext_id"], "start_utc": appt["start_utc"], "duration_min": appt["duration_min"]},
            "ghl_writes": [{"operation": w["operation"], "status": w["status"], "detail": w.get("detail")} for w in writes],
            "elapsed_ms": result["elapsed_ms"], "data_label": label}


@app.get("/api/metrics/summary")
def api_metrics(request: Request):
    date_from, date_to = _range(request)
    with db.session() as conn:
        snap = revenue.snapshot(conn, date_from, date_to)
        recon = revenue.reconciliation(conn)
        labels = {r["data_label"]: r["n"] for r in db.rows(conn, "SELECT data_label, COUNT(*) AS n FROM leads GROUP BY data_label")}
    org = snap["org"]
    return {
        "ok": True, "range": snap["range"], "policy_version": snap["policy_version"], "currency": config.load("attribution")["currency"],
        "amounts_in": "cents", "leads": org["leads"],
        "cash": {"gross": org["cash_gross"], "refunds": org["refunds"], "net": org["cash_net"], "attributed_net": org["attributed_net"],
                 "unattributed_net": org["unattributed_net"], "failed_payments": org["failed_count"]},
        "cash_per_lead": {"value": org["cash_per_lead"], "numerator": org["cash_net"], "denominator": org["leads"]},
        "cash_per_call": {"value": org["cash_per_call"], "numerator": org["attributed_net"], "denominator": org["calls_attended"]},
        "show_rate": org["show"], "appointments": org["appointments"], "calls_attended": org["calls_attended"], "deals": org["deals"],
        "conversion_pct": org["conversion"], "expected_revenue": org["expected_revenue"], "closed_revenue": org["closed_revenue"],
        "closers": [{"key": c["key"], "name": c["name"], "booked": c["appointments"]["booked"], "attended": c["calls_attended"],
                     "deals": c["deals"], "cash_net": c["cash_net"], "show_rate": c["show"]["rate"], "conversion_pct": c["conversion"]}
                    for c in snap["closers"]],
        "reconciliation": {"difference_vs_processor": recon["difference"], "mismatches": len(recon["mismatches"]),
                           "duplicate_deliveries_ignored": recon["duplicate_deliveries"]},
        "data_labels": labels,
    }
