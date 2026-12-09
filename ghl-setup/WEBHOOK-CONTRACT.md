# Contract: GHL workflows → AI Sales OS app

GHL workflows call our app with the standard **Webhook** action:
- POST `{OS_PUBLIC_URL}/webhooks/ghl/workflow`
- Header: `X-OS-Secret: <value of env OS_WEBHOOK_SECRET>`. Workflow webhooks are not signed by GHL, so this shared secret is the authentication. Reject the request if it is missing or wrong.
- `OS_PUBLIC_URL` is a tunnel (cloudflared quick tunnel) to http://127.0.0.1:8090 while testing locally.

## Body

GHL's Webhook action sends its **standard payload**: the contact fields at the top level, for example `contact_id`, `first_name`, `last_name`, `email`, `phone`, `tags`, plus custom fields by name. Depending on the trigger, it also includes objects such as `location`, `workflow`, `triggerData`, `appointment`, `opportunity`, `order` or `payment`, and form fields when a form triggers it. The exact keys vary by trigger, so the app must parse defensively, store the raw body in the events table, and never crash on unknown shapes.

Each workflow also adds **customData** key/value pairs, which arrive merged into the body (sometimes under `customData`). Always look in both places:

| key | meaning |
|---|---|
| `os_event` | one of: `application_submitted`, `appointment_status`, `opportunity_status`, `payment_received`, `inbound_message`, `call_disposition`, `setter_enqueue` |
| `os_wf` | workflow name, used for tracing |

## Idempotency

GHL can retry. Build the idempotency key from:
- `os_event`
- the contact id
- the most specific object id available (appointment, opportunity, payment/transaction, or message id)
- the status
- the trigger timestamp, when present

The same key must never be processed twice.

## Response

Always return 200 quickly (`{"ok": true, "event_id": ...}`) and process in the background. Return 401 on a bad secret.

## What each event does in the app

- `application_submitted` → grade the application, allocate a closer and propose or book a slot. Write back to GHL through the live adapter:
  - custom fields: `ai_grade`, `ai_score`, `ai_grade_reason`, `ai_assigned_closer`, `ai_next_action`
  - tags: `ai-grade-a/b/c/d/review`
  - the assigned user
  - an opportunity in the "AI Sales OS" pipeline
  - an appointment, if a slot is chosen
- `appointment_status` → record booked, confirmed, showed, noshow or cancelled against the appointment, for show-rate tracking.
- `opportunity_status` → record won or lost, with its monetary value. This is closed revenue, not cash.
- `payment_received` → record a cash transaction: amount, currency, transaction id, and status, plus refund status if present. Deduplicate on the transaction id.
- `inbound_message` → add the message to the conversation and re-run QC follow-up detection.
- `call_disposition` → record the closer's disposition-form answers: `disposition`, `cash_collected_on_call`, `offer`, `notes`.
- `setter_enqueue` → add the contact to the AI setter campaign queue. This must pass the compliance checks; never dial seeded or fake numbers for real.
