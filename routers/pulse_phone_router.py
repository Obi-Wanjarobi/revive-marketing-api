"""Pulse-authenticated browser phone on the existing Marketing Twilio account."""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import Column, DateTime, String
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from twilio.jwt.access_token import AccessToken
from twilio.jwt.access_token.grants import VoiceGrant
from twilio.rest import Client
from twilio.twiml.voice_response import Dial, VoiceResponse

from core.compliance import can_contact, is_suppressed
from core.config import get_settings
from database import Base, get_db
from models import Contact

router = APIRouter(prefix="/calls/pulse-phone", tags=["calls"])
service = "https://revive-marketing-api-production.up.railway.app"
settings = get_settings()
stage_number = "+12025550199"
twilio_app_cache = {}


class PhoneTicketUse(Base):
    __tablename__ = "pulse_phone_ticket_uses"
    nonce = Column(String(48), primary_key=True)
    call_sid = Column(String(34), nullable=False)
    expires_at = Column(DateTime, nullable=False, index=True)


class PhoneRequest(BaseModel):
    op: str
    email: str = Field(min_length=3, max_length=254)
    number: str = Field(default="", max_length=24)
    peer: bool = False
    account_hash: str = Field(default="", max_length=64)
    caller_id: str = Field(default="", max_length=19)


def mode_key(mode):
    return os.environ.get("Q_PHONE_STAGE_KEY" if mode == "staging" else "Q_PHONE_LIVE_KEY", "")


def ready(mode):
    return len(mode_key(mode)) >= 32 and all((
        settings.twilio_account_sid, settings.twilio_api_key_sid, settings.twilio_api_key_secret
    ))


def identity(email, mode, peer=False):
    if mode == "staging":
        return "pulse_q_stage_peer" if peer else "pulse_q_stage_tester"
    return "pulse_q_" + hashlib.sha256(email.encode()).hexdigest()[:28]


def voice_app(mode):
    if mode in twilio_app_cache:
        return twilio_app_cache[mode]
    name = "Pulse Q Browser Voice " + mode
    address = f"{service}/calls/pulse-phone/{mode}/twiml"
    apps = Client(settings.twilio_api_key_sid, settings.twilio_api_key_secret, settings.twilio_account_sid).applications
    matches = list(apps.list(friendly_name=name, limit=3))
    if len(matches) > 1 or (matches and (matches[0].voice_url != address or matches[0].voice_method != "POST")):
        raise HTTPException(503, "Phone voice app needs configuration")
    app = matches[0] if matches else apps.create(friendly_name=name, voice_url=address, voice_method="POST")
    twilio_app_cache[mode] = app.sid
    return app.sid


def seal(mode, value):
    payload = base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode()).decode().rstrip("=")
    return payload + "." + hmac.new(mode_key(mode).encode(), payload.encode(), hashlib.sha256).hexdigest()


def unseal(mode, ticket):
    if len(ticket) > 650:
        return None
    try:
        payload, mac = ticket.split(".")
        expected = hmac.new(mode_key(mode).encode(), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(mac.encode(), expected.encode()):
            return None
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return data if data["mode"] == mode and 0 <= data["expires"] - time.time() <= 90 else None
    except (TypeError, ValueError, KeyError):
        return None


def blocked(db, number):
    if is_suppressed(db, number, None):
        return True
    matches = db.query(Contact).filter(Contact.phone == number).all()
    return any(c.archived or not can_contact(db, c, "call").allowed for c in matches)


@router.post("/{mode}")
def phone(mode: str, body: PhoneRequest, response: Response, db: Session = Depends(get_db),
          key: str = Header(default="", alias="x-pulse-phone-key")):
    if mode not in {"staging", "production"} or not ready(mode) or not hmac.compare_digest(
        key.encode(), mode_key(mode).encode()
    ):
        raise HTTPException(401, "Phone unavailable")
    email = body.email.strip().lower()
    if (mode == "staging" and email != "staging-tester@myrevivecapital.com") or not re.fullmatch(
        r"[a-z0-9._%+\-]+@myrevivecapital\.com", email
    ) or (body.peer and mode != "staging"):
        raise HTTPException(403, "Phone unavailable for this account")
    if mode == "production":
        account_hash = hashlib.sha256(settings.twilio_account_sid.encode()).hexdigest()
        if not hmac.compare_digest(account_hash.encode(), body.account_hash.encode()):
            raise HTTPException(503, "Pulse and the browser line are configured for different Twilio accounts")
        if not re.fullmatch(r"\+[1-9]\d{9,14}", body.caller_id):
            raise HTTPException(503, "The business caller ID is unavailable")
    response.headers["Cache-Control"] = "no-store"
    caller = identity(email, mode, body.peer)
    if body.op == "token":
        try:
            app_sid = voice_app(mode)
        except Exception:
            raise HTTPException(503, "Twilio could not provision the Pulse browser voice app") from None
        token = AccessToken(settings.twilio_account_sid, settings.twilio_api_key_sid,
                            settings.twilio_api_key_secret, identity=caller, ttl=900)
        token.add_grant(VoiceGrant(outgoing_application_sid=app_sid, incoming_allow=True))
        return {"token": token.to_jwt(), "staging": mode == "staging",
                "caller_id": body.caller_id if mode == "production" else None}
    if body.op != "dial":
        raise HTTPException(400, "Unknown phone action")
    number = body.number
    if mode == "staging":
        if number != stage_number:
            raise HTTPException(403, "Staging can call only the other staging browser")
    else:
        if not re.fullmatch(r"\+[1-9]\d{9,14}", number) or number == body.caller_id:
            raise HTTPException(400, "Enter a valid destination number")
        if blocked(db, number):
            raise HTTPException(403, "The contact is restricted by calling permissions")
    return {"ticket": seal(mode, {"mode": mode, "identity": caller, "to": number,
                                   "caller_id": body.caller_id, "nonce": secrets.token_urlsafe(24), "expires": int(time.time()) + 65})}


@router.post("/{mode}/twiml")
async def twiml(mode: str, request: Request, db: Session = Depends(get_db)):
    if mode not in {"staging", "production"} or not ready(mode):
        raise HTTPException(404)
    form = await request.form()
    data = unseal(mode, str(form.get("PulseTicket", "")))
    sid = str(form.get("CallSid", ""))
    if (not data or form.get("AccountSid") != settings.twilio_account_sid
            or form.get("From") != "client:" + data["identity"] or not re.fullmatch(r"CA[0-9a-f]{32}", sid, re.I)):
        raise HTTPException(403, "Invalid phone request")
    # A Twilio retry of the same call may repeat this request. A second call may
    # never reuse an approved ticket, even when it arrives at another process.
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    db.query(PhoneTicketUse).filter(PhoneTicketUse.expires_at < now).delete()
    db.add(PhoneTicketUse(nonce=data["nonce"], call_sid=sid,
                         expires_at=datetime.fromtimestamp(data["expires"], timezone.utc).replace(tzinfo=None)))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        prior = db.get(PhoneTicketUse, data["nonce"])
        if not prior or prior.call_sid != sid:
            raise HTTPException(403, "Call authorization already used") from None

    voice = VoiceResponse()
    if mode == "staging":
        if data["to"] != stage_number or data["identity"] not in {"pulse_q_stage_tester", "pulse_q_stage_peer"}:
            raise HTTPException(403, "Staging destination denied")
        other = "pulse_q_stage_peer" if data["identity"] == "pulse_q_stage_tester" else "pulse_q_stage_tester"
        dial = Dial(answer_on_bridge=True, timeout=25)
        dial.client(other)
    else:
        if blocked(db, data["to"]):
            voice.hangup()
            return Response(str(voice), media_type="text/xml")
        dial = Dial(caller_id=data["caller_id"], answer_on_bridge=True, timeout=35)
        dial.number(data["to"])
    voice.append(dial)
    return Response(str(voice), media_type="text/xml")
