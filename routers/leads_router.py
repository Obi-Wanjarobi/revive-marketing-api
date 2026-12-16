"""
Public website lead-intake endpoint.

Security model (hardened after the System Integrity review, 2026-07-20):
- AUTH: dedicated LEADS_INGEST_KEY via the X-Ingest-Key header, compared in
  constant time. No fallback to the internal service key; blank / placeholder /
  short keys are refused (fail closed).
- CONTACT (owner policy 2026-12-15, replaces the 2026-07-20 "claim only" rule):
  a web-form lead is callable and emailable on arrival; the form is recorded in
  consent_source. Do-not-call / suppression / unsubscribe still block contact,
  and SMS is never switched on here.
- PRIVACY: the response returns only {id, created}. It never echoes stored PII
  or suppression/DNC status, so it can't be used as a lookup / enumeration
  oracle.
- ANTI-HIJACK: on a dedupe match, only MISSING fields are filled in. An existing
  contact's phone / email / name is never overwritten from this unauthenticated
  public caller.
- ABUSE: simple per-IP rate limiting and bounded input lengths.
Additive only: reuses the existing Contact model (no schema migration).
"""
import hmac
import time
from collections import defaultdict, deque
from datetime import datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from core.config import get_settings
from core.compliance import is_suppressed
from database import get_db
from models import Contact
from core.lead_flow import set_owner
from routers.contacts_router import normalize_phone, pick_rr_agent

settings = get_settings()
router = APIRouter(prefix="/leads", tags=["leads"])

# Keys that must never be accepted as a valid ingest key.
_PLACEHOLDER_KEYS = {
    "",
    "change-me",
    "change-me-to-a-long-random-string",
}
_MIN_KEY_LEN = 16

# Simple in-memory per-IP rate limiter (single replica): max N requests / window.
_RATE_MAX = 10
_RATE_WINDOW_SECONDS = 60
_recent_hits: "defaultdict[str, deque]" = defaultdict(deque)


def rate_limit(request: Request):
    ip = request.client.host if request.client else "unknown"
    now = time.time()
    hits = _recent_hits[ip]
    while hits and now - hits[0] > _RATE_WINDOW_SECONDS:
        hits.popleft()
    if len(hits) >= _RATE_MAX:
        raise HTTPException(status_code=429, detail="Too many requests, please try again shortly")
    hits.append(now)


def require_ingest_key(x_ingest_key: str | None = Header(default=None)):
    expected = settings.leads_ingest_key
    # Fail closed: refuse if no real dedicated key is configured.
    if not expected or expected in _PLACEHOLDER_KEYS or len(expected) < _MIN_KEY_LEN:
        raise HTTPException(status_code=503, detail="Lead intake is not configured")
    if not x_ingest_key or not hmac.compare_digest(x_ingest_key, expected):
        raise HTTPException(status_code=401, detail="Invalid ingest key")


class LeadIn(BaseModel):
    first_name: str | None = Field(default=None, max_length=100)
    last_name: str | None = Field(default=None, max_length=100)
    phone: str | None = Field(default=None, max_length=32)
    email: str | None = Field(default=None, max_length=254)
    timezone: str | None = Field(default=None, max_length=64)
    source: str | None = Field(default=None, max_length=120)
    tags: str | None = Field(default=None, max_length=500)
    # Consent as CLAIMED on the web form checkbox. Recorded, NOT trusted /
    # NOT auto-applied (see module docstring).
    consent_call: bool = False
    consent_sms: bool = False
    consent_email: bool = False
    consent_source: str | None = Field(default=None, max_length=200)


class LeadResult(BaseModel):
    id: str
    created: bool  # True = new contact created; False = matched an existing contact


def _real_name(first, last) -> bool:
    """Letters only (any language), spaces, . ' - ; at least 2 letters; no keyboard mash."""
    name = f"{first or ''} {last or ''}".strip()
    core = name.replace(" ", "").replace(".", "").replace("'", "").replace("-", "").replace("\u2019", "")
    if len(core) < 2 or len(name) > 80 or not core.isalpha():
        return False
    low = core.lower()
    if any(low[i] == low[i + 1] == low[i + 2] == low[i + 3] for i in range(len(low) - 3)):
        return False
    if any(m in low for m in ("asdf", "qwer", "zxcv", "test", "none", "xxx")):
        return False
    if low.isascii() and not any(v in low for v in "aeiouy"):
        return False
    return True


@router.post(
    "",
    response_model=LeadResult,
    dependencies=[Depends(rate_limit), Depends(require_ingest_key)],
)
def create_lead(payload: LeadIn, db: Session = Depends(get_db)):
    phone = normalize_phone(payload.phone)
    email = (payload.email or "").strip().lower() or None
    # 2026-11-14 (Boss): a lead without a valid phone number is not accepted.
    if not phone:
        raise HTTPException(status_code=422, detail="A valid phone number is required")
    # 2026-12-15 (Boss): a lead whose name is not a name is not accepted.
    if not _real_name(payload.first_name, payload.last_name):
        raise HTTPException(status_code=422, detail="Please enter your real name")

    # Dedupe: match an existing contact by phone first, then email.
    existing = None
    if phone:
        existing = db.query(Contact).filter(Contact.phone == phone).first()
    if existing is None and email:
        existing = db.query(Contact).filter(Contact.email == email).first()

    suppressed = is_suppressed(db, phone, email)

    claimed_channels = [
        name for name, on in (
            ("call", payload.consent_call),
            ("sms", payload.consent_sms),
            ("email", payload.consent_email),
        ) if on
    ]

    if existing is not None:
        contact = existing
        # Anti-hijack: fill only MISSING fields; never overwrite an existing
        # identity/identifier from this unauthenticated public caller.
        if not contact.first_name and payload.first_name and payload.first_name.strip():
            contact.first_name = payload.first_name.strip()
        if not contact.last_name and payload.last_name and payload.last_name.strip():
            contact.last_name = payload.last_name.strip()
        if not contact.phone and phone:
            contact.phone = phone
        if not contact.email and email:
            contact.email = email
        if not contact.timezone and payload.timezone and payload.timezone.strip():
            contact.timezone = payload.timezone.strip()
        if not contact.tags and payload.tags:
            contact.tags = payload.tags
    else:
        contact = Contact(
            first_name=(payload.first_name or "").strip() or None,
            last_name=(payload.last_name or "").strip() or None,
            phone=phone,
            email=email,
            timezone=(payload.timezone or "").strip() or None,
            source=payload.source or "website",
            tags=payload.tags or None,
        )
        # Auto-assign each NEW lead round-robin so it never sits unowned
        # (speed-to-lead: whoever owns it gets it in their "My leads" view).
        try:
            aid = pick_rr_agent(db)
            if aid:
                set_owner(contact, aid, "system", "intake_web")
        except Exception:
            pass
        db.add(contact)

    # CONTACTABLE ON ARRIVAL (owner policy, Jay Turner 2026-12-15): a person who
    # sends this form asked to be contacted, so the lead goes straight into the call
    # queue and can be emailed. Before this, every web lead sat uncalled until staff
    # recorded consent by hand (26 of 31 leads Oct-Dec 2026 were never called).
    # Still enforced elsewhere and NOT relaxed here: do-not-call / suppression
    # (dnc_flag, is_suppressed), unsubscribes, quiet hours. Text messages stay OFF
    # unless the form itself claimed SMS -- automated texts need the person's own
    # written opt-in.
    stamp = datetime.utcnow().strftime("%Y-%m-%d")
    src = (payload.consent_source or payload.source or "website form")
    if not suppressed:
        if not contact.consent_call:
            contact.consent_call = True
        if email and not contact.consent_email and not getattr(contact, "unsubscribed_email", False):
            contact.consent_email = True
        if not contact.consent_source or contact.consent_source.startswith("WEB FORM CLAIM"):
            contact.consent_source = (
                f"Inbound web form inquiry {stamp}: {src}"
                + (f" [claimed: {','.join(claimed_channels)}]" if claimed_channels else "")
            )[:250]
        contact.consent_timestamp = datetime.utcnow()

    # Defense-in-depth: reflect do-not-contact on the record if suppressed.
    if suppressed:
        contact.dnc_flag = True

    db.commit()
    db.refresh(contact)
    return LeadResult(id=contact.id, created=(existing is None))
