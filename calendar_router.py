from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app import models, auth
from app.services import calendar_service

router = APIRouter(prefix="/calendar", tags=["calendar"])


@router.get("/authorize")
def authorize(current_user: models.User = Depends(auth.get_current_user)):
    """Frontend redirects the browser here (with the user's JWT already established via
    session/localStorage) to kick off Google's consent flow. We pass the user_id as `state`
    so the callback knows whose tokens to save."""
    url = calendar_service.get_authorization_url(state=current_user.id)
    return RedirectResponse(url)


@router.get("/oauth2callback")
def oauth2callback(code: str, state: str, db: Session = Depends(get_db)):
    """Google redirects here after consent. `state` carries the user_id we passed in."""
    try:
        creds = calendar_service.exchange_code_for_tokens(code)
    except Exception as e:
        raise HTTPException(400, f"Failed to exchange authorization code: {e}")
    calendar_service.save_tokens(db, user_id=state, creds=creds)
    return {"message": "Google Calendar connected successfully. You can close this tab."}


@router.get("/status")
def status(current_user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    token = db.query(models.GoogleCalendarToken).filter_by(user_id=current_user.id).first()
    return {"connected": token is not None}
