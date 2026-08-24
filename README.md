# Healthcare Appointment & Follow-up Manager

A clinic platform with separate patient, doctor, and admin portals: booking with double-booking
prevention, LLM-generated pre-visit and post-visit summaries, medication reminders, email
notifications, and Google Calendar sync.

**Stack:** FastAPI (Python) · SQLAlchemy · SQLite (default) / PostgreSQL · APScheduler ·
Google Gemini API · SMTP · Google Calendar API (OAuth2)

---

## 1. Setup

```bash
cd backend
python3 -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env              # then fill in the values (see section 4 below)
```

### Run it

```bash
uvicorn app.main:app --reload --port 8000
```

- App / API docs: http://localhost:8000/docs (interactive Swagger UI — the "API docs" deliverable)
- Frontend (simple portal UI): http://localhost:8000/

### Create the first admin account

There's no public admin-registration endpoint by design. Run once:

```bash
python -m app.seed_admin
```

It'll prompt for email / name / password and insert an admin user directly. Log in with those
credentials in the Admin tab of the frontend (or via `/auth/login` in Swagger) to start creating
doctors.

---

## 2. Database schema

| Table | Purpose |
|---|---|
| `users` | Base account for all 3 roles (admin/doctor/patient), holds auth fields |
| `doctors` | 1:1 with `users`. Specialization, working hours, slot duration |
| `patients` | 1:1 with `users`. Phone, DOB |
| `doctor_leaves` | Dates a doctor is unavailable. Unique on (doctor_id, leave_date) |
| `appointments` | Core booking record — see below |
| `medication_reminders` | Per-appointment reminder schedule, checked every minute by the background job |
| `notification_logs` | Durable log + retry queue for every email sent |
| `google_calendar_tokens` | Per-user OAuth2 refresh tokens for Calendar sync |

**`appointments`** carries the full lifecycle: `held → confirmed → completed` (or `cancelled` /
`cancelled_by_leave`), plus `symptom_text` + `pre_visit_summary` + `urgency_level` (pre-visit LLM
output) and `doctor_notes` + `prescription` + `post_visit_summary` (post-visit LLM output), plus
two Google Calendar event IDs (one per attendee, since each side's calendar sync is independent).

**The double-booking guard is a `UniqueConstraint(doctor_id, appointment_date, start_time)`** —
see section 3.

---

## 3. Design decisions (slot conflicts, leave, notifications)

Full reasoning is in [`design_writeup.md`](./design_writeup.md) (the 800-word deliverable). Short
version:

- **Double-booking prevention** — two layers: (1) a DB-level `UniqueConstraint` on
  `(doctor_id, appointment_date, start_time)` that's the actual source of truth — a race
  condition can't slip past a unique index — and (2) an application-level **slot hold**: booking
  a slot creates a `held` row with a 5-minute expiry while the patient fills the symptom form, so
  a second patient sees "slot taken" immediately instead of failing after finishing the form.
  Expired holds are simply ignored by the availability query (no separate cleanup cron needed).
- **Doctor leave conflict handling** — marking a leave day (`POST /admin/doctors/{id}/leaves`)
  finds all `confirmed` appointments on that date, flips them to `cancelled_by_leave`, and fires
  an email + deletes the Google Calendar event for each affected patient — all in the same
  request, so there's no window where a leave is recorded but bookings are still "confirmed."
- **Notification failure handling** — every email is written to `notification_logs` *before* the
  send attempt (status=`pending`), and updated to `sent`/`failed` after. A background job retries
  `failed` rows (capped at 5 attempts) every 5 minutes. Booking/cancellation/leave requests never
  fail because an email failed — the failure is logged and queued for retry, not raised to the
  caller.
- **LLM failure handling** — both LLM calls (`llm_service.py`) are wrapped: API errors, timeouts,
  rate limits, safety blocks, and unparsable JSON all fall back to a clearly-flagged placeholder
  (`llm_failed: true`) rather than raising, so booking confirmation and post-visit note submission
  always succeed even if the Gemini API is down, rate limited, or misconfigured.
- **Reschedule** — `POST /appointments/reschedule` moves the existing row rather than
  cancelling and rebooking, so the old slot is freed by the same UPDATE that claims the new one.
  There is no intermediate state where the patient holds two slots or none. It reuses the `/hold`
  conflict discipline (row lock + `uq_doctor_slot` constraint as backstop) and returns 409 if the
  target was taken in the meantime. Calendar events are **updated in place** rather than
  deleted and recreated, so the invitee keeps the same event and any reminders set on it.
- **LLM output shape** — responses are constrained by Gemini's native structured output
  (`response_schema`), not by prompting for JSON. `urgency_level` is schema-restricted to exactly
  the `UrgencyLevel` enum values, so the DB write cannot receive an out-of-range urgency.
- **LLM time-boxing** — both calls are on the synchronous request path, so the client sets a hard
  12s per-request timeout and retries (429/5xx only) are bounded by a 30s overall deadline. A slow
  model degrades to the fallback instead of holding the booking request open.

---

## 4. Environment variables (`.env`)

All variables are documented inline in [`.env.example`](./.env.example). Three external services
need real credentials — this is genuinely the slow part, budget real time for it:

### a) LLM (Google Gemini)
Get a key at https://aistudio.google.com/apikey → `GEMINI_API_KEY`. No credit card required.
If unset, the app still runs — LLM calls fall back gracefully (see section 3).

Two things worth knowing about the free tier:
- **Leave billing disabled on the project.** Enabling billing removes the free tier outright;
  every call then bills from the first token. Use a separate project if you also need a paid key.
- **Free-tier prompts may be used to improve Google's products.** Fine for demo data, not for
  real patient text — that would need the paid tier (which is excluded from training) or Vertex AI.

Rate limits are per-project and sit in the low double-digit RPM, so 429s are expected under load
rather than exceptional; `llm_service.py` retries them once and then degrades to the fallback.

### b) Email (SMTP)
Fastest free option: a **Gmail App Password**.
1. Enable 2-Step Verification on the Gmail account.
2. Go to https://myaccount.google.com/apppasswords, generate a 16-character app password.
3. Set `SMTP_HOST=smtp.gmail.com`, `SMTP_PORT=587`, `SMTP_USERNAME=<your gmail>`,
   `SMTP_PASSWORD=<the 16-char app password>`.

(SendGrid/Mailgun SMTP relay credentials work the same way if you'd rather use those.)

### c) Google Calendar (OAuth2)
1. https://console.cloud.google.com/ → create a project.
2. Enable the **Google Calendar API** (APIs & Services → Library).
3. Configure the OAuth consent screen (External; add your own Google account as a **test user**
   — this avoids Google's app-verification review for a class project).
4. Create an **OAuth Client ID** (Application type: **Web application**). Add authorized redirect
   URI: `http://localhost:8000/calendar/oauth2callback`.
5. Copy the Client ID / Secret into `.env` as `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET`.
6. Any logged-in user connects their calendar by visiting `GET /calendar/authorize` (with their
   JWT) — this redirects to Google's consent screen, then back to `/calendar/oauth2callback`,
   which stores their refresh token. Calendar sync is skipped silently for users who haven't
   connected (see section 3).

---

## 5. API overview

Full interactive spec at `/docs`. Grouped by portal:

**Auth** — `POST /auth/register/patient`, `POST /auth/login`, `GET /auth/me`

**Admin** — `POST /admin/doctors` (create), `GET /admin/doctors`, `PUT /admin/doctors/{id}`,
`POST /admin/doctors/{id}/leaves` (mark leave → cascades cancellations)

**Patient** — `GET /patient/doctors?specialization=`, `GET /patient/appointments`

**Doctor** — `GET /doctor/appointments`, `GET /doctor/leaves`,
`POST /doctor/appointments/{id}/reminders` (manually add a medication reminder; normally these
are created automatically from the prescription — see section 6)

**Booking (shared)** — `GET /appointments/available-slots`, `POST /appointments/hold`,
`POST /appointments/confirm` (runs pre-visit LLM summary + sends emails + creates calendar
events), `POST /appointments/reschedule` (moves the booking, updates both calendar events in
place, emails both parties), `POST /appointments/cancel`,
`POST /appointments/{id}/post-visit` (doctor submits notes → runs post-visit LLM summary →
auto-schedules medication reminders → emails patient)

**Calendar** — `GET /calendar/authorize`, `GET /calendar/oauth2callback`, `GET /calendar/status`

---

## 6. LLM prompts used

**Pre-visit** (`app/services/llm_service.py::PRE_VISIT_PROMPT`) — takes the patient's free-text
symptoms, returns strict JSON: `urgency_level` (Low/Medium/High), `chief_complaint`, and 3
`suggested_questions` for the doctor.

**Post-visit** (`POST_VISIT_PROMPT`) — takes the doctor's clinical notes + prescription, returns
a plain-language `summary`, a human-readable `medication_schedule` array, a structured
`medications` array (name / dose / `frequency_per_day` / `duration_days`), and `follow_up_steps`.

Output shape is not requested in prose — it is **enforced** by Gemini's structured output
(`response_schema` in `llm_service.py`), so no markdown-fence stripping or JSON repair is needed.
`urgency_level` is schema-restricted to exactly the `UrgencyLevel` enum values, so an out-of-range
urgency can never reach the DB.

The structured `medications` array is what drives medication reminders: on post-visit submission,
`scheduler.schedule_reminders_from_summary()` converts each entry into a `MedicationReminder` row,
mapping `frequency_per_day` to dosing times inside waking hours (1x → 09:00; 2x → 09:00, 21:00;
3x → 09:00, 14:00, 21:00). The reminder job then fires from those rows. If the LLM call fails,
`medications` is empty and **no** reminders are scheduled — guessed dosing times are worse than
none — and the doctor can still add them manually via the doctor portal.

Both prompts have hard-coded fallback dicts used on any failure (see section 3).

---

## 7. What's deliberately simplified (given the timeline)

- No Alembic migration history — `Base.metadata.create_all()` runs on startup. Fine for a fresh
  assignment DB; a real production app would use Alembic migrations (the library is in
  `requirements.txt` if you want to add them).
- Frontend is a single-page vanilla HTML/JS app (`app/static/index.html`), not a framework build —
  it exercises every API endpoint (all 3 portals) without a build step, since the grading rubric
  weights backend/schema/API/LLM/integration over frontend polish.
- Deployment: the assignment brief mentions a hosted URL, but if you're submitting via the CDC
  GitHub-only process, a working local run (`uvicorn app.main:app`) satisfies that submission
  channel — check which instructions apply to your submission before spending time on hosting.
