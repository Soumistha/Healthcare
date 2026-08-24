from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.database import get_db
from app import models, schemas, auth

router = APIRouter(prefix="/doctor", tags=["doctor"])

require_doctor = auth.require_role(models.Role.doctor)


@router.get("/appointments", response_model=List[schemas.AppointmentOut])
def my_appointments(
    status: Optional[models.AppointmentStatus] = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_doctor),
):
    doctor = db.query(models.Doctor).filter_by(user_id=current_user.id).first()
    q = db.query(models.Appointment).filter_by(doctor_id=doctor.id)
    if status:
        q = q.filter_by(status=status)
    return q.order_by(models.Appointment.appointment_date, models.Appointment.start_time).all()


@router.get("/leaves", response_model=List[schemas.DoctorLeaveOut])
def my_leaves(db: Session = Depends(get_db), current_user: models.User = Depends(require_doctor)):
    doctor = db.query(models.Doctor).filter_by(user_id=current_user.id).first()
    return doctor.leaves


@router.post("/appointments/{appointment_id}/reminders")
def create_medication_reminder(
    appointment_id: str,
    medication_name: str,
    frequency_per_day: int,
    reminder_times: str,
    start_date: str,
    end_date: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_doctor),
):
    """reminder_times: comma-separated HH:MM strings, e.g. '09:00,14:00,21:00'
    start_date/end_date: ISO format YYYY-MM-DD"""
    from datetime import date as date_cls

    doctor = db.query(models.Doctor).filter_by(user_id=current_user.id).first()
    appt = db.query(models.Appointment).filter_by(id=appointment_id, doctor_id=doctor.id).first()
    if not appt:
        raise HTTPException(404, "Appointment not found")

    reminder = models.MedicationReminder(
        appointment_id=appointment_id,
        medication_name=medication_name,
        frequency_per_day=frequency_per_day,
        reminder_times=reminder_times,
        start_date=date_cls.fromisoformat(start_date),
        end_date=date_cls.fromisoformat(end_date),
    )
    db.add(reminder)
    db.commit()
    db.refresh(reminder)
    return {"id": reminder.id, "medication_name": reminder.medication_name, "reminder_times": reminder.reminder_times}
