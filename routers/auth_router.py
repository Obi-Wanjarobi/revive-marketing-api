import base64
import html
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
_temp: dict = {}      # username -> [(password_hash, expires_at), ...] newest last, up to 5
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
    agent = db.query(Agent).filter(Agent.username == (form_data.username or "").strip()).first()
    ok = bool(agent) and verify_password(form_data.password, agent.password_hash)
    if agent and not ok:
        typed = (form_data.password or "").strip()   # a copied password often carries a space
        # copying "Pulse-xxxx" by double-click often grabs only the part after the dash
        tries = [typed] if typed.startswith("Pulse-") else [typed, "Pulse-" + typed.lstrip("-")]
        live = [t for t in _temp.get(agent.username, []) if t[1] > time.time()]
        # any unexpired emailed password works, not just the newest (emails with one subject stack up in a thread)
        hit = next((t for t in reversed(live) if any(verify_password(x, t[0]) for x in tries if x)), None)
        if hit:
            agent.password_hash = hit[0]   # the temporary password is now the password
            db.commit()
            _temp.pop(agent.username, None)
            ok = True
        else:
            # no secrets here: only the shape of what arrived, to see why a sign-in missed
            print(f"[auth] miss temps={len(live)} len={len(typed)} prefix={typed.startswith('Pulse-')} "
                  f"spaces={typed != (form_data.password or '')} inner_space={' ' in typed}", flush=True)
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
    from routers import agents_router as ar
    if ar.send_email is None:
        return out
    pw = ar._temp_password()
    # One-click sign-in: the details ride in the link's #fragment, which browsers never send to any server.
    frag = base64.urlsafe_b64encode(f"{agent.username}:{pw}".encode()).decode().rstrip("=")
    link = f"{ar.LOGIN_URL}/#signin={frag}"
    body = (
        f"<p>Hi {html.escape(agent.name or agent.username)},</p>"
        f"<p>You asked to reset your Pulse Marketing password.</p>"
        f"<p><a href=\"{link}\" style=\"display:inline-block;background:#1B3A6B;color:#fff;padding:10px 18px;border-radius:8px;text-decoration:none;font-weight:bold\">Sign in to Pulse Marketing</a></p>"
        f"<p>The button works for 30 minutes. Or sign in by hand:<br>"
        f"<b>Username:</b> {html.escape(agent.username)}<br>"
        f"<b>Temporary password:</b> {html.escape(pw)}</p>"
        f"<p>Your old password keeps working until you use this one. If you did not ask for this, ignore this email.</p>"
        f"<p>&mdash; Revive Capital</p>"
    )
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        stamp = datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%I:%M:%S %p PT").lstrip("0")
    except Exception:
        stamp = time.strftime("%H:%M:%S UTC", time.gmtime(now))
    _status, err = ar.send_email(agent.email, f"Pulse Marketing sign-in link ({stamp})", body)
    sent = err is None
    if sent:
        keep = [t for t in _temp.get(agent.username, []) if t[1] > now][-4:]
        _temp[agent.username] = keep + [(hash_password(pw), now + TEMP_TTL)]
    return out
