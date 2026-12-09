# BUILD SHEET: GHL setup for the AI Sales OS demo (TEST sub-account only)

For a person or a browser agent. Work only in the **test** sub-account. Do not publish anything that sends SMS or email: none of these workflows sends messages; they only tag contacts and call our webhook.

You need two values from the operator before starting:
- `OS_URL`: the public URL of the AI Sales OS app (a tunnel such as `https://xxxx.trycloudflare.com`). The webhook URL is `OS_URL/webhooks/ghl/workflow`.
- `OS_SECRET`: the shared secret string.

The setup script (`provision.py`) may already have created the custom fields, tags, pipeline and calendars. In each step below, **first check whether the item exists; if it does, skip the step.**

---

## Step 1: Custom fields (skip if they exist)

Go to **Settings → Custom Fields → Add Field**, choose **Contact**, and add each field below with the type shown:

| Field | Type |
|---|---|
| ai_grade | Single line |
| ai_score | Number |
| ai_grade_reason | Multi line |
| ai_assigned_closer | Single line |
| ai_next_action | Single line |
| ai_missing_info | Multi line |
| app_business_type | Single line |
| app_monthly_revenue | Number |
| app_budget | Number |
| app_problem | Multi line |
| app_urgency | Single line |
| app_desired_outcome | Multi line |
| app_decision_maker | Single line |
| app_previous_experience | Single line |
| last_disposition | Single line |
| cash_collected_total | Monetary |
| setter_last_outcome | Single line |

## Step 2: Pipeline (skip if "AI Sales OS" exists)

Go to **Opportunities → Pipelines → Create new pipeline** and name it **AI Sales OS**. Add these stages, in order:
1. Application received
2. Graded - qualified
3. Call booked
4. Call held
5. Offer made
6. Won
7. Lost
8. Nurture

Save.

## Step 3: Closer calendars (skip any that exist)

For each closer user (up to 5), go to **Calendars → Calendar Settings → Create Calendar → Personal booking (one-on-one)** and set:
- Name: `AI OS - <closer name>`
- Team member: that closer
- Duration 45 min, interval 60 min, Mon–Fri 09:00–17:00

Save.

## Step 4: Two forms

Go to **Sites → Forms → Builder → Add Form → Blank form**.

**4a. Form "AI OS - Application"**

Fields, each mapped to the custom field of the same meaning:
- First name, Last name, Email, Phone (standard fields)
- Business type → `app_business_type`
- Monthly revenue (number) → `app_monthly_revenue`
- Budget to invest (number) → `app_budget`
- Main problem → `app_problem`
- How soon do you want to start? → `app_urgency`
- Desired outcome → `app_desired_outcome`
- Are you the decision maker? → `app_decision_maker`
- Previous experience → `app_previous_experience`

Save.

**4b. Form "AI OS - Call Disposition"** (filled in by closers after each call)

- Email of the prospect (standard field, used to match the contact)
- Disposition: dropdown with these options:
  - No answer
  - No-show
  - Rescheduled
  - Follow-up required
  - Qualified
  - Not qualified
  - Interested
  - Objection raised
  - Proposal presented
  - Closed won
  - Closed lost
  - Payment pending
  - Deposit received
  - Full payment received
  - Nurture
- Cash collected on call (number)
- Offer (single line)
- Notes (multi line)

Save.

## Step 5: The seven workflows

Every workflow has the same shape: **one trigger → (optional tag) → one Webhook action**.

To create each one:
1. Go to **Automation → Workflows → Create Workflow → Start from scratch**.
2. Rename it (pencil icon at the top) to the exact name given.
3. **Add New Trigger** → pick the trigger → add the filter given → **Save Trigger**.
4. Click **+** under the trigger and add the actions listed.

**The Webhook action**, the same in every workflow:
- Action: **Webhook**
- Method: **POST**
- URL: `OS_URL/webhooks/ghl/workflow`
- Headers: key `X-OS-Secret`, value `OS_SECRET`. If the action has no headers section, add it as Custom Data instead, with key `os_secret`.
- Custom Data, three key/value rows:
  - `os_event` = the value given for each workflow
  - `os_wf` = the workflow name
  - `contact_id` = `{{contact.id}}`
- Save the action.

Leave each workflow in **Draft** until the operator says "publish". Then toggle **Publish** and Save.

| # | Workflow name (exact) | Trigger | Trigger filter | Actions before the Webhook | os_event |
|---|---|---|---|---|---|
| 1 | AI OS \| Application submitted -> grade & allocate | Form Submitted | Form is **AI OS - Application** | Add Contact Tag `ai-os-application` | `application_submitted` |
| 2 | AI OS \| Appointment status -> show-rate tracking | Appointment Status | Calendar is any **AI OS - …** calendar (or no filter) | none | `appointment_status` |
| 3 | AI OS \| Opportunity status -> closed revenue | Opportunity Status Changed | In pipeline **AI Sales OS** | none | `opportunity_status` |
| 4 | AI OS \| Payment received -> cash attribution | Payment Received | no filter | none | `payment_received` |
| 5 | AI OS \| Customer replied -> conversation QC | Customer Replied | Reply channel: any | none | `inbound_message` |
| 6 | AI OS \| Call disposition form -> sales metrics | Form Submitted | Form is **AI OS - Call Disposition** | none | `call_disposition` |
| 7 | AI OS \| Tag ai-setter-queue -> AI phone setter queue | Contact Tag | Tag Added = `ai-setter-queue` | none | `setter_enqueue` |

In **Workflow Settings** (gear icon) for every workflow, set **Allow re-entry: ON**, because a contact can book, reschedule and pay several times.

## Step 6: Test, with fake data only

1. Open the **AI OS - Application** form preview and submit it with first name `Test`, email `test.applicant@example.com` and phone `+12025550199`.
2. In the workflow's **Execution Logs**, check that the Webhook step shows status 200.
3. Report back to the operator:
   - which steps were skipped because the item already existed
   - which steps were created
   - the execution-log result for workflow 1

## Do not

- Do not add SMS, email or call actions.
- Do not publish while the operator still has the app in mock mode.
- Do not use real phone numbers or emails in tests.
