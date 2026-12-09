# Status: what this build includes, and at what level

Date: 30 Nov 2026. Fast-track demo build. This file states plainly what the system does and does not include, and at what level.

Status labels : Not started, Specified, Implemented, Demonstrated with mock data, Integrated with live service, Tested in controlled environment, Production validated.

Data labels on every page: **LIVE** (real provider or client account), **SANDBOX** (real GHL test sub-account), **SIMULATED** (in-process simulator), **MOCKED** (seeded demo data through mock adapters).

## Capability matrix

| Capability | Status | Evidence | Outstanding work |
|---|---|---|---|
| Closer intelligence | Demonstrated with mock data | 16 seeded conversations scored with quoted evidence; `tests/test_qc.py` (11 tests); Scenario A; pages Conversations, Closer Intelligence | Judged categories use keyword rules, not an LLM. No comparison with human scores yet. Reading live GHL conversations by API is not built: messages arrive by workflow webhook only. Alerts are listed in the app, not delivered. No panel inside GHL yet. |
| Application grading | Demonstrated with mock data | 96 seeded applications across A, B, C, D, Review; `tests/test_grading.py` (9 tests); `POST /api/applications/grade`; workflow event `application_submitted` | Rules are placeholders for the client's real criteria. Gemini scoring of free text is coded but has not been run. |
| Closer allocation | Demonstrated with mock data | Decision records with every candidate and score; replay check; manual override; Scenarios B and C; `tests/test_allocation.py` (18 tests) | Strategy weights need the client's input. Closer performance comes from seeded history. |
| Calendar management | Demonstrated with mock data | Atomic check-and-book; parallel-booking tests (same slot, daily cap, parallel applications); reassignment when a closer is unavailable | The calendar is the app's own table. Creating the appointment in GHL is coded and has not been run against a real account. GHL free-slot lookup is not read. No reschedule or cancel flow initiated from the app. |
| Revenue attribution | Demonstrated with mock data | Append-only event log; dedupe; attribution policy; refunds; unattributed bucket; reconciliation; replay; `tests/test_revenue.py` (23 tests); Scenario D | The payment processor ledger is a mock table. Live payments need GHL transactions or Stripe read by API. Multi-currency is not handled (one currency assumed). Chargebacks are not modelled separately from refunds. |
| Sales reporting | Demonstrated with mock data | Show rate with numerator, denominator, exclusions and unknowns; closer, lead and call tables; date filter; 5 CSV exports; `GET /api/metrics/summary` | No Google Sheets sync. No scheduled reports. No written METRIC-DEFINITIONS document yet (formulas are on the pages and in the tests). |
| AI outbound calling | Demonstrated with mock data | Campaign engine on a simulated dialler: pacing, concurrency, retries, calling hours, DNC, consent, opt-out, attempt limit, emergency stop, per-dial audit; `tests/test_dialer.py` (18 tests); Scenario E | **No real outbound phone call has been placed by this build.** See "Voice" below. |
| 20,000 daily call capacity | Specified | Capacity page: arithmetic from stated inputs (about 33 dials a minute, roughly 40 to 60 concurrent lines) | **Not proven.** No load test, no carrier traffic, no measured connect rate. The per-minute price is an unverified placeholder. |

Nothing in this build is "Tested in controlled environment" against the client's systems or "Production validated".

## Voice: exactly what is real

| Part | Level | Detail |
|---|---|---|
| Campaign dialler | SIMULATED | 200 to 500 synthetic leads with fictional 555-01xx numbers. Outcomes come from a seeded random plan. Transcripts are scripted. |
| Live conversation with the AI setter | Implemented, LIVE provider connected | ElevenLabs Conversational AI agent in the browser widget on the AI Phone Setter page. Checked in this build: the API key is accepted and the widget loads. **Not checked in this build:** a complete live conversation being synced and booked. The sync and booking logic is tested against recorded-shape payloads (`test_elevenlabs_sync_...`). Browser only; this account has no phone numbers. |
| Outbound phone call (Retell) | Implemented, not connected | Real adapter code. The key is accepted and the account reports a limit of 20 concurrent lines. The owner reports the account has no credit and no working numbers, so the test-call button is disabled (`config/dialer.yaml`, `providers.retell.test_calls_enabled`). It can only ever dial `TEST_CALL_NUMBER`. Never run. |

## GoHighLevel: exactly what is real

| Part | Level | Detail |
|---|---|---|
| Workflow webhooks in (`/webhooks/ghl/workflow`) | Implemented; verified reachable through a tunnel | All seven `os_event` types are handled and tested with realistic sample payloads (`tests/test_webhooks.py`, 18 tests). The real payload shapes from the client's GHL have not been seen by this build; parsing is defensive and failures are shown on Integrations. |
| App webhooks in (`/webhooks/ghl`) | Implemented | Ed25519 signature check and dedupe on `webhookId`, tested with a generated key pair. Not tested with a real GHL-signed delivery. No public key is configured, so signed deliveries are currently rejected. |
| Write-back to GHL | Implemented, **never run against a real account** | Custom fields, grade tag, assigned user, opportunity, appointment. No token was present on this machine during the build, so the adapter ran in mock mode throughout. Assigned user and appointment also need `config/ghl_mapping.json`. |
| Reading GHL by API (conversations, calendars, payments) | Not started | The app only receives events. Scheduled reconciliation against the GHL API is not built. |

## Per module: mocked or simulated today

| Module | Real logic | Mocked or simulated |
|---|---|---|
| 1 Closer QC | Timestamp maths, rubric scoring, follow-up detection, suggestions, approval flow, scorecards | Conversations are seeded. Evaluator is rule-based ("rule-based v1"). An approved reply to a demo contact is recorded by the mock adapter, not sent. Live sending is off unless `ALLOW_LIVE_SEND=1`. |
| 2 Grading and allocation | Rules, decision records, atomic booking, reassignment, override, queues | Applications, closers and closer history are seeded. |
| 3 Revenue | Event log, projections, attribution, show rate, reconciliation, replay, exports | Events are seeded. The processor ledger is a mock table with one mismatch injected on purpose. |
| 4 AI setter | Campaign engine, compliance checks, state machine, booking through Module 2, live dashboard | Telephony, speech and call outcomes are simulated. Cost is an assumed rate. |

## What "100% correctly" means here

Every number on the revenue pages matches its formula on the recorded events, and reconciles with the (mock) processor ledger. That claim is backed by tests, on seeded data:

- duplicate webhook, and same transaction under a new webhook id: totals do not change
- refund arriving before its payment: same result as the normal order
- every cash payment has exactly one attribution row; calls, closers and leads each sum to the organisation total
- cash recomputed from raw events by separate code equals the dashboard
- rebuilding the derived tables from the event log reproduces every number

It has not been checked against the client's real payments, so it is not a claim about their data.

## Known limitations

1. Single process, SQLite, in-process background thread. Fine for a demo; not the production architecture.
2. The dashboard has no login. Requests that arrive through a tunnel or proxy can only reach the webhook receivers (403 otherwise).
3. Grading runs inside a database write transaction; with Gemini enabled a slow model call would hold the write lock.
4. Seeded dates are relative to the moment of seeding. Counts and amounts are fixed.
5. The simulator's connect rates and durations are settings, not measurements.
6. Compliance rules are generic (hours, DNC, consent, opt-out, attempts). The client's jurisdictions are unknown.
7. The fast track skipped the Phase 0 to 4 documents: no requirement IDs, ADRs, data-model diagrams, metric-definitions file, risk register or engineering review.

## Open questions before a real deployment

1. The business's real grading criteria and closer tiers.
2. Where payments are taken (GHL, Stripe, other) and whether there are payment plans.
3. Which countries and states they call, and how consent is collected.
4. Their disposition labels and their sales tracker format.
5. Whether they will install a private Marketplace app (needed for signed real-time webhooks).
