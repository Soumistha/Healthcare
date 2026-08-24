from datetime import date, time, datetime
from typing import Optional, List
from pydantic import BaseModel, EmailStr, Field

from app.models import Role, AppointmentStatus, UrgencyLevel


# ---------- Auth ----------
class UserCreate(BaseModel):
    email: EmailStr
    password: str = Field(min_length=6)
    full_name: str
    role: Role


class UserOut(BaseModel):
    id: str
    email: EmailStr
    full_name: str
    role: Role

    class Config:
        from_attributes = True


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"
    role: Role
    user_id: str


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


# ---------- Doctor ----------
class DoctorCreate(BaseModel):
    email: EmailStr
    password: str = Field(min_length=6)
    full_name: str
    specialization: str
    working_hours_start: time
    working_hours_end: time
    slot_duration_minutes: int = 30
    bio: Optional[str] = None


class DoctorOut(BaseModel):
    id: str
    full_name: str
    email: EmailStr
    specialization: str
    working_hours_start: time
    working_hours_end: time
    slot_duration_minutes: int
    bio: Optional[str] = None

    class Config:
        from_attributes = True


class DoctorLeaveCreate(BaseModel):
    leave_date: date
    reason: Optional[str] = None


class DoctorLeaveOut(BaseModel):
    id: str
    leave_date: date
    reason: Optional[str] = None

    class Config:
        from_attributes = True


# ---------- Patient ----------
class PatientCreate(BaseModel):
    email: EmailStr
    password: str = Field(min_length=6)
    full_name: str
    phone: Optional[str] = None
    date_of_birth: Optional[date] = None


class PatientOut(BaseModel):
    id: str
    full_name: str
    email: EmailStr
    phone: Optional[str] = None

    class Config:
        from_attributes = True


# ---------- Appointments ----------
class AvailableSlot(BaseModel):
    date: date
    start_time: time
    end_time: time


class AppointmentHoldRequest(BaseModel):
    doctor_id: str
    appointment_date: date
    start_time: time


class AppointmentConfirmRequest(BaseModel):
    appointment_id: str
    symptom_text: str


class AppointmentOut(BaseModel):
    id: str
    doctor_id: str
    patient_id: str
    appointment_date: date
    start_time: time
    end_time: time
    status: AppointmentStatus
    symptom_text: Optional[str] = None
    pre_visit_summary: Optional[str] = None
    urgency_level: Optional[UrgencyLevel] = None
    doctor_notes: Optional[str] = None
    prescription: Optional[str] = None
    post_visit_summary: Optional[str] = None

    class Config:
        from_attributes = True


class PostVisitRequest(BaseModel):
    appointment_id: str
    doctor_notes: str
    prescription: str  # e.g. "Amoxicillin 500mg - 3x/day for 5 days; Paracetamol 650mg - 2x/day for 3 days"


class CancelRequest(BaseModel):
    appointment_id: str
    reason: Optional[str] = None


class RescheduleRequest(BaseModel):
    appointment_id: str
    new_appointment_date: date
    new_start_time: time
