"""Forgot / reset password endpoints (FastAPI)."""
import hashlib
import hmac
import logging
import os
import secrets
import time

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException
from pydantic import BaseModel, EmailStr, Field

from supabase_client import supabase_admin

router = APIRouter(prefix="/auth", tags=["auth"])
log = logging.getLogger(__name__)

CODE_TTL = 10 * 60      # code is valid for 10 minutes
RESEND_AFTER = 60       # one email per minute per address
MAX_ATTEMPTS = 5

# In memory: cleared on restart, and works with a single worker only.
_codes: dict[str, dict] = {}
_last_request: dict[str, float] = {}

class ForgotIn(BaseModel):
    email: EmailStr


class ResetIn(BaseModel):
    email: EmailStr
    code: str = Field(min_length=6, max_length=6)
    new_password: str = Field(min_length=8, max_length=72)


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def _send_email(to: str, code: str) -> None:
    try:
        response = httpx.post(
            "https://api.brevo.com/v3/smtp/email",
            headers={"api-key": os.environ["BREVO_API_KEY"]},
            json={
                "sender": {"name": "Lahore Transit AI",
                           "email": os.environ["MAIL_FROM"]},
                "to": [{"email": to}],
                "subject": "Your password reset code",
                "textContent": f"Your code is {code}. It expires in 10 minutes. "
                               "If you did not ask for it, ignore this email.",
            },
            timeout=15,
        )
        response.raise_for_status()
    except Exception:
        log.exception("Could not send reset email")


def _create_and_send(email: str) -> None:
    try:
        # Finds the Supabase user. Raises if the email is not registered.
        # generate_link does not send any email itself.
        link = supabase_admin.auth.admin.generate_link(
            {"type": "recovery", "email": email}
        )
    except Exception as exc:
        log.info("No reset code created: %s", exc)
        return

    code = f"{secrets.randbelow(1_000_000):06d}"
    _codes[email] = {"hash": _hash(code), "user_id": str(link.user.id),
                     "sent": time.time(), "attempts": 0}
    _send_email(email, code)


@router.post("/forgot-password")
def forgot_password(data: ForgotIn, tasks: BackgroundTasks):
    email = data.email.strip().lower()
    now = time.time()
    if now - _last_request.get(email, 0) >= RESEND_AFTER:
        _last_request[email] = now
        tasks.add_task(_create_and_send, email)
    # Same reply either way, so nobody can check which emails are registered.
    return {"message": "If the account exists, a code has been sent."}


@router.post("/reset-password")
def reset_password(data: ResetIn):
    email = data.email.strip().lower()
    entry = _codes.get(email)
    bad = HTTPException(400, "Invalid or expired code.")
    if (not entry or time.time() - entry["sent"] > CODE_TTL
            or entry["attempts"] >= MAX_ATTEMPTS):
        raise bad
    entry["attempts"] += 1
    if not hmac.compare_digest(entry["hash"], _hash(data.code)):
        raise bad
    try:
        supabase_admin.auth.admin.update_user_by_id(
            entry["user_id"], {"password": data.new_password}
        )
    except Exception as exc:
        log.exception("Password update failed")
        raise HTTPException(400, "Could not set that password. Try another.") from exc
    _codes.pop(email, None)
    return {"message": "Password updated."}
