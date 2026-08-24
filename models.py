import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    Column, String, Integer, Boolean, DateTime, Date, Time, Text,
    ForeignKey, Enum as SAEnum, UniqueConstraint, Float
)
from sqlalchemy.orm import relationship

from app.database import Base


def gen_uuid():
    return str(uuid.uuid4())


class Role(str, enum.Enum):
    admin = "admin"
    doctor = "doctor"
    patient = "patient"


class AppointmentStatus(str, enum.Enum):
    held = "held"              # slot temporarily reserved during booking flow
    confirmed = "confirmed"
    cancelled = "cancelled"
    completed = "completed"
    cancelled_by_leave = "cancelled_by_leave"


class UrgencyLevel(str, enum.Enum):
    low = "Low"
    medium = "Medium"
    high = "High"


class NotificationStatus(str, enum.Enum):
    pending = "pending"
    sent = "sent"
    failed = "failed"


class User(Base):
    """Base account for all roles. Role-specific profile lives in Doctor/Patient tables."""
    __tablename__ = "users"

    id = Column(String, primary_key=True, default=gen_uuid)
    email = Column(String, unique=True, index=True, nullable=False)
    hashed_password = Column(String, nullable=False)
    full_name = Column(String, nullable=False)
    role = Column(SAEnum(Role), nullable=False)
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    doctor_profile = relationship("Doctor", back_populates="user", uselist=False, cascade="all, delete-orphan")
    patient_profile = relationship("Patient", back_populates="user", uselist=False, cascade="all, delete-orphan")


class Doctor(Base):
    __tablename__ = "doctors"

    id = Column(String, primary_key=True, default=gen_uuid)
    user_id = Column(String, ForeignKey("users.id"), unique=True, nullable=False)
    specialization = Column(String, nullable=False, index=True)
    working_hours_start = Column(Time, nullable=False)   # e.g. 09:00
    working_hours_end = Column(Time, nullable=False)     # e.g. 17:00
    slot_duration_minutes = Column(Integer, nullable=False, default=30)
    bio = Column(Text, nullable=True)

    user = relationship("User", back_populates="doctor_profile")
    leaves = relationship("DoctorLeave", back_populates="doctor", cascade="all, delete-orphan")
    appointments = relationship("Appointment", back_populates="doctor")


class Patient(Base):
    __tablename__ = "patients"

    id = Column(String, primary_key=True, default=gen_uuid)
    user_id = Column(String, ForeignKey("users.id"), unique=True, nullable=False)
    phone = Column(String, nullable=True)
    date_of_birth = Column(Date, nullable=True)

    user = relationship("User", back_populates="patient_profile")
    appointments = relationship("Appointment", back_populates="patient")


class DoctorLeave(Base):
    __tablename__ = "doctor_leaves"

    id = Column(String, primary_key=True, default=gen_uuid)
    doctor_id = Column(String, ForeignKey("doctors.id"), nullable=False)
    leave_date = Column(Date, nullable=False, index=True)
    reason = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    doctor = relationship("Doctor", back_populates="leaves")

    __table_args__ = (UniqueConstraint("doctor_id", "leave_date", name="uq_doctor_leave_date"),)


class Appointment(Base):
    __tablename__ = "appointments"

    id = Column(String, primary_key=True, default=gen_uuid)
    doctor_id = Column(String, ForeignKey("doctors.id"), nullable=False)
    patient_id = Column(String, ForeignKey("patients.id"), nullable=False)

    appointment_date = Column(Date, nullable=False, index=True)
    start_time = Column(Time, nullable=False)
    end_time = Column(Time, nullable=False)

    status = Column(SAEnum(AppointmentStatus), nullable=False, default=AppointmentStatus.held)
    held_until = Column(DateTime, nullable=True)  # slot-hold expiry (see slot hold mechanism in README)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Pre-visit
    symptom_text = Column(Text, nullable=True)
    pre_visit_summary = Column(Text, nullable=True)      # LLM output (JSON string)
    urgency_level = Column(SAEnum(UrgencyLevel), nullable=True)

    # Post-visit
    doctor_notes = Column(Text, nullable=True)
    prescription = Column(Text, nullable=True)             # free text, structured in README example
    post_visit_summary = Column(Text, nullable=True)       # LLM output, patient-friendly

    # Calendar integration
    google_event_id_patient = Column(String, nullable=True)
    google_event_id_doctor = Column(String, nullable=True)

    doctor = relationship("Doctor", back_populates="appointments")
    patient = relationship("Patient", back_populates="appointments")
    reminders = relationship("MedicationReminder", back_populates="appointment", cascade="all, delete-orphan")
    notifications = relationship("NotificationLog", back_populates="appointment", cascade="all, delete-orphan")

    # THE double-booking guard: no two CONFIRMED/HELD rows can share doctor+date+start_time.
    # Combined with row-level locking in the booking service (SELECT ... FOR UPDATE) to
    # handle simultaneous requests safely. See README "Double-booking prevention".
    __table_args__ = (
        UniqueConstraint("doctor_id", "appointment_date", "start_time", name="uq_doctor_slot"),
    )


class MedicationReminder(Base):
    __tablename__ = "medication_reminders"

    id = Column(String, primary_key=True, default=gen_uuid)
    appointment_id = Column(String, ForeignKey("appointments.id"), nullable=False)
    medication_name = Column(String, nullable=False)
    frequency_per_day = Column(Integer, nullable=False, default=1)
    reminder_times = Column(String, nullable=False)   # comma-separated "HH:MM,HH:MM"
    start_date = Column(Date, nullable=False)
    end_date = Column(Date, nullable=False)
    is_active = Column(Boolean, default=True)

    appointment = relationship("Appointment", back_populates="reminders")


class NotificationLog(Base):
    """Audit trail + retry queue for emails. Background job retries 'failed' rows."""
    __tablename__ = "notification_logs"

    id = Column(String, primary_key=True, default=gen_uuid)
    appointment_id = Column(String, ForeignKey("appointments.id"), nullable=True)
    recipient_email = Column(String, nullable=False)
    notification_type = Column(String, nullable=False)  # booking_confirmation, reminder, cancellation, leave_notice
    subject = Column(String, nullable=False)
    body = Column(Text, nullable=False)
    status = Column(SAEnum(NotificationStatus), default=NotificationStatus.pending)
    attempts = Column(Integer, default=0)
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    sent_at = Column(DateTime, nullable=True)

    appointment = relationship("Appointment", back_populates="notifications")


class GoogleCalendarToken(Base):
    """Stores OAuth2 refresh tokens per user so calendar events can be created/updated server-side."""
    __tablename__ = "google_calendar_tokens"

    id = Column(String, primary_key=True, default=gen_uuid)
    user_id = Column(String, ForeignKey("users.id"), unique=True, nullable=False)
    refresh_token = Column(Text, nullable=False)
    access_token = Column(Text, nullable=True)
    token_expiry = Column(DateTime, nullable=True)
