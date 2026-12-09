# API and webhook reference

Base URL: `http://127.0.0.1:8091` (or `$PORT`). All bodies are JSON. Money in responses is in **cents** unless stated.

## Authentication

| Caller | Rule |
|---|---|
| Local scripts (no proxy headers) | `/api/*` needs no secret. |
| Anything arriving through a tunnel or proxy (`cf-connecting-ip`, `x-forwarded-for`, `x-real-ip` or `forwarded` header present) | Only `/webhooks/*` and `/healthz` are reachable. `/api/*` is reachable with a valid `X-OS-Secret`. Every dashboard page returns 403, because the dashboard has no login. Set `OS_ALLOW_REMOTE_UI=1` to lift this on purpose. |
| `/webhooks/ghl/workflow` | Shared secret, always. |
| `/webhooks/ghl` | Ed25519 `X-GHL-Signature`, or the shared secret when no signature is sent. |

The shared secret is `OS_WEBHOOK_SECRET`, or the contents of `~/.ghl/os_webhook_secret` when the variable is not set. With no secret configured every webhook is rejected. The secret is never stored or logged: it is replaced by `[redacted]` before the body is saved.

## POST /webhooks/ghl/workflow

The receiver for GHL's workflow **Webhook** action. Contract: `ghl-setup/WEBHOOK-CONTRACT.md`.

- Secret: header `X-OS-Secret`, or a field `os_secret` in the body or in `customData`. If both are sent, the header wins.
- Always answers `200 {"ok": true, "event_id": "...", "duplicate": false}` and processes in the background. `401` on a bad or missing secret. An unknown `os_event` is stored and answered with `"ignored"`. A body that is not JSON is stored and answered with `"ok": false`.
- The result of processing is on the Integrations page and at `/events/{event_id}`.

Every value is looked up in `customData` first, then in the standard payload. Send values as `customData` keys when the standard payload does not carry them.

| os_event | What the app does | Fields it reads (first match wins) |
|---|---|---|
| `application_submitted` | Grades, allocates a closer, books a slot, writes back to GHL | Contact fields. Answers by field name, any case and spacing: `business_type`, `monthly_revenue`, `budget`, `timeline`, `decision_maker`, `problem` (or `biggest challenge`), `goal` |
| `appointment_status` | Records booked / confirmed / showed / noshow / cancelled | id: `appointment_id`, `appointment.id`, `calendar.appointmentId`. status: `status`, `appointment.appointmentStatus`, `calendar.appoinmentStatus` (GHL's spelling), `calendar.status`. start: `start_time`, `appointment.startTime`, `calendar.startTime`. closer: `closer`, `appointment.assignedUserId`, `user.id` |
| `opportunity_status` | Records won / lost / open / abandoned with its value (closed revenue, not cash) | id: `opportunity_id`, `opportunity.id`, `id`. status: `status`, `opportunity.status`. value: `monetary_value`, `opportunity.monetaryValue`, `lead_value` |
| `payment_received` | Records a cash transaction, deduplicated on the transaction id | id: `transaction_id`, `payment.transaction_id`, `payment.id`, `order.id`, `invoice.id`. amount (currency units, e.g. `2500.00`): `amount`, `payment.amount`, `order.amount`, `invoice.amount_paid`. status: `payment_status`, `status`, `payment.status` (default `succeeded`). refund: `refund_status`, `refund_amount`. Optional `kind`: `deposit`, `balance`, `instalment`, `subscription`, `full` |
| `inbound_message` | Adds the message to the conversation, re-runs QC and follow-up detection | text: `message_body`, `message.body`. id: `message_id`, `message.id`. Optional `direction` (default inbound), `conversation_id` |
| `call_disposition` | Records the closer's post-call form | `disposition` (must match a label in `config/dispositions.yaml`), `cash_collected_on_call`, `offer`, `notes`, optional `appointment_id`. Without an appointment id it attaches to the contact's latest started appointment |
| `setter_enqueue` | Adds the contact to the "GHL workflow queue" campaign | Contact fields, `phone`, `timezone`, `os_consent` (`true` to record consent; without it the contact is never callable), `dnd` |

`setter_enqueue` only queues for the **simulated** dialler. No real call is placed to workflow contacts.

### Idempotency

The key is a hash of: `os_event`, contact id, the most specific object id (appointment, opportunity, transaction or message id), the status, and the trigger timestamp when present (`os_ts`, `trigger_ts`, `timestamp`, `triggerData.timestamp`). The same key is never processed twice.

Two additions to the contract, so different events are not collapsed into one when GHL sends no object id:
- `inbound_message` with no message id uses a hash of the message text.
- `application_submitted` with no submission id uses a hash of the answers.

Add `os_ts: {{right_now.iso}}`-style custom data to a workflow if the same contact can legitimately trigger the same event twice with identical content.

### Write-back to GHL (application_submitted)

Through the GHL adapter, each write idempotent and logged (Integrations page, "Writes to GHL"):

| Write | Detail |
|---|---|
| Custom fields | `ai_grade`, `ai_score`, `ai_grade_reason`, `ai_assigned_closer`, `ai_next_action`. Field ids are looked up by field key; unknown keys are sent by key. |
| Tags | one of `ai-grade-a`, `ai-grade-b`, `ai-grade-c`, `ai-grade-d`, `ai-grade-review`; the other four are removed. |
| Opportunity | upsert in the pipeline named "AI Sales OS" (first stage, or the stage mapped for the grade). Skipped with a logged reason if the pipeline does not exist. |
| Assigned user | needs the closer mapped to a GHL user (below). Skipped with a logged reason otherwise. |
| Appointment | created when a slot was booked and a calendar is mapped. `toNotify` is false and `ignoreFreeSlotValidation` is never set. |

In mock mode the same five writes are recorded with status `mocked` and nothing leaves the machine. Seeded and simulated records are always forced through the mock adapter, even in live mode.

### Mapping file (needed for assigned user and appointment in live mode)

`config/ghl_mapping.json` (or `GHL_MAPPING_FILE`). The closer keys are `maya`, `daniel`, `priya`, `tom`, `sofia`.

```json
{
  "pipeline_id": "optional, otherwise the pipeline named AI Sales OS is used",
  "stage_ids": {"A": "stageId", "B": "stageId", "C": "stageId", "D": "stageId", "Review": "stageId"},
  "calendar_id": "fallback calendar id",
  "closers": {"maya": {"user_id": "ghlUserId", "calendar_id": "ghlCalendarId"}}
}
```

## POST /webhooks/ghl

For GHL app (Marketplace) webhooks and for scripts.

- With `X-GHL-Signature`: the Ed25519 signature must verify against `GHL_WEBHOOK_PUBLIC_KEY`. A signed request that fails is rejected even if it also carries the shared secret.
- Without a signature: `X-OS-Secret` is required.
- Dedupe key: `webhookId`, else header `X-Idempotency-Key`, else `idempotency_key` / `event_id` in the body, else a hash of the body.
- Processed synchronously. Response: `{"ok", "event_id", "duplicate", "type", "status", "result", "error"}`.

GHL types understood: `AppointmentCreate`, `AppointmentUpdate`, `OpportunityCreate`, `OpportunityUpdate`, `OpportunityStatusUpdate`, `OpportunityMonetaryValueUpdate`, `InboundMessage`, `OutboundMessage`. Other types are stored as `ghl.<Type>` and not processed.

Scripts can also post an internal event directly:

```json
{"type": "payment.received", "webhookId": "any-unique-id",
 "payload": {"transaction_id": "txn_1", "contact_id": "abc", "amount": 1000, "currency": "USD", "status": "succeeded", "kind": "deposit"}}
```

Internal types: `appointment.booked`, `appointment.status`, `call.disposition`, `opportunity.status`, `payment.received`, `message.received`.

## POST /api/applications/grade

```json
{"contact": {"id": "ghlContactId", "name": "Dana Whitfield", "email": "dana@example.com", "phone": "+1..."},
 "answers": {"business_type": "coaching", "monthly_revenue": "$45k", "budget": "$10,000", "timeline": "ASAP",
             "decision_maker": "Yes", "problem": "...", "goal": "..."},
 "allocate": true, "write_back": false, "label": "SANDBOX", "source": "import script"}
```

- `contact` needs `id`, `email` or `phone`. An existing contact is matched (id, then email, then phone); no duplicate is created.
- `allocate: false` grades only. `dry_run: true` grades without storing anything and needs no contact.
- `write_back: true` performs the GHL writes listed above.
- `label`: `MOCKED`, `SANDBOX` or `LIVE`. Default `SANDBOX` when the GHL adapter is live, otherwise `MOCKED`. `MOCKED` records are never written to a real account.

Response: `grade` (A, B, C, D, Review), `score`, `explanation`, `criteria[]` (score, weight, points, reason), `missing[]`, `next_action`, `rule_version`, `model_version`, `allocation` (`decision_id`, `outcome`, `strategy`, `reason`, `closer`), `slot` (`appointment_id`, `start_utc`, `duration_min`), `ghl_writes[]`, `elapsed_ms`.

`outcome` is `booked`, `queued:qualification` (C), `queued:disqualified` (D), `queued:human_review` (Review) or `queued:no_capacity`.

## GET /api/metrics/summary

Optional `?from=YYYY-MM-DD&to=YYYY-MM-DD` (UTC dates; appointments and calls by scheduled start, payments by payment time).

Returns `cash` (gross, refunds, net, attributed_net, unattributed_net, failed_payments), `cash_per_lead` and `cash_per_call` (each with value, numerator, denominator), `show_rate` (numerator, denominator, rate, unknown, upcoming, cancelled, rescheduled, duplicate, low, high), `appointments`, `calls_attended`, `deals`, `conversion_pct`, `expected_revenue`, `closed_revenue`, `closers[]`, `reconciliation`, `data_labels`.

## Other endpoints

| Endpoint | Purpose |
|---|---|
| `GET /healthz` | Liveness, event count, GHL mode |
| `GET /api/setter/stats?campaign=ID` | Live campaign numbers (same data as the SSE stream) |
| `GET /events/setter?campaign=ID` | Server-sent events for the AI Phone Setter dashboard |
| `GET /export/{payments,leads,calls,closers,appointments}.csv` | CSV exports, optional `from` / `to` |
| `GET /events/{event_id}` | One event: payload, raw body (secret removed), processing result |
| `GET /api/docs` | OpenAPI page generated by FastAPI |
