from typing import List
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.database import get_db
from app import models, schemas, auth

router = APIRouter(prefix="/admin", tags=["admin"])

require_admin = auth.require_role(models.Role.admin)


@router.post("/doctors", response_model=schemas.DoctorOut)
def create_doctor(
    data: schemas.DoctorCreate,
    db: Session = Depends(get_db),
    _admin: models.User = Depends(require_admin),
):
    if db.query(models.User).filter_by(email=data.email).first():
        raise HTTPException(400, "Email already registered")
    user = models.User(
        email=data.email,
        hashed_password=auth.hash_password(data.password),
        full_name=data.full_name,
        role=models.Role.doctor,
    )
    db.add(user)
    db.flush()
    doctor = models.Doctor(
        user_id=user.id,
        specialization=data.specialization,
        working_hours_start=data.working_hours_start,
        working_hours_end=data.working_hours_end,
        slot_duration_minutes=data.slot_duration_minutes,
        bio=data.bio,
    )
    db.add(doctor)
    db.commit()
    db.refresh(doctor)
    return _to_doctor_out(doctor)


@router.get("/doctors", response_model=List[schemas.DoctorOut])
def list_doctors(db: Session = Depends(get_db), _admin: models.User = Depends(require_admin)):
    doctors = db.query(models.Doctor).all()
    return [_to_doctor_out(d) for d in doctors]


@router.put("/doctors/{doctor_id}", response_model=schemas.DoctorOut)
def update_doctor(
    doctor_id: str,
    specialization: str = None,
    slot_duration_minutes: int = None,
    db: Session = Depends(get_db),
    _admin: models.User = Depends(require_admin),
):
    doctor = db.query(models.Doctor).filter_by(id=doctor_id).first()
    if not doctor:
        raise HTTPException(404, "Doctor not found")
    if specialization:
        doctor.specialization = specialization
    if slot_duration_minutes:
        doctor.slot_duration_minutes = slot_duration_minutes
    db.commit()
    db.refresh(doctor)
    return _to_doctor_out(doctor)


@router.post("/doctors/{doctor_id}/leaves", response_model=schemas.DoctorLeaveOut)
def mark_doctor_leave(
    doctor_id: str,
    data: schemas.DoctorLeaveCreate,
    db: Session = Depends(get_db),
    _admin: models.User = Depends(require_admin),
):
    """Marks a doctor unavailable for a date. Any existing CONFIRMED appointments on that
    date are cancelled and affected patients are notified by email (and their calendar
    event, if connected, is deleted). See booking_router.cancel_appointments_for_leave."""
    doctor = db.query(models.Doctor).filter_by(id=doctor_id).first()
    if not doctor:
        raise HTTPException(404, "Doctor not found")

    existing = db.query(models.DoctorLeave).filter_by(doctor_id=doctor_id, leave_date=data.leave_date).first()
    if existing:
        raise HTTPException(400, "Leave already marked for this date")

    leave = models.DoctorLeave(doctor_id=doctor_id, leave_date=data.leave_date, reason=data.reason)
    db.add(leave)
    db.commit()
    db.refresh(leave)

    # Cancel affected appointments + notify (imported here to avoid circular import)
    from app.routers.booking_router import cancel_appointments_for_leave
    cancel_appointments_for_leave(db, doctor_id, data.leave_date)

    return leave


def _to_doctor_out(doctor: models.Doctor) -> schemas.DoctorOut:
    return schemas.DoctorOut(
        id=doctor.id,
        full_name=doctor.user.full_name,
        email=doctor.user.email,
        specialization=doctor.specialization,
        working_hours_start=doctor.working_hours_start,
        working_hours_end=doctor.working_hours_end,
        slot_duration_minutes=doctor.slot_duration_minutes,
        bio=doctor.bio,
    )
