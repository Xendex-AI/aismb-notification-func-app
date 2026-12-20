# Notification Function App: How It Works

An Azure Functions (Python) app that sends WhatsApp reminders to patients for doctor
appointments, lab visits and follow-ups. It only **sends**. Inbound WhatsApp messages
are handled by the main MediNexus app.

## 1. Overview

```
                  every 5 min
  Azure Timer ───────────────▶ reminder_dispatcher ──┐
                                                      │ 1. read upcoming visits
  Meta (delivery events) ──▶ whatsapp_status ─────────┤ 2. decide which stage is due
     (forwarded by main app)                          │ 3. claim row in reminder_log
                                                      │ 4. send template
                                                      ▼ 5. record result / status
                                              PostgreSQL (shared MediNexus DB)
                                                      │
                                                      ▼
                                        WhatsApp Cloud API (Graph API, templates)
```

| Part | File | Role |
|------|------|------|
| Entry points | `function_app.py` | Timer trigger and two HTTP functions; orchestration |
| Scheduling rules | `reminders.py` | Pure logic: which stage is due (no I/O, unit tested) |
| Database | `db.py` | All SQL: queries, claim, status updates |
| WhatsApp | `whatsapp_client.py` | Graph API calls, returns message ID or error |
| Lab visits SQL | `lab_query.sql` | Query for lab appointments; edited without code changes |
| Schema | `migrations/001_reminder_log.sql` | Audit and duplicate-guard table |
| Tests | `tests/test_reminders.py`, `tests/simulate.py` | Unit tests; time simulation on a local DB |

## 2. Functions

| Function | Trigger | Purpose |
|----------|---------|---------|
| `reminder_dispatcher` | Timer, `0 */5 * * * *` | Send due visit reminders, then follow-up reminders |
| `whatsapp_status` | HTTP POST `/api/whatsapp-status` (function key) | Apply Meta delivery events (sent, delivered, read, failed) to `reminder_log` |
| `test_send` | HTTP POST `/api/test-send` (function key) | Send a test message. **Disabled** unless `ENABLE_TEST_SEND=true`; never enable in production |

### One dispatcher run

1. If `REMINDERS_ENABLED` is `false`, log and stop (kill switch).
2. Open one DB connection.
3. **Visit reminders** (`_process_visit_reminders`):
   1. Fetch upcoming `SCHEDULED` doctor visits (`db.fetch_doctor_visits`) and lab visits (`db.fetch_lab_visits`) that start within the look-ahead window (longest stage offset plus 1 hour).
   2. Load existing `reminder_log` rows for those visits.
   3. For each visit, `reminders.due_stages()` decides whether a stage should be sent now.
   4. Claim the (visit, stage) row, send the WhatsApp template, and record the outcome.
4. **Follow-up reminders** (`_process_followup_reminders`): separate legacy flow, in its own try/except so a failure there does not affect visit reminders.
5. Close the connection.

## 3. Reminder stages and timing

| Stage | Sent | Default |
|-------|------|---------|
| `D1` | 24 hours before the visit | on |
| `H2` | 2 hours before | on |
| `H1` | 1 hour before | off |
| `M30` | 30 minutes before | off |

Set with `REMINDER_STAGES` (for example `D1,H2,M30`).

Rules (`reminders.due_stages`):
- A stage is sent in the window `[send_time, send_time + grace)`. Grace is 20 minutes (`REMINDER_GRACE_MINUTES`). A missed run is caught up inside the window. A reminder that is too late is not sent.
- **Quiet hours:** nothing is sent between 21:00 and 08:00 IST. Such reminders move to 08:00. If 08:00 is after the visit start, the reminder is dropped.
- **Late booking:** if several stages are due at once, only the most imminent is sent. The earlier ones are recorded as `SKIPPED`.
- A visit that has already started gets nothing.
- Retries: a `FAILED` row that is marked retryable is attempted again, up to `REMINDER_MAX_ATTEMPTS` (3), while still inside the window.
- Time zone: visit times are computed in `Asia/Kolkata` and compared with UTC `now`.

## 4. Message content

Messages use WhatsApp **approved templates** only (category Utility), in the language
given by `TEMPLATE_LANG`.

Template per stage and visit type: `REMINDER_TEMPLATE_<STAGE>_<DOCTOR|LAB>`, for example
`REMINDER_TEMPLATE_H2_DOCTOR`. Doctor reminders default to `appointment_reminder`. A
stage with no template configured is skipped with a warning and leaves no log row, so it
sends as soon as a template is set.

Variable order is set by `REMINDER_DOCTOR_PARAMS` and `REMINDER_LAB_PARAMS` (comma-separated tokens):

| Token | Value |
|-------|-------|
| `patient` | patient name |
| `doctor` | doctor name |
| `test` | lab test names, comma-separated |
| `department` | department |
| `date`, `time` | visit date and time in IST (`10 December 2026`, `10:30 AM`) |
| `facility` | hospital or lab centre name (falls back to `FACILITY_NAME`) |
| `location` | address (falls back to `FACILITY_LOCATION`) |

Default doctor layout: `patient,doctor,department,date,time` (matches the existing approved
5-variable template). Empty values are replaced by `-` because WhatsApp rejects empty variables.

**Recipient:** the patient's phone if `relation_to_requester = 'self'`, otherwise
`requested_by_phone`. Ten-digit numbers get the `91` prefix. A number that is not 12 digits
is recorded as `FAILED` with `BAD_PHONE`.

## 5. Database connection

### How it connects

`db.get_connection()` opens a plain **`psycopg2`** connection from environment variables.
There is no connection pool: one connection is opened per timer run (and per status-webhook
call) and closed when the run ends.

| Variable | Default | Meaning |
|----------|---------|---------|
| `DB_HOST` | `localhost` | Postgres host |
| `DB_PORT` | `5432` | Port |
| `DB_NAME` | `postgres` | Database name |
| `DB_USER` | `postgres` | User |
| `DB_PASSWORD` | empty | Password |

| Environment | Where values live | Example target |
|-------------|-------------------|----------------|
| Local, via `func start` | `local.settings.json` (git-ignored) | Supabase pooler or local docker |
| Local test DB (docker) | environment in `tests/simulate.py` | `localhost:5434`, database `medinexus` |
| Azure | Function App → Application settings | Production Postgres |

Notes:
- Supabase requires SSL. psycopg2's default `sslmode=prefer` uses it when offered. To force it, set the standard `PGSSLMODE=require` environment variable.
- The Supabase pooler host (`...pooler.supabase.com`) is the shared connection pooler. Keep to short-lived connections, as done here.
- Credentials must only live in Application settings (Azure) or the git-ignored `local.settings.json`. Never commit them.
- **Never run the dispatcher with production credentials without a safe mode** (see section 8). It sends real messages.

### Transactions

Each helper in `db.py` commits itself. Reads also commit, to end the read transaction
(no idle-in-transaction connections). After an error in one visit, the code rolls back and
continues with the next visit.

### Row-level security

The MediNexus database enables **row-level security** on tenant tables (`appointments`,
`patients`, `slots` and others). The local test user `postgres` is a superuser and bypasses
it. **A normal DB role does not.** Before production, confirm the role used by this app can
read the tables listed below (and write `reminder_log`), or that it has the privileges your
RLS policies require.

## 6. Tables used

| Table | Access | Used for |
|-------|--------|----------|
| `appointments` | read | Doctor and lab visits (`appointment_type = 'DOCTOR'` or `'LAB'`, `status = 'SCHEDULED'`) |
| `slots` | read | Doctor visit start time (`appointment_date + start_time`) for slot-booked visits |
| `doctor_sessions` | read | Token-mode doctor bookings: session start on the appointment date anchors their day-before (D1) reminder; fallback is 09:00 IST on the appointment date |
| `patients` | read | Name and phone |
| `doctors` | read | Doctor name |
| `hospitals` | read | Facility name, address, city |
| `lab_appointment_items` | read | Test names for a lab visit |
| `lab_centres` | read | Lab centre name and address |
| **`reminder_log`** | read and write | Duplicate guard, audit, delivery status (created by `migrations/001_reminder_log.sql`) |
| `followup_offers`, `post_visit_reminder_records` | read and write | Legacy follow-up flow; not present in every database |

### `reminder_log`

One row per (visit, stage). `UNIQUE (visit_type, visit_id, stage)` is the duplicate guard.

| Column | Meaning |
|--------|---------|
| `visit_type`, `visit_id`, `stage` | What was reminded (`DOCTOR`/`LAB`, appointment id, `D1`/`H2`/`H1`/`M30`) |
| `patient_id`, `hospital_id`, `to_phone` | Who and where |
| `template_name`, `template_lang`, `params` | Exactly what was sent |
| `status` | `PENDING`, `SENT`, `DELIVERED`, `READ`, `FAILED`, `SKIPPED` |
| `wa_message_id` | Meta message id, used to match status webhooks |
| `error_code`, `error_message`, `retryable`, `attempts` | Failure details |
| `scheduled_for` | Visit start time |
| `sent_at`, `delivered_at`, `read_at` | Timeline |

A view `reminder_daily_report` counts rows by day, hospital, visit type, stage and status.

## 7. Duplicate prevention and delivery status

**Claim before send.** `db.claim_reminder()` inserts the (visit, stage) row with status
`PENDING` using `INSERT ... ON CONFLICT`. Only the run that wins the insert sends the
message, so two overlapping runs cannot both send. A `FAILED` row that is retryable and has
attempts left can be claimed again.

**Status lifecycle:**
`PENDING` → `SENT` (Meta accepted, `wa_message_id` stored) → `DELIVERED` → `READ`,
or `FAILED`. Webhook events can arrive out of order; the status only moves forward and the
`delivered_at` and `read_at` timestamps are filled in regardless.

**Delivery webhook.** Meta posts status events to the main app's `/webhook`. The main app
forwards the same JSON to `POST /api/whatsapp-status?code=<function key>`. The function
reads `entry[].changes[].value.statuses[]` and updates the row matching `wa_message_id`.

**Failure handling.** `whatsapp_client` returns the Meta error code. Network errors, HTTP
5xx and rate limits (`130429`, `131056`, `131016`, `131000`) are retryable. Everything
else (bad template, bad number, auth) is permanent and is recorded without retry.

A message stuck in `PENDING` (crash between claim and send) is not re-sent automatically,
to avoid a double send. Review such rows manually.

## 8. Configuration reference

| Setting | Default | Purpose |
|---------|---------|---------|
| `PHONE_NUMBER_ID`, `ACCESS_TOKEN` | none | WhatsApp Cloud API. Use a permanent system-user token |
| `TEMPLATE_LANG` | `en` | Template language code (must match the approved template) |
| `REMINDERS_ENABLED` | `true` | Global kill switch |
| `REMINDER_ENABLED_HOSPITALS` | all | Comma-separated hospital ids |
| `REMINDER_STAGES` | `D1,H2` | Stages to send |
| `REMINDER_GRACE_MINUTES` | `20` | Catch-up window |
| `REMINDER_MAX_ATTEMPTS` | `3` | Attempts per stage |
| `REMINDER_TEMPLATE_<STAGE>_<TYPE>` | doctor: `appointment_reminder` | Template per stage and visit type |
| `REMINDER_DOCTOR_PARAMS`, `REMINDER_LAB_PARAMS` | see section 4 | Variable order |
| `FACILITY_NAME`, `FACILITY_LOCATION` | empty | Fallback facility text |
| `SLOT_TEMPLATE_NAME`, `FOLLOWUP_TEMPLATE_NAME` | `appointment_reminder`, `follow_up_reminder` | Legacy defaults |
| `REMINDER_RUN_ON_STARTUP` | off | Fire the timer once on host start |
| `ENABLE_TEST_SEND` | off | Expose `/api/test-send` (local only) |
| `AzureWebJobsStorage` | none | Required by the Functions host for timers |

**Safe test modes** (neither writes to the database):
- `REMINDER_DRY_RUN=true`: log what would be sent, send nothing.
- `REMINDER_TEST_PHONE=91XXXXXXXXXX`: send every message to this one number instead of the patient (up to `REMINDER_TEST_LIMIT`, default 5, per run).
- `REMINDER_SIMULATED_NOW=2026-12-10T08:00+05:30`: override the clock.

## 9. Lab reminders

Lab visits are rows in `appointments` with `appointment_type = 'LAB'`. They are selected
by `lab_query.sql`. While that file contains the marker `LAB_QUERY_NOT_CONFIGURED` lab
reminders stay off. The query must return: `visit_id`, `patient_id`, `hospital_id`,
`start_at` (timestamptz), `patient_name`, `test_name`, `send_to_phone`; optionally
`facility_name` and `facility_location`. It receives the current time as `%(now)s`.
Duplicates are not filtered in SQL; `reminder_log` handles that.

Lab messages need lab templates (`REMINDER_TEMPLATE_<STAGE>_LAB`). Until dedicated lab
templates are approved, the local simulation reuses `appointment_reminder` with a
`patient,test,facility,date,time` layout.

## 10. Testing

| What | How |
|------|-----|
| Scheduling rules | `python -m unittest tests/test_reminders.py -v` (13 tests, no DB) |
| Full flow with a simulated clock | `python tests\simulate.py` (local docker DB on port 5434, fake WhatsApp sender) |
| Real sends to test numbers | `python tests\simulate.py --live` (only the two test numbers are allowed) |
| Single send | `POST /api/test-send` with `ENABLE_TEST_SEND=true` |

`simulate.py` refuses to run unless the DB host is `localhost`, seeds test patients and
visits, steps the clock in 5-minute increments and checks: correct timing, no duplicates,
retry after failure, cancellation, late booking, quiet hours and delivery-status updates. It
removes its own rows when finished.

## 11. Deployment

1. Function App on **Python 3.11 or 3.12** (3.10 is end of life), with a real storage account.
2. Apply `migrations/001_reminder_log.sql` to the target database first.
3. Put all settings from section 8 in Application settings. Do not set `ENABLE_TEST_SEND`.
4. `func azure functionapp publish <function-app-name>`.
5. Roll out gradually: one hospital with `REMINDER_STAGES=D1`, then add `H2`, then other hospitals.
6. Have the main app forward Meta status events to `/api/whatsapp-status`.
7. Monitor in Application Insights: failed runs, rows with status `FAILED`, auth errors (expired token).

## 12. Known limitations

- TOKEN-mode doctor bookings have no scheduled time; they receive only the day-before D1 reminder (anchored to `slot_time`, else the session start on the appointment date, else 09:00 IST), never H2/H1/M30.
- Follow-up flow depends on `followup_offers`, which is not in every database, and has no timing logic.
- Lab reminders need approved lab templates and a location variable for best results.
- One DB connection per run, no pooling; adequate at current volume.
- Opt-out handling and reply handling (cancel, reschedule) live in the main app.
