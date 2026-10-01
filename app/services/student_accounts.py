"""
Shared helpers for creating student accounts and running the email-verification
(OTP) flow. Used by self-registration, the organization portal and login.
"""

import asyncio
import io
import re
import secrets
from datetime import datetime, timedelta
from uuid import uuid4

import logging

from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError

from app.core.email import send_otp_email
from app.core.otp import issue_fields, new_code
from app.core.schooling import extract_level
from app.core.security import hash_password
from app.database.mongodb import db

OTP_TTL_MINUTES = 10

# ── Login credentials for students with no email address ─────────────────────
# A school may hold no email for its pupils. Those accounts get a generated
# username instead, which they sign in with in place of an email. Nothing is
# ever emailed to them — the school hands out the credentials itself.

# Ambiguous characters (0/O, 1/l/I) are left out: these passwords get printed
# on a sheet and typed in by hand.
_PW_LOWER = "abcdefghijkmnpqrstuvwxyz"
_PW_UPPER = "ABCDEFGHJKLMNPQRSTUVWXYZ"
_PW_DIGITS = "23456789"


def generate_password(length: int = 10) -> str:
    """A random password that always satisfies `validate_new_password`."""
    length = max(length, 8)
    pool = _PW_LOWER + _PW_UPPER + _PW_DIGITS
    chars = [
        secrets.choice(_PW_LOWER),
        secrets.choice(_PW_UPPER),
        secrets.choice(_PW_DIGITS),
    ]
    chars += [secrets.choice(pool) for _ in range(length - 3)]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


async def generate_username(
    first_name: str, last_name: str, taken: set[str] | None = None
) -> str:
    """A unique login name, e.g. "ahmadkhan4821".

    `taken` collects the names handed out in this batch, which aren't in the
    database yet.
    """
    base = re.sub(r"[^a-z0-9]", "", f"{first_name}{last_name}".lower())[:14] or "student"
    taken = taken if taken is not None else set()
    for _ in range(40):
        candidate = f"{base}{secrets.randbelow(9000) + 1000}"
        if candidate in taken:
            continue
        if await db.users.find_one({"username": candidate}, {"_id": 1}):
            taken.add(candidate)
            continue
        taken.add(candidate)
        return candidate
    candidate = f"{base}{uuid4().hex[:8]}"
    taken.add(candidate)
    return candidate


logger = logging.getLogger(__name__)


def _new_otp() -> tuple[str, dict]:
    code = new_code()
    return code, issue_fields("otp", code, timedelta(minutes=OTP_TTL_MINUTES))


async def send_otp(user: dict) -> str:
    """Generate a fresh OTP for `user`, store it, and email it (best-effort)."""
    otp, fields = _new_otp()
    await db.users.update_one({"_id": user["_id"]}, {"$set": fields})
    name = user.get("name") or f"{user.get('first_name', '')} {user.get('last_name', '')}".strip()
    try:
        await asyncio.to_thread(send_otp_email, user["email"], otp, name or "there", OTP_TTL_MINUTES)
    except Exception:  # pragma: no cover - email failure must not break the flow
        logger.exception("Could not send code email to %s", user.get("email"))
    return otp


async def create_pending_student(
    *,
    first_name: str,
    last_name: str,
    email: str | None,
    password: str,
    username: str | None = None,
    year_group: str | None = None,
    country: str | None = None,
    state: str | None = None,
    city: str | None = None,
    phone: str | None = None,
    phone_number: str | None = None,
    organization_id: str | None = None,
    organization_name: str | None = None,
    session: str | None = None,
    send_email: bool = True,
    require_verification: bool = True,
    licensed: bool = True,
) -> dict:
    """
    Create a student account.

    - require_verification=True (self-registration): account is `pending` /
      unverified and an OTP email is sent — they verify on first login.
    - require_verification=False (organization-added): account is `active` and
      verified immediately; no OTP is generated or emailed.
    - licensed: for organization students, whether this student holds one of
      the org's paid licences. Org students are added unlicensed and the
      coordinator assigns licences to them from the roster.
    - username: for a student with no email, the name they sign in with.
      Such an account can't be verified or emailed, so it's created active.
    """
    email = (email or "").strip().lower() or None
    if not email:
        require_verification = False
        send_email = False
    student_type = "organization" if organization_id else "solo"

    full_name = f"{first_name} {last_name}".strip()
    doc = {
        "student_id": str(uuid4()),
        "first_name": first_name,
        "last_name": last_name,
        "name": full_name,
        # The name captured at registration. Staff views and certificates use
        # this; a student editing their name in the portal only changes `name`.
        "legal_name": full_name,
        "email": email,
        # Sign-in name for students with no email; None for everyone else.
        "username": username,
        "password": await asyncio.to_thread(hash_password, password),
        "role": "student",
        "student_type": student_type,
        "year_group": year_group,
        "level": extract_level(year_group),
        "country": country,
        "state": state,
        "city": city,
        "phone": phone,
        "phone_number": phone_number,
        "organization_id": organization_id,
        "organization_name": organization_name,
        "session": session,
        "licensed": licensed,
        "created_at": datetime.utcnow(),
    }

    if require_verification:
        otp, fields = _new_otp()
        doc.update({"status": "pending", "is_verified": False, **fields})
    else:
        otp = None
        doc.update({"status": "active", "is_verified": True})

    try:
        result = await db.users.insert_one(doc)
    except DuplicateKeyError:
        raise HTTPException(status_code=400, detail="A user with this email or username already exists")
    doc["_id"] = result.inserted_id

    if send_email and require_verification and otp:
        try:
            await asyncio.to_thread(send_otp_email, email, otp, doc["name"] or "there", OTP_TTL_MINUTES)
        except Exception:  # pragma: no cover
            logger.exception("Could not send code email to %s", email)

    return doc


def build_credentials_xlsx(rows: list[dict], organization_name: str | None = None) -> bytes:
    """The sign-in sheet handed to a school for its email-less students.

    Passwords are stored hashed, so this file is the only copy — the school
    has to keep it (or set a new password from the roster later).
    """
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws = wb.active
    ws.title = "Login details"

    headers = ["Student name", "Year group", "Username", "Password"]
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)

    for r in rows:
        ws.append([
            r.get("name") or "",
            r.get("year_group") or "",
            r.get("username") or "",
            r.get("password") or "",
        ])

    for column, width in zip("ABCD", (28, 22, 22, 16)):
        ws.column_dimensions[column].width = width

    note = ws.cell(row=ws.max_row + 2, column=1)
    note.value = (
        f"{organization_name or 'Your organization'}: these students sign in at the "
        "student login with the username above instead of an email address. "
        "Keep this file safe — the passwords cannot be recovered afterwards."
    )
    note.font = Font(italic=True)

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def official_name(user: dict) -> str:
    """The student's name as fixed at registration — shown to admins and schools
    and printed on certificates. Not affected by the student editing their
    display name in the portal (that only changes `name`)."""
    return user.get("legal_name") or user.get("name") or "Student"


def student_public(user: dict) -> dict:
    """The `student` object returned by the login / verify endpoints."""
    return {
        "id": str(user["_id"]),
        "student_id": user["student_id"],
        "first_name": user.get("first_name"),
        "last_name": user.get("last_name"),
        "name": user.get("name"),
        "email": user.get("email"),
        "username": user.get("username"),
        "image_url": user.get("image_url"),
        "phone_number": user.get("phone_number"),
        "phone": user.get("phone"),
        "date": user.get("date"),
        "time": user.get("time"),
        "student_type": user.get("student_type", "solo"),
        "year_group": user.get("year_group"),
        "level": user.get("level"),
        "session": user.get("session"),
        "country": user.get("country"),
        "state": user.get("state"),
        "city": user.get("city"),
        "organization_id": user.get("organization_id"),
        "organization_name": user.get("organization_name"),
        "status": user.get("status", "active"),
        "subscription_status": user.get("subscription_status", "inactive"),
        # Org students need a licence from their school to open quizzes.
        "licensed": user.get("licensed", True) is not False or not user.get("organization_id"),
    }
