# Demo walkthrough

About 12 minutes. Open http://127.0.0.1:8091 on the machine that runs the app (the dashboard is not reachable through the tunnel).

Before recording:
- `make run` keeps the current data, including any real GHL events. `make demo` wipes everything back to the seed. Do not run `make demo` once real GHL events matter.
- Scenarios can be run more than once. Each run uses a new prospect name.
- Scenario E starts the seeded draft campaign the first time. Later runs create a new campaign.
- Charts and the voice widget load from CDNs, so the machine needs internet.

## 0. Overview (1 min)

Page: **Overview**.
- Point at the badges, top right: MOCKED and SIMULATED. Every page has them.
- Seven numbers, all computed from the event log: 96 leads, 70 qualified, 65 appointments, show rate 89.3% (50 showed of 56 eligible, 1 unknown), 51 calls, 20 deals, $115,500 net cash.
- Bottom table: "What is real and what is not".

(These are the seed's numbers. They change as you run scenarios or as real events arrive.)

## 1. Closer QC: Scenario A (2.5 min)

1. **Overview**, press **Run** on Scenario A. The report lists what happened: four messages arrived, QC scored the conversation about 22/100, objection handling 0/100.
2. Open the conversation from the report.
   - Right side: each category has a score, a reason and the quoted message. Response speed and follow-up quality are marked "calculated".
   - Left side: the messages outlined in amber are the ones cited.
   - The closer dropped the price and used pressure. The reason says so in words.
3. **Suggested reply**: read it. It acknowledges, asks one question, no discount. Say: nothing is sent until someone approves. Press **Reject** or **Approve as drafted** (the mock adapter records it; nobody receives anything).
4. **Closer Intelligence**: scorecards per closer (average score, average reply time, follow-ups done and missed), team averages by category, coaching notes, and the manager's attention list (overdue follow-ups, an inactive prospect, a prospect waiting past the SLA).

What to say about level: the scoring rules are keyword rules, not an LLM, and the conversations are seeded.

## 2. Grading and allocation: Scenarios B and C (3 min)

1. **Overview**, run Scenario B. Report: graded A at 96.2, allocated to Maya Chen, booked, time from grade to booking in milliseconds.
2. Open the application: score per criterion with the reason, total, next action. Rules first; the free-text criterion says which evaluator scored it.
3. Open the allocation decision: every closer is listed. Chosen closer, scores per feature, and the closers that were excluded with the reason (Tom and Sofia do not take A-grade leads). The "replay check" line shows the stored inputs give the same answer.
4. Run Scenario C. Report: the first-choice closer is marked out of office, their upcoming appointments are moved to other closers, the new A-grade lead goes to the next best closer, and the conflict check shows exactly one appointment in the slot.
5. **Calendars**: slots per closer per day, daily caps, booked slots. Press **Mark out of office** on a closer to show reassignment by hand, then **Mark available**.
6. **Lead Allocation**: closer profiles (performance comes from Module 3, small samples are flagged), routing policy, waiting queues. Open any decision and use **Manager override**.
7. Optional: **Applications**, submit a test application with fields left blank to see "Review".

What to say about level: the grading rules and strategy weights are placeholders for the client's own. Bookings live in the app's calendar; the write to GHL calendars is coded and not yet run on a real account.

## 3. Revenue: Scenario D (3 min)

1. **Overview**, run Scenario D. Report: deposit $1,000, the same webhook delivered twice (second ignored), balance $4,000; lead cash $5,000, call cash $5,000, the closer's cash up by exactly $5,000, organisation cash up by exactly $5,000.
2. Open the lead from the report: appointments, the call, both payments with the attribution rule and its explanation, and the raw event trail.
3. **Revenue Attribution**:
   - The policy, in four lines.
   - Reconciliation: one mismatch is listed, "Missing in OS", injected on purpose (a renewal the processor has, whose webhook never arrived). Press **Pull missing transactions**: difference becomes $0.
   - Press **Rebuild from event log**: every number matches.
   - Cash per call, cash per lead, and the transaction list. Point at Marcus Reid: instalments follow the closing call, not his later onboarding call. Point at Grace Lindqvist: paid without a call, so the $500 is "unattributed" with its reason.
4. **Sales Performance**: the show-rate box with numerator, denominator and every exclusion (cancelled, rescheduled, duplicate, not yet due, unknown). "Needs review" lists a conflict, an unknown attendance and reported cash the processor never received. Download a CSV.

What to say about level: correct on recorded events and proven by tests; the processor ledger is a mock, so it is not yet a statement about the client's payments.

## 4. AI phone setter: Scenario E (2.5 min)

1. **Overview**, run Scenario E, open the live dashboard from the report.
2. **AI Phone Setter**: the SIMULATED badge. Numbers move as calls complete: queued, in progress, completed, unanswered, connected, qualified, booked, concurrency, estimated spend. The simulated clock starts at 10:45 Eastern, so Pacific leads are held ("calling hours" under Compliance blocks) until 08:00 their time.
3. Open a call with outcome "appointment booked": transcript (scripted), dial audit (why it was callable), and the closer slot booked through Module 2.
4. Press **Emergency stop**. The banner appears, calls in flight are hung up, the campaign stops. Press **Clear emergency stop**.
5. **Talk to the AI setter (LIVE)**: set a first name, press **Start a call** in the widget, talk to the agent. After the call press **Sync last calls**: the conversation appears with a LIVE badge, its transcript and outcome. If it ended qualified and booked, a closer slot is booked through the same allocation.
6. **Campaigns**: rules and the latest refusals from the audit. **20k/day capacity**: the arithmetic, with the banner "estimate, not proven".

What to say about level: the campaign is a simulation. No real outbound phone call has been placed. The live part is a browser conversation with a real voice agent.

## 5. Integrations (30 s)

**Integrations**: each adapter with its mode, health and last event; webhook deliveries with duplicates marked; writes to GHL; the append-only event log. If real GHL workflow events have arrived, they show here with a SANDBOX badge.

## Scenario checklist

| Scenario | Button | Proves | Tests |
|---|---|---|---|
| A | Overview, Run A | Weakness found with evidence, better reply drafted, nothing sent | `test_scenario_a_finds_the_weakness_and_suggests_without_sending` |
| B | Overview, Run B | Grade, candidate scores, best eligible closer, booking | `test_a_grade_lead_goes_to_best_performing_specialist_with_full_decision_record` |
| C | Overview, Run C | Unavailable closer excluded, next closer booked, no conflict | `test_scenario_c_excludes_the_preferred_closer_and_books_without_conflict` |
| D | Overview, Run D | Deposit and balance attributed once; duplicate webhook ignored | `test_scenario_d_adds_exactly_the_cash_received` |
| E | Overview, Run E | Campaign runs with limits; qualified lead booked; kill switch | `test_scenario_e_starts_a_simulated_campaign_and_the_dashboard_reads_call_records`, `test_full_simulated_campaign_completes_within_all_limits` |

## Seed data

| Item | Count |
|---|---|
| Closers | 5 (different specialisations, hours, caps, grades taken, track records) |
| Leads and applications | 96 (24 A, 46 B, 7 C, 17 D, 2 Review) |
| Conversations | 16 (73 messages): good, poor objection handling, missed follow-up, inactive, slow replies, non-compliant claim and others |
| Appointments | 66, including cancelled, rescheduled, duplicate, unknown and upcoming |
| Sales calls with dispositions | 54 |
| Payments | 31: full, deposit and balance, instalments, subscription, refund, partial refund, failed, unattributed, duplicate webhook, out-of-order refund |
| Simulated campaign | 300 synthetic leads, draft |
