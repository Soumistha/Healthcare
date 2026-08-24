"""
Background jobs:
  1. check_medication_reminders  - every minute, finds active MedicationReminder rows whose
     reminder_times match the current HH:MM and are within [start_date, end_date], and sends
     a reminder email for each.
  2. retry_failed_emails - every 5 minutes, retries NotificationLog rows with status=failed.

Uses APScheduler's BackgroundScheduler (in-process). For a heavier production setup this
would move to Celery + a message broker, but APScheduler keeps the assignment's deployment
footprint to a single process, which matters given free-tier hosting constraints.
"""
import logging
from datetime import datetime, date, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app import models
from app.services import email_service

logger = logging.getLogger("scheduler")


# Dosing clocks for the common frequencies, kept inside waking hours so a 3x/day course
# does not page the patient at 03:00. Anything above 4 is spread evenly across 08:00-22:00.
_DEFAULT_TIMES = {
    1: ["09:00"],
    2: ["09:00", "21:00"],
    3: ["09:00", "14:00", "21:00"],
    4: ["08:00", "13:00", "18:00", "22:00"],
}


def default_reminder_times(frequency_per_day: int) -> list[str]:
    if frequency_per_day <= 0:
        return []
    if frequency_per_day in _DEFAULT_TIMES:
        return _DEFAULT_TIMES[frequency_per_day]
    span = 14 * 60  # 08:00 -> 22:00 in minutes
    step = span // (frequency_per_day - 1) if frequency_per_day > 1 else 0
    times = []
    for i in range(frequency_per_day):
        minutes = 8 * 60 + step * i
        times.append(f"{minutes // 60:02d}:{minutes % 60:02d}")
    return times


def schedule_reminders_from_summary(
    db: Session, appointment_id: str, summary: dict, start: date | None = None
) -> int:
    """Turn the post-visit summary's structured `medications` into MedicationReminder rows.

    This is what makes reminders derive from prescription frequency rather than from a
    doctor hand-entering times. Deliberately failure-tolerant: a bad or missing medication
    entry is skipped and logged, never raised, because post-visit note submission must
    succeed even when reminder scheduling cannot. When the LLM failed, `medications` is
    empty and this is a no-op.
    """
    medications = summary.get("medications") or []
    if not medications:
        return 0

    start = start or date.today()
    created = 0
    for med in medications:
        try:
            name = str(med["name"]).strip()
            frequency = int(med.get("frequency_per_day", 1))
            duration = int(med.get("duration_days", 1))
            if not name or frequency <= 0 or duration <= 0:
                logger.warning(f"Skipping malformed medication entry: {med}")
                continue

            times = default_reminder_times(frequency)
            if not times:
                continue

            db.add(models.MedicationReminder(
                appointment_id=appointment_id,
                medication_name=name if not med.get("dose") else f"{name} ({med['dose']})",
                frequency_per_day=frequency,
                reminder_times=",".join(times),
                start_date=start,
                end_date=start + timedelta(days=duration - 1),
            ))
            created += 1
        except (KeyError, TypeError, ValueError) as e:
            logger.warning(f"Skipping unusable medication entry {med}: {e}")

    if created:
        db.commit()
        logger.info(f"Scheduled {created} medication reminder(s) for appointment {appointment_id}")
    return created


def check_medication_reminders():
    db: Session = SessionLocal()
    try:
        now = datetime.now()
        current_hhmm = now.strftime("%H:%M")
        today = now.date()

        reminders = (
            db.query(models.MedicationReminder)
            .filter(
                models.MedicationReminder.is_active == True,  # noqa: E712
                models.MedicationReminder.start_date <= today,
                models.MedicationReminder.end_date >= today,
            )
            .all()
        )
        sent = 0
        for reminder in reminders:
            times = [t.strip() for t in reminder.reminder_times.split(",")]
            if current_hhmm not in times:
                continue
            appt = reminder.appointment
            if not appt or not appt.patient or not appt.patient.user:
                continue
            patient_user = appt.patient.user
            body = email_service.medication_reminder_body(
                patient_user.full_name, reminder.medication_name, current_hhmm
            )
            email_service.queue_and_send(
                db,
                to_email=patient_user.email,
                subject=f"Medication reminder: {reminder.medication_name}",
                body=body,
                notification_type="reminder",
                appointment_id=appt.id,
            )
            sent += 1
        if sent:
            logger.info(f"Sent {sent} medication reminder(s) at {current_hhmm}")
    except Exception as e:
        logger.error(f"check_medication_reminders failed: {e}")
    finally:
        db.close()


def retry_failed_emails():
    db: Session = SessionLocal()
    try:
        count = email_service.retry_failed_notifications(db)
        if count:
            logger.info(f"Retried {count} failed notification(s)")
    except Exception as e:
        logger.error(f"retry_failed_emails failed: {e}")
    finally:
        db.close()


scheduler = BackgroundScheduler()


def start_scheduler():
    scheduler.add_job(check_medication_reminders, "interval", minutes=1, id="med_reminders", replace_existing=True)
    scheduler.add_job(retry_failed_emails, "interval", minutes=5, id="email_retry", replace_existing=True)
    scheduler.start()
    logger.info("Background scheduler started")


def stop_scheduler():
    scheduler.shutdown(wait=False)
