"""
Email notifications via SMTP (works with Gmail App Passwords, SendGrid SMTP relay, Mailgun SMTP, etc.
Swap SMTP_HOST/PORT/USERNAME/PASSWORD in .env to point at whichever provider you use).

Reliability design:
  - Every send attempt is logged to NotificationLog first (status=pending), then updated to
    sent/failed. This gives a durable retry queue instead of a fire-and-forget call.
  - A background job (see scheduler.py) periodically retries rows with status=failed,
    up to a max attempt count, so a transient SMTP outage doesn't silently drop a booking
    confirmation.
"""
import logging
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

from sqlalchemy.orm import Session

from app.config import get_settings
from app import models

logger = logging.getLogger("email_service")
settings = get_settings()

MAX_ATTEMPTS = 5


def _send_smtp(to_email: str, subject: str, body: str) -> None:
    if not settings.SMTP_HOST or not settings.SMTP_USERNAME:
        raise RuntimeError("SMTP not configured (SMTP_HOST/SMTP_USERNAME missing in .env)")

    msg = MIMEMultipart()
    msg["From"] = f"{settings.SMTP_FROM_NAME} <{settings.SMTP_USERNAME}>"
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain"))

    with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=10) as server:
        server.starttls()
        server.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
        server.sendmail(settings.SMTP_USERNAME, to_email, msg.as_string())


def queue_and_send(
    db: Session,
    to_email: str,
    subject: str,
    body: str,
    notification_type: str,
    appointment_id: str | None = None,
) -> models.NotificationLog:
    """Creates a NotificationLog row and attempts to send immediately.
    On failure, leaves status=failed so the background retry job can pick it up."""
    log = models.NotificationLog(
        appointment_id=appointment_id,
        recipient_email=to_email,
        notification_type=notification_type,
        subject=subject,
        body=body,
        status=models.NotificationStatus.pending,
        attempts=0,
    )
    db.add(log)
    db.commit()
    db.refresh(log)

    attempt_send(db, log)
    return log


def attempt_send(db: Session, log: models.NotificationLog) -> None:
    log.attempts += 1
    try:
        _send_smtp(log.recipient_email, log.subject, log.body)
        log.status = models.NotificationStatus.sent
        log.last_error = None
        from datetime import datetime
        log.sent_at = datetime.utcnow()
        logger.info(f"Email sent: {log.notification_type} -> {log.recipient_email}")
    except Exception as e:
        log.status = models.NotificationStatus.failed
        log.last_error = str(e)
        logger.error(f"Email failed ({log.attempts}/{MAX_ATTEMPTS}): {log.notification_type} -> {log.recipient_email}: {e}")
    db.commit()


def retry_failed_notifications(db: Session) -> int:
    """Called by the background scheduler. Retries failed notifications under the attempt cap."""
    failed = (
        db.query(models.NotificationLog)
        .filter(
            models.NotificationLog.status == models.NotificationStatus.failed,
            models.NotificationLog.attempts < MAX_ATTEMPTS,
        )
        .all()
    )
    for log in failed:
        attempt_send(db, log)
    return len(failed)


# ---- Templated helpers used by routers ----

def booking_confirmation_body(patient_name, doctor_name, appt_date, start_time):
    return (
        f"Hi {patient_name},\n\n"
        f"Your appointment with Dr. {doctor_name} is confirmed for {appt_date} at {start_time}.\n\n"
        f"You'll receive a reminder before your visit. If you need to cancel or reschedule, "
        f"please do so from your patient portal.\n\n"
        f"— {settings.SMTP_FROM_NAME}"
    )


def cancellation_body(patient_name, doctor_name, appt_date, start_time, reason=None):
    reason_line = f"\nReason: {reason}\n" if reason else ""
    return (
        f"Hi {patient_name},\n\n"
        f"Your appointment with Dr. {doctor_name} on {appt_date} at {start_time} has been cancelled."
        f"{reason_line}\n"
        f"Please book a new slot from your patient portal at your convenience.\n\n"
        f"— {settings.SMTP_FROM_NAME}"
    )


def reschedule_body(patient_name, doctor_name, old_date, old_time, new_date, new_time):
    return (
        f"Hi {patient_name},\n\n"
        f"Your appointment with Dr. {doctor_name} has been rescheduled.\n\n"
        f"Was:  {old_date} at {old_time}\n"
        f"Now:  {new_date} at {new_time}\n\n"
        f"Your calendar event has been updated to match. No action is needed from you.\n\n"
        f"— Clinic"
    )


def leave_notice_body(patient_name, doctor_name, appt_date):
    return (
        f"Hi {patient_name},\n\n"
        f"Dr. {doctor_name} has marked {appt_date} as unavailable, so your appointment on that "
        f"date has been cancelled. We're sorry for the inconvenience — please rebook a new slot "
        f"from your patient portal.\n\n"
        f"— {settings.SMTP_FROM_NAME}"
    )


def medication_reminder_body(patient_name, medication_name, dose_time):
    return (
        f"Hi {patient_name},\n\n"
        f"Reminder: it's time to take your medication — {medication_name} ({dose_time}).\n\n"
        f"— {settings.SMTP_FROM_NAME}"
    )
