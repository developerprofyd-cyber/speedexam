"""
Shared helpers for creating student accounts and running the email-verification
(OTP) flow. Used by self-registration, the organization portal and login.
"""

import asyncio
import random
from datetime import datetime, timedelta
from uuid import uuid4

from app.core.email import send_otp_email
from app.core.schooling import extract_level
from app.core.security import hash_password
from app.database.mongodb import db

OTP_TTL_MINUTES = 10


def _new_otp() -> tuple[str, datetime]:
    return f"{random.randint(1000, 9999)}", datetime.utcnow() + timedelta(minutes=OTP_TTL_MINUTES)


async def send_otp(user: dict) -> str:
    """Generate a fresh OTP for `user`, store it, and email it (best-effort)."""
    otp, expiry = _new_otp()
    await db.users.update_one(
        {"_id": user["_id"]},
        {"$set": {"otp": otp, "otp_expiry": expiry}},
    )
    name = user.get("name") or f"{user.get('first_name', '')} {user.get('last_name', '')}".strip()
    try:
        await asyncio.to_thread(send_otp_email, user["email"], otp, name or "there")
    except Exception as exc:  # pragma: no cover - email failure must not break the flow
        print(f"[EMAIL ERROR] {user.get('email')}: {exc}")
    return otp


async def create_pending_student(
    *,
    first_name: str,
    last_name: str,
    email: str,
    password: str,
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
    """
    email = email.strip().lower()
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
        otp, expiry = _new_otp()
        doc.update({"status": "pending", "is_verified": False, "otp": otp, "otp_expiry": expiry})
    else:
        otp = None
        doc.update({"status": "active", "is_verified": True})

    result = await db.users.insert_one(doc)
    doc["_id"] = result.inserted_id

    if send_email and require_verification and otp:
        try:
            await asyncio.to_thread(send_otp_email, email, otp, doc["name"] or "there")
        except Exception as exc:  # pragma: no cover
            print(f"[EMAIL ERROR] {email}: {exc}")

    return doc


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
        "email": user["email"],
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
