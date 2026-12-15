import time

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel
from sqlalchemy.orm import Session

from auth import verify_password, create_access_token, hash_password
from database import get_db
from models import Agent

router = APIRouter(prefix="/auth", tags=["auth"])

# Forgot password (2026-12-15): a temporary password is emailed to the address on file. It works for 30 minutes
# ALONGSIDE the current password (kept in memory only), so nobody can lock a user out by asking for one.
# The first sign-in with it makes it the user's password. One request per user per 5 minutes; 40 per hour overall.
TEMP_TTL = 30 * 60
ASK_GAP = 5 * 60
_temp: dict = {}      # username -> (password_hash, expires_at)
_asked: dict = {}     # username -> last request time
_recent: list = []    # request times (global cap)


def _token_out(agent: Agent):
    return {
        "access_token": create_access_token(agent.id),
        "token_type": "bearer",
        "agent": {"id": agent.id, "name": agent.name, "role": agent.role, "username": agent.username},
    }


@router.post("/login")
def login(form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    agent = db.query(Agent).filter(Agent.username == form_data.username).first()
    ok = bool(agent) and verify_password(form_data.password, agent.password_hash)
    if agent and not ok:
        t = _temp.get(agent.username)
        if t and t[1] > time.time() and verify_password(form_data.password, t[0]):
            agent.password_hash = t[0]   # the temporary password is now the password
            db.commit()
            _temp.pop(agent.username, None)
            ok = True
    if not ok:
        raise HTTPException(status_code=401, detail="Invalid username or password")
    if not agent.active:
        raise HTTPException(status_code=403, detail="Account disabled")
    return _token_out(agent)


class ForgotIn(BaseModel):
    username: str


FORGOT_MSG = "If that username is on file, a temporary password was emailed to its address. It works for 30 minutes."


@router.post("/forgot")
def forgot(payload: ForgotIn, db: Session = Depends(get_db)):
    now = time.time()
    name = (payload.username or "").strip()[:80]
    _recent[:] = [t for t in _recent if now - t < 3600]
    if len(_recent) >= 40:
        raise HTTPException(status_code=429, detail="Too many requests. Try again later.")
    _recent.append(now)
    out = {"ok": True, "message": FORGOT_MSG}   # same answer whether or not the user exists
    if not name or now - _asked.get(name, 0) < ASK_GAP:
        return out
    _asked[name] = now
    agent = db.query(Agent).filter(Agent.username == name).first()
    if not agent or not agent.active or not agent.email:
        return out
    from routers.agents_router import _temp_password, _send_login_email  # same email as an admin's "Email login"
    pw = _temp_password()
    sent, _err = _send_login_email(agent, pw)
    if sent:
        _temp[agent.username] = (hash_password(pw), now + TEMP_TTL)
    return out
