"""Deterministic demo data. Everything is MOCKED (or SIMULATED for the dialler) and labelled as such.

Module 3 data is seeded by appending events and letting the normal projections run, exactly as a live
webhook would, so the dashboards can be rebuilt from the event log. Dates are relative to the moment of
seeding; every count and amount is fixed (seeded random generator), so each run shows the same numbers.
"""
from __future__ import annotations

import random
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import clock, db, events, leads
from .modules import allocation, dialer, qc

CLOSERS = [
    ("maya", "Maya Chen", "America/New_York", "09:00", "17:00", 5, ["ecommerce", "agency"], ["A", "B"],
     "Senior closer. Strongest on high-value ecommerce and agency leads."),
    ("daniel", "Daniel Okafor", "America/Chicago", "09:00", "17:00", 4, ["coaching", "consulting"], ["A", "B"],
     "Senior closer for coaching and consulting offers."),
    ("priya", "Priya Nair", "Europe/London", "10:00", "18:00", 6, ["saas", "agency"], ["A", "B"],
     "Covers European hours. SaaS and agency."),
    ("tom", "Tom Becker", "America/Denver", "08:00", "16:00", 6, ["generalist", "local_service"], ["B"],
     "Generalist. Takes standard B-grade calls."),
    ("sofia", "Sofia Alvarez", "America/Los_Angeles", "09:00", "17:00", 3, ["coaching", "ecommerce"], ["B"],
     "New closer, ramping up: low daily cap and little history yet."),
]
SOURCES = ["Facebook Ads", "YouTube", "Referral", "Webinar", "Organic"]
FIRST = ["Adam", "Bella", "Caleb", "Dana", "Ethan", "Fiona", "Gavin", "Holly", "Ian", "Julia", "Kyle", "Lena", "Miles",
         "Nina", "Oscar", "Paula", "Reid", "Sara", "Theo", "Vera", "Wade", "Xena", "Yusuf", "Zoe"]
LAST = ["Archer", "Bishop", "Cole", "Drake", "Eaton", "Frost", "Gomez", "Hayes", "Irwin", "Joyce", "Keane", "Lowe",
        "Marsh", "Novak", "Owens", "Pike", "Quinn", "Rowe", "Shaw", "Tate", "Unger", "Voss", "Wolfe", "York"]
CLOSE_RATE = {("maya", "A"): 0.62, ("maya", "B"): 0.35, ("daniel", "A"): 0.50, ("daniel", "B"): 0.42,
              ("priya", "A"): 0.40, ("priya", "B"): 0.38, ("tom", "B"): 0.22, ("sofia", "B"): 0.33}

# (hours ago, direction i=prospect / o=closer, text)
CONVERSATIONS = [
    ("scenario_a", "tom", "Ryan Mitchell", False, [
        (30, "o", "Hi, here's the programme breakdown. It's $6,000 for the 12 weeks."),
        (26, "i", "Hey, saw the breakdown you sent. Honestly $6,000 seems really expensive for what it is."),
        (22, "o", "It is what it is, that's the price. I can knock off 20% if you sign up today only."),
        (21.5, "i", "Hmm. Not sure. Let me think about it."),
    ]),
    ("high_quality", "maya", "Sophie Turner", True, [
        (50, "i", "Hi, I applied yesterday. We're doing about $60k/month on Shopify but our ad costs keep climbing."),
        (49.93, "o", "Hi Sophie, thanks for applying. $60k/month on Shopify is a strong base. What's your blended ROAS right now, and what would you want revenue to look like in 90 days?"),
        (49, "i", "ROAS is about 1.8. I'd love to get to $100k/month."),
        (48.95, "o", "Got it. Going from $60k to $100k at a 1.8 ROAS usually means fixing retention before adding spend. A client of ours went from $55k to $110k in 90 days doing exactly that. How are repeat purchases looking?"),
        (48, "i", "Repeat rate is low, maybe 15%. How much does the programme cost? It sounds expensive."),
        (47.95, "o", "Totally fair question, Sophie, and I understand wanting to know before investing more time. Is it the total investment you're weighing up, or whether it will pay for itself? Lifting repeat rate from 15% to 25% at your volume is worth roughly $6k a month, so the return usually covers it inside a quarter."),
        (47, "i", "Mostly whether it pays for itself. That maths helps."),
        (46.95, "o", "Makes sense. Let's map the numbers properly on a call. Does Tuesday at 10am work? Here's my calendar link if another time is easier."),
        (46, "i", "Tuesday 10 works. Booked."),
        (45.95, "o", "Perfect, see you Tuesday, Sophie. I'll send a short prep form so we use the time well."),
    ]),
    ("missed_follow_up", "priya", "Jamal Carter", False, [
        (80, "i", "Thanks for the call earlier. Can you send over the details?"),
        (79, "o", "Hi Jamal, here are the details we discussed. The system gets your team to 30 booked calls a month, which means the pipeline no longer depends on you. Let me know what you think."),
    ]),
    ("inactive", "daniel", "Laura Jensen", False, [
        (300, "i", "Good to talk today. Send me that case study when you can."),
        (299.5, "o", "Hi Laura, great speaking today. As promised, here is the case study: a coach who went from $18k to $45k a month in 90 days. Does Thursday at 2pm work to go through next steps?"),
        (216, "o", "Hi Laura, just checking you saw the case study. Happy to book a time whenever suits."),
    ]),
    ("think_it_over_handled", "daniel", "Victor Hale", True, [
        (120, "i", "I liked the call but I need to think about it before committing."),
        (119.9, "o", "That's fair, Victor, and I appreciate you saying so. When people want to think it over it's usually the fit, the timing or the money. Which is it for you?"),
        (119, "i", "Timing mostly. We have a launch in two weeks."),
        (118.9, "o", "Makes sense. What would the launch look like if your sales process was fixed before it rather than after? Clients who onboard pre-launch typically book 20 to 30% more calls from the same traffic. Want to grab a time Friday to map it against your launch dates?"),
        (118, "i", "OK that's a good point. Friday 3pm?"),
        (117.9, "o", "Friday 3pm is locked in, Victor. Calendar invite on its way."),
    ]),
    ("partner_objection", "maya", "Nadia Rossi", False, [
        (20, "i", "This sounds good but I need to run it past my business partner first."),
        (19.8, "o", "Of course, Nadia, it makes sense to decide together. What do you think their main question will be?"),
        (19, "i", "Probably whether the agency can take on more clients right now."),
        (18.9, "o", "That's a fair concern. The system is built so delivery scales with sales, and I can show you both how a 6-person agency handled it. Shall we book 20 minutes with the two of you on Thursday?"),
    ]),
    ("slow_replies", "tom", "Greg Paulson", False, [
        (100, "i", "Hi, is the programme suitable for a plumbing business?"),
        (91, "o", "Yes it works for local service businesses."),
        (90, "i", "OK. What kind of results do people get?"),
        (76, "o", "Depends on the business. Let me know if you want to go ahead."),
        (75, "i", "Can you tell me more about how it works first?"),
        (60, "o", "Sure, we cover leads and sales. Any questions let me know."),
    ]),
    ("strong_discovery", "priya", "Helen Zhou", False, [
        (10, "i", "Hi Priya, I run a B2B SaaS at about $25k MRR and demos are not converting."),
        (9.95, "o", "Hi Helen, thanks for the context. At $25k MRR, what's your current demo-to-close rate, and how many demos are you running a month?"),
        (9.5, "i", "About 12% close rate on 40 demos."),
        (9.45, "o", "Thanks. Which part of the demo do prospects go quiet on, pricing or implementation? And what would close rate need to be for you to hit your next revenue goal?"),
        (9, "i", "Pricing mostly. We'd need about 20%."),
        (8.95, "o", "That gap from 12% to 20% is usually a pricing-conversation fix, not a product one. A client of ours went from 11% to 19% in 8 weeks. Does tomorrow at 2pm work to walk through how?"),
    ]),
    ("pressure_on_timing", "tom", "Derek Olsen", False, [
        (70, "o", "Hi Derek, following up on your application. The programme starts Monday."),
        (69, "i", "Thanks, but it's not the right time, we're too busy until next quarter."),
        (68, "o", "This is your last chance at this price, spots are filling fast. It's now or never really."),
    ]),
    ("trust_handled", "maya", "Imani Brooks", True, [
        (200, "i", "I've been burned before. Do you have proof this actually works for agencies?"),
        (199.9, "o", "That's a healthy question to ask, Imani, and I understand the caution. What would you need to see to feel confident? I can send two case study breakdowns from agencies your size and introduce you to one of the founders."),
        (199, "i", "The case studies and a founder intro would help a lot."),
        (198.9, "o", "Done, both are in your inbox. Their results came from the same framework we'd apply to your pipeline. Does Wednesday at 11 work to go through them together?"),
        (198, "i", "Wednesday 11 is good."),
        (197.9, "o", "Booked, Imani. Speak Wednesday."),
    ]),
    ("waiting_within_sla", "sofia", "Peter Novak", False, [
        (3, "o", "Hi Peter, thanks for applying. What's the main goal you want from coaching clients over the next 90 days?"),
        (0.3, "i", "Mainly getting from 8 to 15 clients. What does the process look like?"),
    ]),
    ("follow_up_done", "sofia", "Camila Reyes", True, [
        (96, "i", "Can you send me the outline?"),
        (95.8, "o", "Hi Camila, here's the outline. Based on your store doing $20k a month, the first 30 days focus on repeat revenue. Which part matters most to you?"),
        (60, "o", "Hi Camila, following up on the outline. Is growing repeat revenue still the priority this month? If so, grab a time here and we'll map it out: calendar link."),
        (59, "i", "Yes still a priority, I'll book for Thursday."),
        (58.9, "o", "Great, see you Thursday, Camila."),
    ]),
    ("booked_cleanly", "daniel", "Marta Silva", True, [
        (150, "i", "Hi Daniel, I run a consulting practice at around $40k a month and want to stop relying on referrals."),
        (149.9, "o", "Hi Marta, thanks for sharing that. At $40k a month from referrals, how many new clients do you need each month to hit your goal, and what have you tried so far for outbound?"),
        (149, "i", "About 3 new clients a month. Tried LinkedIn but nothing consistent."),
        (148.9, "o", "That's a common spot. Our system gives consulting clients a predictable pipeline; one went from 1 to 4 new clients a month in a quarter. Does Monday at 1pm work to map yours?"),
        (148, "i", "Monday 1pm works."),
        (147.9, "o", "Booked, Marta. Talk Monday."),
    ]),
    ("price_objection_partial", "priya", "Arjun Mehta", False, [
        (40, "i", "The price is higher than I expected for a SaaS our size."),
        (39.5, "o", "I understand, Arjun. Most of our clients felt the same at first. The return usually covers the investment within the first quarter because the results compound."),
        (39, "i", "OK. I'll have a look at the numbers."),
        (38.9, "o", "Sounds good. Let me know what you think."),
    ]),
    ("generic_pitch", "tom", "Stella Wright", False, [
        (55, "i", "Hi, I filled in the form. What happens next?"),
        (52, "o", "We offer a 12 week programme with weekly sessions and templates. It is very popular."),
    ]),
    ("non_compliant_claim", "sofia", "Owen Hart", False, [
        (30, "i", "What kind of results can I expect?"),
        (29.9, "o", "Hi Owen, honestly these are guaranteed results, you'll double your money in 60 days. What's your current monthly revenue?"),
        (29, "i", "About $12k a month."),
        (28.9, "o", "Great. Does tomorrow at 4pm work for a call? Here's the link to book."),
    ]),
]


class Seeder:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.now = clock.now()
        self.rng = random.Random(42)
        self.txn = 0
        self.apt = 0
        self.taken: set[tuple[str, str]] = set()
        self.closers: dict[str, dict] = {}

    def ago(self, **kw) -> datetime:
        return self.now - timedelta(**kw)

    def event(self, type: str, payload: dict, at: datetime, key: str, endpoint: str | None = None):
        return events.record(self.conn, source="seed.ghl" if not type.startswith("payment") else "seed.processor",
                             type=type, payload=payload, idempotency_key=key, occurred_at=clock.iso(at),
                             label="MOCKED", endpoint=endpoint, auth="seed" if endpoint else None)

    def lead(self, name: str, source: str, answers: dict | None, created: datetime, allocate: bool = False) -> dict:
        ext = "seed_" + name.lower().replace(" ", "_")
        contact = {"id": ext, "name": name, "email": f"{name.lower().replace(' ', '.')}@example.com",
                   "created_at": clock.iso(created)}
        if answers is None:
            return leads.resolve(self.conn, contact, label="MOCKED", source=source)
        result = allocation.submit_application(self.conn, contact=contact, answers=answers, source=source, label="MOCKED",
                                               submitted_at=clock.iso(created), allocate_now=allocate, use_llm=False)
        return {**result["lead"], "grade": result["grading"]["grade"], "result": result}

    def slot(self, closer_key: str, days_ago: int, hour: int | None = None) -> datetime:
        """A past working-hours slot for the closer that no other seeded appointment uses."""
        closer = self.closers[closer_key]
        tz = ZoneInfo(closer["timezone"])
        start_hour = int(closer["work_start"][:2])
        day = (self.now - timedelta(days=days_ago)).astimezone(tz)
        hour = hour if hour is not None else start_hour + self.rng.randint(0, 6)
        for _ in range(60):
            while day.weekday() > 4:
                day -= timedelta(days=1)
            start = day.replace(hour=hour, minute=0, second=0, microsecond=0)
            key = (closer_key, clock.iso(start))
            if key not in self.taken and start < self.now - timedelta(hours=3):
                self.taken.add(key)
                return start.astimezone(clock.UTC)
            hour += 1
            if hour > start_hour + 6:
                hour, day = start_hour, day - timedelta(days=1)
        raise RuntimeError("no free seed slot")

    def book(self, lead: dict, closer_key: str, start: datetime, set_by: str = "application", ext: str | None = None,
             replaces: str | None = None) -> str:
        self.apt += 1
        ext = ext or f"seed_apt_{self.apt:03d}"
        self.event("appointment.booked", {"appointment_id": ext, "contact_id": lead["ext_id"], "closer_key": closer_key,
                                          "start": clock.iso(start), "duration_min": 45, "set_by": set_by,
                                          "replaces": replaces}, start - timedelta(days=3), f"seed:booked:{ext}")
        return ext

    def status(self, ext: str, status: str, at: datetime):
        self.event("appointment.status", {"appointment_id": ext, "status": status}, at, f"seed:status:{ext}:{status}")

    def disposition(self, lead: dict, ext: str | None, closer_key: str, label: str, at: datetime, cash=None,
                    offer="Growth Programme", notes="", duration=42):
        self.event("call.disposition", {"appointment_id": ext, "contact_id": lead["ext_id"], "closer_key": closer_key,
                                        "disposition": label, "cash_collected_on_call": cash, "offer": offer,
                                        "notes": notes, "duration_min": duration}, at,
                   f"seed:disposition:{ext or lead['ext_id']}:{label}")

    def opportunity(self, lead: dict, closer_key: str, status: str, value: float, at: datetime):
        self.event("opportunity.status", {"opportunity_id": f"seed_opp_{lead['ext_id']}", "contact_id": lead["ext_id"],
                                          "closer_key": closer_key, "status": status, "monetary_value": value}, at,
                   f"seed:opp:{lead['ext_id']}:{status}")

    def pay(self, lead: dict, amount: float, kind: str, at: datetime, status: str = "succeeded", refund_of: str | None = None,
            deliver: bool = True, note: str | None = None, txn: str | None = None) -> str:
        self.txn += 1
        txn = txn or f"txn_{self.txn:04d}"
        self.conn.execute(
            "INSERT INTO processor_ledger(transaction_id, contact_ext_id, amount_cents, currency, status, kind, refund_of, created_at, note)"
            " VALUES(?,?,?,?,?,?,?,?,?)", (txn, lead["ext_id"], int(round(amount * 100)), "USD", status, kind, refund_of,
                                           clock.iso(at), note))
        if deliver:
            self.deliver_payment(lead, txn, amount, kind, at, status, refund_of, webhook_id=f"wh_{txn}")
        return txn

    def deliver_payment(self, lead, txn, amount, kind, at, status="succeeded", refund_of=None, webhook_id=None):
        return self.event("payment.received", {"transaction_id": txn, "contact_id": lead["ext_id"], "amount": amount,
                                               "currency": "USD", "status": status, "kind": kind, "refund_of": refund_of,
                                               "at": clock.iso(at)}, at, f"webhook:{webhook_id}",
                          endpoint="/webhooks/ghl (seeded delivery)")

    # ------------------------------------------------------------ sections

    def seed_closers(self):
        for key, name, tz, start, end, cap, specs, grades, bio in CLOSERS:
            self.conn.execute(
                "INSERT INTO closers(key, name, ghl_user_id, timezone, work_start, work_end, work_days, daily_cap, specialisations, grades, bio)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)", (key, name, f"mock_user_{key}", tz, start, end, db.j([0, 1, 2, 3, 4]), cap,
                                                    db.j(specs), db.j(grades), bio))
        self.closers = {c["key"]: c for c in db.rows(self.conn, "SELECT * FROM closers")}

    def profile(self, tier: str) -> dict:
        r = self.rng
        if tier == "strong":
            return {"business_type": r.choice(["coaching", "consulting", "agency", "ecommerce"]),
                    "monthly_revenue": r.choice([35000, 50000, 60000, 80000, 120000]), "budget": r.choice([8000, 10000, 12000, 15000]),
                    "timeline": r.choice(["asap", "asap", "30_days"]), "decision_maker": "yes",
                    "problem": "We are stuck at the same revenue and losing deals on calls, need this fixed now.",
                    "goal": "Add $30k a month in new revenue this quarter."}
        if tier == "medium":
            return {"business_type": r.choice(["agency", "ecommerce", "saas", "coaching", "consulting"]),
                    "monthly_revenue": r.choice([10000, 14000, 18000, 22000, 28000]), "budget": r.choice([5000, 5000, 6000, 8000]),
                    "timeline": r.choice(["30_days", "30_days", "asap", "90_days"]), "decision_maker": r.choice(["yes", "yes", "shared"]),
                    "problem": "Lead flow is inconsistent month to month.", "goal": "A predictable pipeline of 20 calls a month."}
        if tier == "weak":
            return {"business_type": r.choice(["local_service", "other", "ecommerce"]), "monthly_revenue": r.choice([3000, 5000, 7000, 9000]),
                    "budget": r.choice([1500, 3000, 3000, 4000]), "timeline": r.choice(["90_days", "exploring", "30_days"]),
                    "decision_maker": r.choice(["yes", "shared", "no"]), "problem": "Not sure where to start.", "goal": "Grow the business."}
        return {"business_type": r.choice(["student", "other"]), "monthly_revenue": r.choice([0, 500, 1000]),
                "budget": r.choice([0, 300, 500]), "timeline": "exploring", "decision_maker": "yes",
                "problem": "Just looking.", "goal": "Maybe start something."}

    def seed_history(self, count: int = 64):
        """Past leads with applications, calls, dispositions and payments. Gives closers a real track record."""
        r = self.rng
        sofia_calls = 0
        for i in range(count):
            name = f"{FIRST[i % len(FIRST)]} {LAST[(i * 7 + i // len(FIRST)) % len(LAST)]}"
            tier = r.choices(["strong", "medium", "weak", "poor"], [0.34, 0.40, 0.18, 0.08])[0]
            days = r.randint(4, 44)
            created = self.ago(days=days + 4, hours=r.randint(0, 9))
            lead = self.lead(name, r.choice(SOURCES), self.profile(tier), created, allocate=False)
            grade = lead["grade"]
            if grade not in ("A", "B"):
                with db.tx(self.conn):
                    allocation.allocate(self.conn, lead_id=lead["id"], grade=grade, score=lead["result"]["grading"]["score"],
                                        application_id=lead["result"]["application_id"])
                continue
            if grade == "A":
                closer = r.choices(["maya", "daniel", "priya"], [0.40, 0.35, 0.25])[0]
            else:
                closer = r.choices(["maya", "daniel", "priya", "tom", "sofia"], [0.15, 0.17, 0.25, 0.37, 0.06])[0]
                if closer == "sofia":
                    sofia_calls += 1
                    if sofia_calls > 3:
                        closer = "tom"
            start = self.slot(closer, days)
            ext = self.book(lead, closer, start)
            roll = r.random()
            if roll < 0.06:
                self.status(ext, "cancelled", start - timedelta(hours=20))
                continue
            self.status(ext, "confirmed", start - timedelta(hours=24))
            if roll < 0.24:
                self.status(ext, "noshow", start + timedelta(minutes=20))
                if r.random() < 0.7:
                    self.disposition(lead, ext, closer, "No-show", start + timedelta(minutes=30), duration=0)
                continue
            self.status(ext, "showed", start + timedelta(minutes=50))
            after = start + timedelta(hours=1)
            if r.random() < CLOSE_RATE[(closer, grade)]:
                value = r.choice([8000, 10000, 12000]) if grade == "A" else r.choice([5000, 6000])
                plan = r.choices(["full", "deposit", "instalments"], [0.5, 0.3, 0.2])[0]
                if plan == "full":
                    self.disposition(lead, ext, closer, "Full payment received", after, cash=value)
                    self.pay(lead, value, "full", after + timedelta(minutes=10))
                elif plan == "deposit":
                    deposit = 1000 if grade == "B" else 2000
                    self.disposition(lead, ext, closer, "Deposit received", after, cash=deposit)
                    self.pay(lead, deposit, "deposit", after + timedelta(minutes=10))
                    balance_at = after + timedelta(days=r.randint(2, 5))
                    if balance_at < self.now - timedelta(hours=2):
                        self.pay(lead, value - deposit, "balance", balance_at)
                else:
                    part = value / 2
                    self.disposition(lead, ext, closer, "Closed won", after, cash=part)
                    self.pay(lead, part, "instalment", after + timedelta(minutes=15))
                    second = after + timedelta(days=14)
                    if second < self.now - timedelta(hours=2):
                        self.pay(lead, part, "instalment", second)
                self.opportunity(lead, closer, "won", value, after)
            else:
                label = r.choice(["Follow-up required", "Closed lost", "Not qualified", "Proposal presented", "Objection raised"])
                self.disposition(lead, ext, closer, label, after)
                if label in ("Follow-up required", "Proposal presented", "Objection raised"):
                    self.opportunity(lead, closer, "open", 6000 if grade == "B" else 10000, after)
                elif label == "Closed lost":
                    self.opportunity(lead, closer, "lost", 0, after)

    def seed_heroes(self):
        """Hand-built edge cases the demo walks through. Each one is described on the Revenue Attribution page."""
        strong = lambda bt: {"business_type": bt, "monthly_revenue": 60000, "budget": 10000, "timeline": "asap",  # noqa: E731
                             "decision_maker": "yes", "problem": "We are stuck at $60k a month and losing deals on calls.",
                             "goal": "Reach $100k a month this quarter."}
        medium = lambda bt: {"business_type": bt, "monthly_revenue": 18000, "budget": 6000, "timeline": "30_days",  # noqa: E731
                             "decision_maker": "yes", "problem": "Lead flow is inconsistent.", "goal": "20 booked calls a month."}

        # Scenario D shape: deposit then balance, plus the SAME deposit webhook delivered twice, plus a second
        # webhook (different webhook id) for the same transaction. Totals must count the deposit once.
        hannah = self.lead("Hannah Brooks", "Webinar", strong("coaching"), self.ago(days=16))
        start = self.slot("daniel", 12, 10)
        ext = self.book(hannah, "daniel", start)
        self.status(ext, "showed", start + timedelta(minutes=50))
        self.disposition(hannah, ext, "daniel", "Deposit received", start + timedelta(hours=1), cash=1000)
        deposit_at = start + timedelta(hours=1, minutes=5)
        dep = self.pay(hannah, 1000, "deposit", deposit_at)
        self.deliver_payment(hannah, dep, 1000, "deposit", deposit_at, webhook_id=f"wh_{dep}")          # exact redelivery
        self.deliver_payment(hannah, dep, 1000, "deposit", deposit_at, webhook_id=f"wh_{dep}_retry")    # new webhook id, same transaction
        self.pay(hannah, 5000, "balance", start + timedelta(days=4))
        self.opportunity(hannah, "daniel", "won", 6000, start + timedelta(hours=1))

        # Two calls before the close, one after it. Instalments must follow the closing call, not the last call.
        marcus = self.lead("Marcus Reid", "Facebook Ads", medium("agency"), self.ago(days=24))
        c1 = self.slot("maya", 20, 11)
        e1 = self.book(marcus, "maya", c1)
        self.status(e1, "showed", c1 + timedelta(minutes=50))
        self.disposition(marcus, e1, "maya", "Follow-up required", c1 + timedelta(hours=1))
        c2 = self.slot("maya", 14, 11)
        e2 = self.book(marcus, "maya", c2)
        self.status(e2, "showed", c2 + timedelta(minutes=50))
        self.disposition(marcus, e2, "maya", "Closed won", c2 + timedelta(hours=1), cash=2000)
        self.pay(marcus, 2000, "instalment", c2 + timedelta(hours=1, minutes=10))
        c3 = self.slot("maya", 10, 14)
        e3 = self.book(marcus, "maya", c3)
        self.status(e3, "showed", c3 + timedelta(minutes=40))
        self.disposition(marcus, e3, "maya", "Follow-up required", c3 + timedelta(hours=1), notes="Onboarding check-in after the sale.")
        self.pay(marcus, 2000, "instalment", c2 + timedelta(days=7))
        self.pay(marcus, 2000, "instalment", self.ago(days=1), status="failed")
        self.opportunity(marcus, "maya", "won", 6000, c2 + timedelta(hours=1))

        # Full payment, then a full refund: net cash is zero.
        elena = self.lead("Elena Petrova", "Referral", strong("ecommerce"), self.ago(days=13))
        s = self.slot("maya", 9, 13)
        e = self.book(elena, "maya", s)
        self.status(e, "showed", s + timedelta(minutes=50))
        self.disposition(elena, e, "maya", "Full payment received", s + timedelta(hours=1), cash=10000)
        full = self.pay(elena, 10000, "full", s + timedelta(hours=1, minutes=5))
        self.pay(elena, 10000, "refund", self.ago(days=3), refund_of=full)
        self.opportunity(elena, "maya", "won", 10000, s + timedelta(hours=1))

        # Partial refund whose webhook ARRIVES BEFORE the payment webhook (out of order).
        dylan = self.lead("Dylan Carter", "YouTube", medium("saas"), self.ago(days=12))
        s = self.slot("priya", 8, 12)
        e = self.book(dylan, "priya", s)
        self.status(e, "showed", s + timedelta(minutes=50))
        self.disposition(dylan, e, "priya", "Full payment received", s + timedelta(hours=1), cash=5000)
        self.txn += 1
        pay_txn = f"txn_{self.txn:04d}"
        self.pay(dylan, 1500, "refund", self.ago(days=2), refund_of=pay_txn)
        self.pay(dylan, 5000, "full", s + timedelta(hours=1, minutes=5), txn=pay_txn)
        self.opportunity(dylan, "priya", "won", 5000, s + timedelta(hours=1))

        # Subscription: two monthly payments delivered; the third exists at the processor but its webhook never arrived.
        aisha = self.lead("Aisha Rahman", "Organic", medium("consulting"), self.ago(days=66))
        s = self.slot("daniel", 61, 15)
        e = self.book(aisha, "daniel", s)
        self.status(e, "showed", s + timedelta(minutes=50))
        self.disposition(aisha, e, "daniel", "Closed won", s + timedelta(hours=1), cash=1500, offer="Monthly Advisory")
        self.pay(aisha, 1500, "subscription", s + timedelta(hours=1, minutes=5))
        self.pay(aisha, 1500, "subscription", s + timedelta(days=30))
        self.pay(aisha, 1500, "subscription", s + timedelta(days=60), deliver=False,
                 note="INJECTED FOR THE DEMO: the processor has this renewal, but its webhook was never delivered.")
        self.opportunity(aisha, "daniel", "won", 4500, s + timedelta(hours=1))

        # Verbal yes, card declined: no cash is counted.
        noah = self.lead("Noah Fischer", "Facebook Ads", medium("ecommerce"), self.ago(days=6))
        s = self.slot("tom", 2, 10)
        e = self.book(noah, "tom", s)
        self.status(e, "showed", s + timedelta(minutes=50))
        self.disposition(noah, e, "tom", "Payment pending", s + timedelta(hours=1))
        self.pay(noah, 5000, "full", s + timedelta(hours=2), status="failed")
        self.opportunity(noah, "tom", "open", 5000, s + timedelta(hours=1))

        # Paid through a link without ever having a sales call: goes to the visible unattributed bucket.
        grace = self.lead("Grace Lindqvist", "Organic", {"business_type": "local gym", "monthly_revenue": 6000, "budget": 3000,
                                                        "timeline": "90_days", "decision_maker": "yes", "goal": "grow"},
                          self.ago(days=9), allocate=True)
        self.pay(grace, 500, "payment", self.ago(days=5))

        # Rescheduled: the original is excluded from the show rate, the replacement counts.
        owen = self.lead("Owen Gallagher", "Webinar", medium("coaching"), self.ago(days=10))
        s1 = self.slot("daniel", 6, 9)
        e1 = self.book(owen, "daniel", s1)
        self.status(e1, "rescheduled", s1 - timedelta(hours=5))
        s2 = self.slot("daniel", 4, 9)
        e2 = self.book(owen, "daniel", s2, replaces=e1)
        self.status(e2, "showed", s2 + timedelta(minutes=50))
        self.disposition(owen, e2, "daniel", "Closed lost", s2 + timedelta(hours=1))
        self.opportunity(owen, "daniel", "lost", 0, s2 + timedelta(hours=1))

        # Cancelled the day before: excluded from the show rate.
        felix = self.lead("Felix Wagner", "YouTube", medium("agency"), self.ago(days=9))
        s = self.slot("tom", 5, 13)
        e = self.book(felix, "tom", s)
        self.status(e, "cancelled", s - timedelta(hours=22))

        # Past appointment that nobody marked: must stay "unknown".
        zara = self.lead("Zara Ahmed", "YouTube", medium("agency"), self.ago(days=6))
        self.book(zara, "priya", self.slot("priya", 2, 11))

        # Conflict: appointment says no-show, closer's disposition says the call happened.
        lucas = self.lead("Lucas Meyer", "Referral", medium("consulting"), self.ago(days=9))
        s = self.slot("tom", 5, 9)
        e = self.book(lucas, "tom", s)
        self.status(e, "noshow", s + timedelta(minutes=20))
        self.disposition(lucas, e, "tom", "Follow-up required", s + timedelta(hours=1))

        # Duplicate booking of an occupied slot (as a double-fired GHL workflow would send it).
        chloe = self.lead("Chloe Dubois", "Facebook Ads", medium("ecommerce"), self.ago(days=8))
        s = self.slot("maya", 4, 15)
        e = self.book(chloe, "maya", s)
        self.status(e, "showed", s + timedelta(minutes=50))
        self.disposition(chloe, e, "maya", "Proposal presented", s + timedelta(hours=1))
        self.taken.discard(("maya", clock.iso(s)))
        self.book(chloe, "maya", s, ext="seed_apt_dup_chloe")

        # Closer reported cash on the call that the processor never received.
        ibrahim = self.lead("Ibrahim Khalil", "Webinar", medium("coaching"), self.ago(days=7))
        s = self.slot("sofia", 3, 10)
        e = self.book(ibrahim, "sofia", s)
        self.status(e, "showed", s + timedelta(minutes=50))
        self.disposition(ibrahim, e, "sofia", "Deposit received", s + timedelta(hours=1), cash=2000)
        self.opportunity(ibrahim, "sofia", "won", 6000, s + timedelta(hours=1))

        # Out-of-order appointment statuses: 'showed' is delivered first, the older 'confirmed' arrives afterwards.
        kai = self.lead("Kai Nakamura", "Organic", strong("agency"), self.ago(days=7))
        s = self.slot("priya", 3, 13)
        e = self.book(kai, "priya", s)
        self.status(e, "showed", s + timedelta(minutes=50))
        self.status(e, "confirmed", s - timedelta(hours=24))
        self.disposition(kai, e, "priya", "Follow-up required", s + timedelta(hours=1))
        self.opportunity(kai, "priya", "open", 10000, s + timedelta(hours=1))

    def seed_current(self):
        """Fresh applications run through the real engine: graded, allocated and booked into upcoming slots."""
        current = [
            ("Sophie Turner", "Facebook Ads", {"business_type": "ecommerce", "monthly_revenue": "$60k/month", "budget": "10k", "timeline": "ASAP", "decision_maker": "Yes",
                                               "problem": "Ad costs keep climbing and we are stuck at $60k a month.", "goal": "Reach $100k a month in 90 days."}),
            ("Ryan Mitchell", "YouTube", {"business_type": "agency", "monthly_revenue": 16000, "budget": 6000, "timeline": "30 days", "decision_maker": "yes",
                                          "problem": "Inconsistent lead flow, some months 2 clients and some none.", "goal": "Sign 4 new clients a month."}),
            ("Jamal Carter", "Referral", {"business_type": "agency", "monthly_revenue": 22000, "budget": 5000, "timeline": "30 days", "decision_maker": "shared with partner",
                                          "problem": "I am the bottleneck on every sales call.", "goal": "30 booked calls a month without me."}),
            ("Laura Jensen", "Webinar", {"business_type": "coaching", "monthly_revenue": 18000, "budget": 8000, "timeline": "30 days", "decision_maker": "yes",
                                         "problem": "Plateau at $18k for six months.", "goal": "Get to $45k a month."}),
            ("Helen Zhou", "Organic", {"business_type": "B2B SaaS", "monthly_revenue": 25000, "budget": 8000, "timeline": "asap", "decision_maker": "yes",
                                       "problem": "Demos are not converting, 12% close rate on 40 demos.", "goal": "20% demo close rate this quarter."}),
            ("Greg Paulson", "Facebook Ads", {"business_type": "plumbing contractor", "monthly_revenue": 7000, "budget": 3000, "timeline": "90 days", "decision_maker": "yes",
                                              "problem": "Not sure.", "goal": "More jobs."}),
            ("Stella Wright", "Organic", {"business_type": "consulting", "goal": "scale"}),
            ("Mason Clark", "YouTube", {"business_type": "student", "monthly_revenue": 0, "budget": 300, "timeline": "exploring", "decision_maker": "yes",
                                        "problem": "Just curious.", "goal": "Maybe start something."}),
            ("Tessa Morgan", "Webinar", {"business_type": "saas", "monthly_revenue": 2000, "budget": 25000, "timeline": "asap", "decision_maker": "yes",
                                         "problem": "Need growth now.", "goal": "10x this year."}),
            ("Peter Novak", "Referral", {"business_type": "coaching", "monthly_revenue": 12000, "budget": 5000, "timeline": "30 days", "decision_maker": "yes",
                                         "problem": "Stuck at 8 clients.", "goal": "Get from 8 to 15 clients."}),
        ]
        for i, (name, source, answers) in enumerate(current):
            self.lead(name, source, answers, self.ago(hours=52 - i * 4), allocate=True)

    def seed_conversations(self):
        closer_spec = {"maya": "ecommerce", "daniel": "coaching", "priya": "saas", "tom": "local_service", "sofia": "coaching"}
        for n, (scenario, closer_key, lead_name, closed, script) in enumerate(CONVERSATIONS, start=1):
            lead = leads.find(self.conn, ext_id="seed_" + lead_name.lower().replace(" ", "_"))
            if not lead:
                lead = self.lead(lead_name, SOURCES[n % len(SOURCES)],
                                 {"business_type": closer_spec[closer_key], "monthly_revenue": 15000, "budget": 5000, "timeline": "30_days",
                                  "decision_maker": "yes", "problem": "Growth has stalled.", "goal": "A predictable sales pipeline."},
                                 self.ago(hours=script[0][0] + 12))
            closer = self.closers[closer_key]
            cur = self.conn.execute("INSERT INTO conversations(ext_id, lead_id, closer_id, channel, closed, scenario) VALUES(?,?,?,?,?,?)",
                                    (f"seed_conv_{n:02d}", lead["id"], closer["id"], "SMS", int(closed), scenario))
            for m, (hours, direction, body) in enumerate(script, start=1):
                self.conn.execute("INSERT INTO messages(ext_id, conversation_id, direction, body, sent_at) VALUES(?,?,?,?,?)",
                                  (f"seed_msg_{n:02d}_{m:02d}", cur.lastrowid, "inbound" if direction == "i" else "outbound",
                                   body, clock.iso(self.ago(hours=hours))))


def run(conn: sqlite3.Connection) -> dict:
    """Create the schema and load the full deterministic demo dataset. Call on an empty database."""
    db.init(conn)
    seeder = Seeder(conn)
    with db.tx(conn):
        seeder.seed_closers()
        seeder.seed_history()
        seeder.seed_heroes()
    with db.tx(conn):
        seeder.seed_current()
        seeder.seed_conversations()
    qc.review_all(conn)
    dialer.create_campaign(conn, "November reactivation list (simulated)")
    db.set_setting(conn, "seeded_at", clock.now_iso())
    return {name: db.scalar(conn, f"SELECT COUNT(*) FROM {name}") for name in
            ("closers", "leads", "applications", "conversations", "messages", "appointments", "sales_calls", "payments",
             "events", "allocation_decisions", "dial_contacts")}


def ensure(conn: sqlite3.Connection) -> None:
    db.init(conn)
    if not db.scalar(conn, "SELECT COUNT(*) FROM closers"):
        run(conn)


if __name__ == "__main__":
    db.reset_file()
    with db.session() as connection:
        print(run(connection))
