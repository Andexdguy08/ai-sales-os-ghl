# GHL capability research for the AI Sales OS (29 Nov 2026)

Purpose: the facts the build depends on, checked against HighLevel's own docs where possible. "OFFICIAL" means a HighLevel docs or help-centre page. "UNVERIFIED" means only a third-party source was found, so confirm it before relying on it. Re-check everything before Phase 1, because GHL changes often.

## 1. Access and limits (all modules)

| Fact | Status | Source |
|---|---|---|
| API rate limit: 100 requests per 10 s (burst) and 200,000 per 24 h, **per app, per location** (sub-account) or company. Each install has its own budget. | OFFICIAL | marketplace.gohighlevel.com/docs/other/rate-limits/ |
| Private Integration tokens: burst is counted per integration, but **all Private Integrations on a location share one daily counter**. Marketplace apps keep their own counters. | OFFICIAL | same |
| A 429 response has no Retry-After header. Use X-RateLimit-* headers. Daily window is fixed, starts at the first request, and is not calendar-aligned. | OFFICIAL | same |
| Two ways to authenticate: OAuth 2.0 (Marketplace app, multiple accounts) or Private Integration token (static, one account). Some endpoints are OAuth-only. | OFFICIAL | marketplace.gohighlevel.com/docs/Authorization/PrivateIntegrationsToken/ ; .../OAuth2.0/ |
| **App webhooks need a Marketplace (OAuth) app.** Private Integration tokens can't subscribe to webhook events. The workaround is a "Webhook" action inside GHL workflows. | OFFICIAL (app setup) + UNVERIFIED (Private Integration limitation; GHL ideas board) | marketplace.gohighlevel.com/docs/webhook/WebhookIntegrationGuide/ ; ideas.gohighlevel.com (feature request) |
| App scopes can only be changed while the app is in draft. Webhook URLs and events can be changed at any time. | OFFICIAL | WebhookIntegrationGuide |

**Implication:** build a private or unlisted Marketplace app (OAuth) for the client's location. That is the only clean way to receive events in real time. Use one shared rate limiter per app install.

## 2. Webhooks (Modules 1, 2 and 3 depend on these)

| Fact | Status | Source |
|---|---|---|
| Events cover contacts, opportunities, tasks, appointments, invoices, products, associations, locations, users and messages (for example InboundMessage, AppointmentCreate/Update, OpportunityStatusUpdate). | OFFICIAL | WebhookIntegrationGuide; docs category "webhook" |
| Signature: verify the **X-GHL-Signature header (Ed25519)**. The legacy X-WH-Signature (RSA) was due to be deprecated on **1 Sep 2026**, which has passed, so use Ed25519 only. | OFFICIAL | WebhookIntegrationGuide |
| Duplicates happen. Store the `webhookId` and make processing idempotent. | OFFICIAL | WebhookIntegrationGuide |
| Retries: on a 429, up to 6 retries about 10 minutes apart with jitter (roughly 70 minutes in total). Other failures retry with exponential backoff for up to 3 days. The help page contradicts itself on whether 5xx responses are retried, so test this. | OFFICIAL (with a contradiction) | help.gohighlevel.com/.../155000007071-automated-webhook-retries |
| No ordering guarantee. Key processing off the record ID and timestamps, not arrival order. | UNVERIFIED (third party) | hylo.pro AppointmentUpdate page |

**Implication:** Module 3's "100% correct" needs:
- an append-only event store
- dedup on `webhookId`
- out-of-order handling
- a scheduled reconciliation that re-reads data from the API, because webhooks alone can be missed after the retry window

## 3. Module 1: conversations and closer QC

| Fact | Status | Source |
|---|---|---|
| Search conversations: `GET /conversations/search` (filters include contactId, assignedTo, lastMessageType). Messages: `GET /conversations/{id}/messages`, paginated. | OFFICIAL (docs pages) | marketplace.gohighlevel.com/docs/ghl/conversations/search-conversation/ |
| Call recording and transcription by message ID: `/conversations/locations/{locationId}/messages/{messageId}/transcription` and `.../recording`. | OFFICIAL (docs page) | marketplace.gohighlevel.com/docs/ghl/conversations/get-message-transcription.md |
| **Custom Menu Links** can open your app in an iframe inside GHL (API: `/custom-menus`). This is a realistic place to show closers the "assist" panel. | OFFICIAL | ideas.gohighlevel.com/changelog/apis-for-custom-menu-links ; docs custom-menus |
| Conversation Providers allow custom SMS, email and call channels (delivery URL plus Add Inbound/Outbound Message APIs). | OFFICIAL | marketplace.gohighlevel.com/docs/marketplace-modules/ConversationProviders/ |
| GHL's native **Conversation AI "Suggestive Mode"** already drafts replies and suggests CRM actions, with nothing sent until a human approves. | OFFICIAL | help.gohighlevel.com/.../155000009208 |

**Implication:** decide between building our own assist panel or reusing GHL's Suggestive Mode. The QC scoring, scorecards and coaching are not native, and are where this module adds value.

## 4. Module 2: grading, allocation and calendars

| Fact | Status | Source |
|---|---|---|
| Free slots: `GET /calendars/{calendarId}/free-slots` (startDate, endDate, timezone, userId). Book: `POST /calendars/events/appointments` (calendarId, locationId, contactId, startTime; can assign a user). `ignoreFreeSlotValidation` exists, so do not use it, or double bookings become possible. | OFFICIAL | marketplace.gohighlevel.com/docs/ghl/calendars/get-slots/ ; create-appointment |
| Appointment status values include **confirmed, cancelled, showed, noshow** (plus new, invalid, active, completed). Changes arrive by the AppointmentUpdate webhook. | OFFICIAL (Update Appointment doc) | marketplace.gohighlevel.com/docs/2021-07-28/ghl/calendars/edit-appointment.md |
| Add a contact to an existing workflow: `POST /contacts/{contactId}/workflow/{workflowId}`. | OFFICIAL (docs) | via search; confirm in docs |
| **The Workflows API (create, edit and publish workflows) is in private beta.** Locations without access get `403 WORKFLOW_API_NOT_ENABLED_FOR_LOCATION`. | OFFICIAL | help.gohighlevel.com/.../155000009502 |

**Implications:**
- Booking capacity and fairness rules live in our allocation engine. GHL calendars are the booking system.
- Workflows the client needs must be built by hand in GHL, or added with the beta API only if their location has it. Put them in the integration guide.

## 5. Module 3: revenue and metrics

| Fact | Status | Source |
|---|---|---|
| Public Payments APIs: orders, subscriptions, transactions (`/payments/orders`, `/payments/subscriptions/:id`, `/payments/transactions`). | OFFICIAL (changelog) | ideas.gohighlevel.com/changelog/public-apis-are-now-available-for-payments-... |
| Invoice lifecycle webhooks exist (invoice events). | OFFICIAL | WebhookIntegrationGuide (event categories) |
| Opportunity status: open, won, lost or abandoned. `monetaryValue` is a number, and OpportunityStatusUpdate fires on changes. | OFFICIAL (docs) | marketplace.gohighlevel.com/docs/ghl/opportunities/update-opportunity/ |

**Implication:**
- Opportunity value is "expected or closed revenue", not cash.
- Cash must come from transactions: GHL payments, plus Stripe or another processor read directly if the client takes payments outside GHL. That is a P0 question for the client.
- Show rate comes from appointment status. Appointments with no status update must stay "unknown", never counted as shown or no-show.

## 6. Module 4: AI phone setter (the big finding)

| Fact | Status | Source |
|---|---|---|
| **GHL native Voice AI outbound: up to 5,000 calls per location per day, and up to 10 calls per minute per location.** Overflow moves to the next day. | OFFICIAL | help.gohighlevel.com/.../155000006598-voice-ai-outbound-calling ; .../155000006679 compliance checks |
| Each phone number can be called **once per day** and at most **14 times in 14 days**. Calls run only **8am–8pm in the contact's time zone**, same-country domestic only. KYC is required. Calling can be paused automatically for Acceptable Use Policy breaches. | OFFICIAL | same |
| GHL does **not** check contact consent. The business is responsible for consent, opt-outs and DND. | OFFICIAL | same |
| Native outbound calls are placed only through the workflow action "Voice AI Outbound Call". | OFFICIAL | same |
| Voice AI call logs and transcripts by API: `GET /voice-ai/dashboard/call-logs` and `/{callId}`. | OFFICIAL (help + docs) | help.gohighlevel.com/.../155000006379 |
| A Vapi integration exists in GHL workflows. Vapi's default concurrency is 10, raisable in Vapi. | OFFICIAL (GHL help) | help.gohighlevel.com/.../155000007349 |
| Standard LC Phone outbound is limited to about 10 calls per minute per sub-account. | UNVERIFIED (Kixie blog) | kixie.com review |

**Implications:**
- **20,000 dials per day is impossible with GHL native Voice AI on one location.** The cap is 5,000 per day, and 10 per minute over a 12-hour window is only 7,200 even without the cap.
- Spreading the load across several locations to get around the limits would breach the spirit of the Acceptable Use Policy, and our own rule against bypassing carrier and platform limits.
- The realistic design is an **external dialling stack**:
  - a voice platform (Vapi, Retell or similar) or a custom stack (Twilio/Telnyx with speech-to-text, an LLM and text-to-speech)
  - with its own concurrency (needs about 25–60 concurrent lines, depending on call length and connect rate)
  - and its own compliance layer (consent, DNC, hours)
  - writing outcomes, recordings and bookings back to GHL by API
- Check the API budget:
  - 20,000 dials, each with about 3–5 GHL writes, is about 60,000–100,000 API calls per day. That fits inside 200,000 per day per app install.
  - Bursts must be smoothed, because 100 requests per 10 seconds is about 10 per second.

## 7. Open questions for the client (feed into Phase 0)

1. Which GHL plan do they have, how many locations, and do they agree to install a private Marketplace app?
2. Where are payments taken: GHL payments, Stripe, or other? Are there payment plans?
3. Where is their sales tracker kept (Google Sheets?), and what format does it use?
4. Which countries and states do they call, and how do they collect consent today?
5. Their exact grading and routing rules: can they share their current application questions and closer tiers?
6. Do they already use GHL Voice AI or Conversation AI, or any external dialler?
