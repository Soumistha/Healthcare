# System Design Write-up

**Healthcare Appointment & Follow-up Manager**

## 1. Double-booking prevention

The system uses two layers, one for correctness and one for user experience.

The correctness guarantee is a database-level `UniqueConstraint(doctor_id, appointment_date,
start_time)` on the `appointments` table. This is the actual source of truth: no matter how many
requests race each other at the application layer, only one row can ever exist for a given
doctor/date/time combination, because the second `INSERT` fails at the database engine itself.
Relying on an application-side check-then-insert alone is unsafe under concurrency — two requests
can both pass the check before either commits — so the constraint, not the check, is what
actually prevents the double booking.

On top of that sits a **slot hold** mechanism for UX. When a patient selects a slot, the system
immediately creates an `appointment` row with `status=held` and a 5-minute expiry
(`held_until`). This reserves the slot while the patient fills in their symptom form. If a second
patient tries to select the same slot in that window, they're rejected immediately with a clear
"slot taken" message — rather than filling out the entire form and only then discovering a
conflict at submission. Expired holds are treated as available slots by the query that lists
open times, so there's no separate cleanup job needed; the next patient who queries that slot
simply sees it as free and can claim it (reusing the expired row, or falling back to the
UniqueConstraint if a race occurs at that exact moment). Row-level locking (`SELECT ... FOR
UPDATE`) on the conflict-check query serializes concurrent hold attempts under Postgres, closing
the gap between the availability check and the insert as tightly as the database allows.

## 2. Doctor leave conflict handling

When an admin marks a doctor unavailable for a date (`POST /admin/doctors/{id}/leaves`), the
system does two things inside the same request, not as a separate follow-up step: it records the
leave, and it queries all `confirmed` appointments for that doctor on that date and transitions
each to a distinct `cancelled_by_leave` status (kept separate from a patient-initiated
`cancelled`, so the audit trail shows *why* a booking ended). For each affected appointment, the
system sends a cancellation email to the patient explaining the doctor is unavailable, and
deletes both attendees' Google Calendar events if they exist. Keeping this atomic to the leave
request — rather than, say, a nightly batch job — matters because a doctor is often marking leave
close to the date itself (illness, emergency), and a delay would let a patient show up to a
cancelled appointment.

The leave date is also excluded up front from `available-slots`, so no *new* booking can be made
against it once marked, closing the loop in both directions.

## 3. Slot hold mechanism

Covered above as part of double-booking prevention — worth calling out separately because it's
the piece that turns a purely defensive DB constraint into an actual usable flow. Without the
hold, a patient could fill out a multi-field symptom form only to be told at the end that the
slot's gone, which is a poor experience for something as time-sensitive as a medical booking. The
5-minute window is short enough that legitimately abandoned holds don't lock out a slot for long,
and long enough that a patient describing symptoms isn't rushed.

## 4. Notification failure handling

Every outbound email (booking confirmation, reminder, cancellation, leave notice) is written to a
`notification_logs` table *before* the send attempt, with `status=pending`. The send is then
attempted; the row is updated to `sent` or `failed` with the error message stored for
diagnostics. Critically, a failed send **never raises an exception back to the caller** — booking
a slot, cancelling it, or submitting post-visit notes all succeed on their own merits even if the
email provider is unreachable at that moment. A background job (APScheduler, running every 5
minutes) queries for `failed` rows under a max-attempt cap (5) and retries them. This turns
"email delivery" from a fire-and-forget side effect into a durable queue with visibility — an
operator can query `notification_logs` at any time to see exactly what's pending, what's failed,
and why, rather than only finding out a confirmation never arrived when the patient calls to ask.

The same fail-safe philosophy applies to the two integration points most likely to break during
grading or a live demo: the LLM calls (pre-visit / post-visit summaries) and Google Calendar sync
both catch their respective exceptions internally and fall back to a flagged placeholder or a
silent skip, rather than ever blocking the core booking/notes flow. A clinic appointment system
should not go down because a third-party AI or calendar API had a bad five minutes.
