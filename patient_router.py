from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.database import get_db
from app import models, schemas, auth
from app.routers.admin_router import _to_doctor_out

router = APIRouter(prefix="/patient", tags=["patient"])

require_patient = auth.require_role(models.Role.patient)


@router.get("/doctors", response_model=List[schemas.DoctorOut])
def search_doctors(specialization: Optional[str] = None, db: Session = Depends(get_db)):
    """Public-ish search (still requires a logged-in user, any role) by specialization."""
    q = db.query(models.Doctor)
    if specialization:
        q = q.filter(models.Doctor.specialization.ilike(f"%{specialization}%"))
    return [_to_doctor_out(d) for d in q.all()]


@router.get("/appointments", response_model=List[schemas.AppointmentOut])
def my_appointments(
    status: Optional[models.AppointmentStatus] = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_patient),
):
    patient = db.query(models.Patient).filter_by(user_id=current_user.id).first()
    q = db.query(models.Appointment).filter_by(patient_id=patient.id)
    if status:
        q = q.filter_by(status=status)
    return q.order_by(models.Appointment.appointment_date, models.Appointment.start_time).all()
