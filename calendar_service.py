"""
Google Calendar integration via OAuth2.

Flow:
  1. User (patient or doctor) hits GET /calendar/authorize -> redirected to Google consent screen.
  2. Google redirects back to GOOGLE_REDIRECT_URI with a `code`.
  3. We exchange the code for access+refresh tokens, store the refresh token in
     GoogleCalendarToken (keyed by user_id).
  4. On booking/reschedule/cancel, we use the stored refresh token to mint a fresh access
     token and create/update/delete a calendar event.

Failure handling: if a user hasn't connected their calendar, or the API call fails, we log
the error and continue — calendar sync is a nice-to-have layered on top of the booking flow,
never a blocker for it (mirrors the LLM failure-handling approach).
"""
import logging
from datetime import datetime, timedelta, date, time as time_type
from typing import Optional

from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from sqlalchemy.orm import Session

from app.config import get_settings
from app import models

logger = logging.getLogger("calendar_service")
settings = get_settings()

SCOPES = ["https://www.googleapis.com/auth/calendar.events"]


def _client_config():
    return {
        "web": {
            "client_id": settings.GOOGLE_CLIENT_ID,
            "client_secret": settings.GOOGLE_CLIENT_SECRET,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": [settings.GOOGLE_REDIRECT_URI],
        }
    }


def get_authorization_url(state: str) -> str:
    flow = Flow.from_client_config(_client_config(), scopes=SCOPES, redirect_uri=settings.GOOGLE_REDIRECT_URI)
    auth_url, _ = flow.authorization_url(
        access_type="offline", include_granted_scopes="true", prompt="consent", state=state
    )
    return auth_url


def exchange_code_for_tokens(code: str) -> Credentials:
    flow = Flow.from_client_config(_client_config(), scopes=SCOPES, redirect_uri=settings.GOOGLE_REDIRECT_URI)
    flow.fetch_token(code=code)
    return flow.credentials


def save_tokens(db: Session, user_id: str, creds: Credentials) -> None:
    existing = db.query(models.GoogleCalendarToken).filter_by(user_id=user_id).first()
    if existing:
        existing.refresh_token = creds.refresh_token or existing.refresh_token
        existing.access_token = creds.token
        existing.token_expiry = creds.expiry
    else:
        existing = models.GoogleCalendarToken(
            user_id=user_id,
            refresh_token=creds.refresh_token,
            access_token=creds.token,
            token_expiry=creds.expiry,
        )
        db.add(existing)
    db.commit()


def _get_credentials_for_user(db: Session, user_id: str) -> Optional[Credentials]:
    token_row = db.query(models.GoogleCalendarToken).filter_by(user_id=user_id).first()
    if not token_row:
        return None
    return Credentials(
        token=token_row.access_token,
        refresh_token=token_row.refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=settings.GOOGLE_CLIENT_ID,
        client_secret=settings.GOOGLE_CLIENT_SECRET,
        scopes=SCOPES,
    )


def _build_event_body(summary: str, description: str, appt_date: date, start: time_type, end: time_type):
    start_dt = datetime.combine(appt_date, start)
    end_dt = datetime.combine(appt_date, end)
    return {
        "summary": summary,
        "description": description,
        "start": {"dateTime": start_dt.isoformat(), "timeZone": "Asia/Kolkata"},
        "end": {"dateTime": end_dt.isoformat(), "timeZone": "Asia/Kolkata"},
        "reminders": {"useDefault": True},
    }


def create_event(db: Session, user_id: str, summary: str, description: str,
                  appt_date: date, start: time_type, end: time_type) -> Optional[str]:
    creds = _get_credentials_for_user(db, user_id)
    if not creds:
        logger.info(f"No Google Calendar connection for user {user_id}; skipping event creation")
        return None
    try:
        service = build("calendar", "v3", credentials=creds)
        event = _build_event_body(summary, description, appt_date, start, end)
        created = service.events().insert(calendarId="primary", body=event).execute()
        return created.get("id")
    except HttpError as e:
        logger.error(f"Google Calendar create_event failed for user {user_id}: {e}")
        return None


def update_event(db: Session, user_id: str, event_id: str, summary: str, description: str,
                  appt_date: date, start: time_type, end: time_type) -> bool:
    creds = _get_credentials_for_user(db, user_id)
    if not creds or not event_id:
        return False
    try:
        service = build("calendar", "v3", credentials=creds)
        event = _build_event_body(summary, description, appt_date, start, end)
        service.events().update(calendarId="primary", eventId=event_id, body=event).execute()
        return True
    except HttpError as e:
        logger.error(f"Google Calendar update_event failed for user {user_id}: {e}")
        return False


def delete_event(db: Session, user_id: str, event_id: str) -> bool:
    creds = _get_credentials_for_user(db, user_id)
    if not creds or not event_id:
        return False
    try:
        service = build("calendar", "v3", credentials=creds)
        service.events().delete(calendarId="primary", eventId=event_id).execute()
        return True
    except HttpError as e:
        logger.error(f"Google Calendar delete_event failed for user {user_id}: {e}")
        return False
