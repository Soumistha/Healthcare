"""
Core booking logic.

Double-booking prevention strategy (see design write-up for full reasoning):
  1. DB-level guard: UniqueConstraint(doctor_id, appointment_date, start_time) on Appointment.
     Even if two requests race past application checks, the second INSERT/COMMIT fails at
     the database layer — this is the actual source of truth, not a "best effort" check.
  2. Application-level slot hold: when a patient selects a slot, we create a row with
     status=HELD and held_until = now + 5 minutes. This reserves the slot while they fill
     the symptom form. A second patient requesting the same slot within that window is
     rejected immediately (clear UX) rather than discovering a DB conflict after filling
     the whole form.
  3. Expired holds are treated as available: any HELD row past its held_until is ignored
     by the availability query and can be overwritten by a new hold (cleanup happens lazily
     on next query, no separate cron needed).
  4. Row-level locking: the hold-creation transaction uses `with_for_update()` on any
     existing row for that slot to serialize concurrent attempts safely under Postgres/
     MySQL (SQLite ignores FOR UPDATE but the UniqueConstraint still catches it).
"""
from datetime import datetime, timedelta, date as date_type, time as time_type
from typing import List

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import get_db
from app import models, schemas, auth
from app.services import llm_service, email_service, calendar_service, scheduler

router = APIRouter(prefix="/appointments", tags=["appointments"])

HOLD_MINUTES = 5


def _slot_times(doctor: models.Doctor):
    """Generate all slot start/end times for a doctor's working day."""
    slots = []
    cur = datetime.combine(date_type.today(), doctor.working_hours_start)
    end = datetime.combine(date_type.today(), doctor.working_hours_end)
    delta = timedelta(minutes=doctor.slot_duration_minutes)
    while cur + delta <= end:
        slots.append((cur.time(), (cur + delta).time()))
        cur += delta
    return slots


@router.get("/available-slots", response_model=List[schemas.AvailableSlot])
def available_slots(doctor_id: str, for_date: date_type, db: Session = Depends(get_db)):
    doctor = db.query(models.Doctor).filter_by(id=doctor_id).first()
    if not doctor:
        raise HTTPException(404, "Doctor not found")

    on_leave = db.query(models.DoctorLeave).filter_by(doctor_id=doctor_id, leave_date=for_date).first()
    if on_leave:
        return []

    now = datetime.utcnow()
    # Active bookings = confirmed, or held and not yet expired
    taken = (
        db.query(models.Appointment.start_time)
        .filter(
            models.Appointment.doctor_id == doctor_id,
            models.Appointment.appointment_date == for_date,
            (
                (models.Appointment.status == models.AppointmentStatus.confirmed)
                | (
                    (models.Appointment.status == models.AppointmentStatus.held)
                    & (models.Appointment.held_until > now)
                )
            ),
        )
        .all()
    )
    taken_times = {t[0] for t in taken}

    result = []
    for start, end in _slot_times(doctor):
        if start not in taken_times:
            result.append(schemas.AvailableSlot(date=for_date, start_time=start, end_time=end))
    return result


@router.post("/hold", response_model=schemas.AppointmentOut)
def hold_slot(
    data: schemas.AppointmentHoldRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.require_role(models.Role.patient)),
):
    doctor = db.query(models.Doctor).filter_by(id=data.doctor_id).first()
    if not doctor:
        raise HTTPException(404, "Doctor not found")

    on_leave = db.query(models.DoctorLeave).filter_by(
        doctor_id=data.doctor_id, leave_date=data.appointment_date
    ).first()
    if on_leave:
        raise HTTPException(400, "Doctor is on leave for this date")

    slot_map = dict(_slot_times(doctor))
    if data.start_time not in slot_map:
        raise HTTPException(400, "Invalid slot time for this doctor")
    end_time = slot_map[data.start_time]

    patient = db.query(models.Patient).filter_by(user_id=current_user.id).first()

    now = datetime.utcnow()

    # Clean up / check for conflicting active row (confirmed, or held-and-not-expired)
    existing = (
        db.query(models.Appointment)
        .filter(
            models.Appointment.doctor_id == data.doctor_id,
            models.Appointment.appointment_date == data.appointment_date,
            models.Appointment.start_time == data.start_time,
        )
        .with_for_update()
        .first()
    )

    if existing:
        is_active = existing.status == models.AppointmentStatus.confirmed or (
            existing.status == models.AppointmentStatus.held and existing.held_until and existing.held_until > now
        )
        if is_active:
            raise HTTPException(409, "This slot was just taken. Please pick another.")
        # Expired hold -> reuse this row instead of inserting a duplicate
        existing.patient_id = patient.id
        existing.status = models.AppointmentStatus.held
        existing.held_until = now + timedelta(minutes=HOLD_MINUTES)
        db.commit()
        db.refresh(existing)
        return existing

    appointment = models.Appointment(
        doctor_id=data.doctor_id,
        patient_id=patient.id,
        appointment_date=data.appointment_date,
        start_time=data.start_time,
        end_time=end_time,
        status=models.AppointmentStatus.held,
        held_until=now + timedelta(minutes=HOLD_MINUTES),
    )
    db.add(appointment)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        # The DB-level UniqueConstraint is the final backstop against race conditions.
        raise HTTPException(409, "This slot was just taken. Please pick another.")
    db.refresh(appointment)
    return appointment


@router.post("/confirm", response_model=schemas.AppointmentOut)
def confirm_appointment(
    data: schemas.AppointmentConfirmRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.require_role(models.Role.patient)),
):
    patient = db.query(models.Patient).filter_by(user_id=current_user.id).first()
    appt = db.query(models.Appointment).filter_by(id=data.appointment_id, patient_id=patient.id).first()
    if not appt:
        raise HTTPException(404, "Appointment hold not found")
    if appt.status != models.AppointmentStatus.held:
        raise HTTPException(400, f"Appointment is not in a holdable state (status={appt.status.value})")
    if appt.held_until and appt.held_until < datetime.utcnow():
        raise HTTPException(410, "Hold expired. Please select the slot again.")

    # LLM pre-visit summary — failure-safe, never blocks booking confirmation
    summary = llm_service.generate_pre_visit_summary(data.symptom_text)

    appt.symptom_text = data.symptom_text
    appt.pre_visit_summary = str(summary)
    urgency_raw = summary.get("urgency_level", "Medium")
    try:
        appt.urgency_level = models.UrgencyLevel(urgency_raw)
    except ValueError:
        appt.urgency_level = models.UrgencyLevel.medium
    appt.status = models.AppointmentStatus.confirmed
    appt.held_until = None
    db.commit()
    db.refresh(appt)

    # Email confirmations (failure-safe: logged + retried by background job, never raises)
    doctor_user = appt.doctor.user
    patient_user = appt.patient.user
    email_service.queue_and_send(
        db, patient_user.email,
        "Appointment Confirmed",
        email_service.booking_confirmation_body(patient_user.full_name, doctor_user.full_name, appt.appointment_date, appt.start_time),
        "booking_confirmation", appt.id,
    )
    email_service.queue_and_send(
        db, doctor_user.email,
        "New Appointment Booked",
        f"Dr. {doctor_user.full_name}, you have a new appointment with {patient_user.full_name} "
        f"on {appt.appointment_date} at {appt.start_time}. Urgency: {appt.urgency_level.value if appt.urgency_level else 'N/A'}.",
        "booking_confirmation", appt.id,
    )

    # Google Calendar (failure-safe: returns None silently if not connected/fails)
    desc = f"Appointment with {'Dr. ' + doctor_user.full_name if False else ''}"
    appt.google_event_id_patient = calendar_service.create_event(
        db, patient_user.id, f"Appointment with Dr. {doctor_user.full_name}",
        f"Clinic appointment. Urgency: {appt.urgency_level.value if appt.urgency_level else 'N/A'}",
        appt.appointment_date, appt.start_time, appt.end_time,
    )
    appt.google_event_id_doctor = calendar_service.create_event(
        db, doctor_user.id, f"Appointment with {patient_user.full_name}",
        f"Patient appointment. Urgency: {appt.urgency_level.value if appt.urgency_level else 'N/A'}",
        appt.appointment_date, appt.start_time, appt.end_time,
    )
    db.commit()
    db.refresh(appt)
    return appt


@router.post("/cancel", response_model=schemas.AppointmentOut)
def cancel_appointment(
    data: schemas.CancelRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    appt = db.query(models.Appointment).filter_by(id=data.appointment_id).first()
    if not appt:
        raise HTTPException(404, "Appointment not found")

    # Only the patient who booked it, or the doctor, or an admin can cancel
    is_owner_patient = current_user.role == models.Role.patient and appt.patient.user_id == current_user.id
    is_owner_doctor = current_user.role == models.Role.doctor and appt.doctor.user_id == current_user.id
    if not (is_owner_patient or is_owner_doctor or current_user.role == models.Role.admin):
        raise HTTPException(403, "Not authorized to cancel this appointment")

    appt.status = models.AppointmentStatus.cancelled
    db.commit()

    patient_user = appt.patient.user
    doctor_user = appt.doctor.user
    email_service.queue_and_send(
        db, patient_user.email, "Appointment Cancelled",
        email_service.cancellation_body(patient_user.full_name, doctor_user.full_name, appt.appointment_date, appt.start_time, data.reason),
        "cancellation", appt.id,
    )

    if appt.google_event_id_patient:
        calendar_service.delete_event(db, patient_user.id, appt.google_event_id_patient)
    if appt.google_event_id_doctor:
        calendar_service.delete_event(db, doctor_user.id, appt.google_event_id_doctor)

    db.refresh(appt)
    return appt


@router.post("/reschedule", response_model=schemas.AppointmentOut)
def reschedule_appointment(
    data: schemas.RescheduleRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    """Move a confirmed appointment to a new slot.

    Reuses the same conflict discipline as /hold: row lock on the target slot, plus the
    uq_doctor_slot UniqueConstraint as the final backstop against races. Because we move the
    existing row rather than cancel-and-rebook, the old slot is freed atomically by the same
    UPDATE that claims the new one — there is no window where the patient holds two slots or
    none. Calendar events are updated in place (not deleted and recreated) so the invitee
    keeps the same event and existing reminders on it survive.
    """
    appt = db.query(models.Appointment).filter_by(id=data.appointment_id).first()
    if not appt:
        raise HTTPException(404, "Appointment not found")

    is_owner_patient = current_user.role == models.Role.patient and appt.patient.user_id == current_user.id
    is_owner_doctor = current_user.role == models.Role.doctor and appt.doctor.user_id == current_user.id
    if not (is_owner_patient or is_owner_doctor or current_user.role == models.Role.admin):
        raise HTTPException(403, "Not authorized to reschedule this appointment")

    if appt.status != models.AppointmentStatus.confirmed:
        raise HTTPException(400, f"Only confirmed appointments can be rescheduled (status={appt.status.value})")

    old_date, old_start = appt.appointment_date, appt.start_time
    if (data.new_appointment_date, data.new_start_time) == (old_date, old_start):
        raise HTTPException(400, "New slot is the same as the current slot")

    doctor = appt.doctor
    if db.query(models.DoctorLeave).filter_by(
        doctor_id=doctor.id, leave_date=data.new_appointment_date
    ).first():
        raise HTTPException(400, "Doctor is on leave for the requested date")

    slot_map = dict(_slot_times(doctor))
    if data.new_start_time not in slot_map:
        raise HTTPException(400, "Invalid slot time for this doctor")
    new_end = slot_map[data.new_start_time]

    now = datetime.utcnow()
    occupant = (
        db.query(models.Appointment)
        .filter(
            models.Appointment.doctor_id == doctor.id,
            models.Appointment.appointment_date == data.new_appointment_date,
            models.Appointment.start_time == data.new_start_time,
            models.Appointment.id != appt.id,
        )
        .with_for_update()
        .first()
    )
    if occupant:
        is_active = occupant.status == models.AppointmentStatus.confirmed or (
            occupant.status == models.AppointmentStatus.held
            and occupant.held_until
            and occupant.held_until > now
        )
        if is_active:
            raise HTTPException(409, "That slot is no longer available. Please pick another.")
        # Dead row (expired hold / cancelled). Clear it so the unique constraint lets us move in.
        db.delete(occupant)
        db.flush()

    appt.appointment_date = data.new_appointment_date
    appt.start_time = data.new_start_time
    appt.end_time = new_end
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "That slot is no longer available. Please pick another.")
    db.refresh(appt)

    patient_user = appt.patient.user
    doctor_user = doctor.user
    for recipient, name in ((patient_user, patient_user.full_name), (doctor_user, doctor_user.full_name)):
        email_service.queue_and_send(
            db, recipient.email, "Appointment Rescheduled",
            email_service.reschedule_body(
                name, doctor_user.full_name, old_date, old_start,
                appt.appointment_date, appt.start_time,
            ),
            "reschedule", appt.id,
        )

    # Update in place; failure-safe (returns False if unconnected or the API errors).
    urgency = appt.urgency_level.value if appt.urgency_level else "N/A"
    if appt.google_event_id_patient:
        calendar_service.update_event(
            db, patient_user.id, appt.google_event_id_patient,
            f"Appointment with Dr. {doctor_user.full_name}",
            f"Clinic appointment. Urgency: {urgency}",
            appt.appointment_date, appt.start_time, appt.end_time,
        )
    if appt.google_event_id_doctor:
        calendar_service.update_event(
            db, doctor_user.id, appt.google_event_id_doctor,
            f"Appointment with {patient_user.full_name}",
            f"Patient appointment. Urgency: {urgency}",
            appt.appointment_date, appt.start_time, appt.end_time,
        )

    db.refresh(appt)
    return appt


@router.post("/{appointment_id}/post-visit", response_model=schemas.AppointmentOut)
def submit_post_visit(
    appointment_id: str,
    data: schemas.PostVisitRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.require_role(models.Role.doctor)),
):
    doctor = db.query(models.Doctor).filter_by(user_id=current_user.id).first()
    appt = db.query(models.Appointment).filter_by(id=appointment_id, doctor_id=doctor.id).first()
    if not appt:
        raise HTTPException(404, "Appointment not found")

    summary = llm_service.generate_post_visit_summary(data.doctor_notes, data.prescription)

    appt.doctor_notes = data.doctor_notes
    appt.prescription = data.prescription
    appt.post_visit_summary = str(summary)
    appt.status = models.AppointmentStatus.completed
    db.commit()
    db.refresh(appt)

    # Medication reminders derive from the prescription's frequency, via the structured
    # `medications` field of the summary. Failure-safe: if the LLM fell back, this is a
    # no-op and the doctor can still add reminders manually via the doctor portal.
    scheduler.schedule_reminders_from_summary(db, appt.id, summary)

    patient_user = appt.patient.user
    email_service.queue_and_send(
        db, patient_user.email, "Your Visit Summary",
        f"Hi {patient_user.full_name},\n\nHere is your visit summary:\n\n{summary.get('summary', '')}\n\n"
        f"Medication schedule: {summary.get('medication_schedule', [])}\n"
        f"Follow-up: {summary.get('follow_up_steps', [])}\n\n— Clinic",
        "post_visit_summary", appt.id,
    )
    return appt


def cancel_appointments_for_leave(db: Session, doctor_id: str, leave_date: date_type):
    """Called from admin_router when a doctor is marked on leave. Cancels all confirmed
    appointments on that date and notifies affected patients + removes their calendar events."""
    affected = (
        db.query(models.Appointment)
        .filter(
            models.Appointment.doctor_id == doctor_id,
            models.Appointment.appointment_date == leave_date,
            models.Appointment.status == models.AppointmentStatus.confirmed,
        )
        .all()
    )
    for appt in affected:
        appt.status = models.AppointmentStatus.cancelled_by_leave
        db.commit()

        patient_user = appt.patient.user
        doctor_user = appt.doctor.user
        email_service.queue_and_send(
            db, patient_user.email, "Appointment Cancelled — Doctor Unavailable",
            email_service.leave_notice_body(patient_user.full_name, doctor_user.full_name, leave_date),
            "leave_notice", appt.id,
        )
        if appt.google_event_id_patient:
            calendar_service.delete_event(db, patient_user.id, appt.google_event_id_patient)
        if appt.google_event_id_doctor:
            calendar_service.delete_event(db, doctor_user.id, appt.google_event_id_doctor)
