"""
Email preferences: who has asked us to stop, and the links that let them.

Two kinds of mail, treated differently on purpose:

* **Transactional** — the OTP code, a password reset, a payment receipt, the
  "you've been added" welcome. These answer something the person just did, and
  they can't be switched off: unsubscribing from your own login code would
  lock you out of the account. CAN-SPAM treats these as transactional or
  relationship messages, which are exempt from the opt-out requirement.

* **Notification / marketing** — "your school scheduled a quiz", payment
  reminders. These carry a one-click unsubscribe, honour it immediately, and
  are suppressed for anyone who has opted out.

The unsubscribe link needs no login (making someone sign in to stop email is
exactly what the rules prohibit), so it carries a signed token naming the
address instead.
"""

from datetime import datetime

import jwt
from jwt import PyJWTError as JWTError

from app.core.config import settings
from app.database.mongodb import db

UNSUBSCRIBE_PURPOSE = "email_unsubscribe"

# Categories a person can opt out of. "transactional" is deliberately absent.
OPTIONAL_CATEGORIES = ("notifications", "marketing")


def unsubscribe_token(email: str) -> str:
    """A signed token naming this address. No expiry: an unsubscribe link in
    a year-old email must still work."""
    return jwt.encode(
        {"purpose": UNSUBSCRIBE_PURPOSE, "email": email.strip().lower()},
        settings.JWT_SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )


def read_unsubscribe_token(token: str) -> str | None:
    try:
        claims = jwt.decode(
            token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM]
        )
    except JWTError:
        return None
    if claims.get("purpose") != UNSUBSCRIBE_PURPOSE:
        return None
    return (claims.get("email") or "").strip().lower() or None


def unsubscribe_url(email: str) -> str:
    return f"{settings.FRONTEND_URL}/unsubscribe?token={unsubscribe_token(email)}"


async def is_unsubscribed(email: str | None, category: str = "notifications") -> bool:
    if not email:
        return False
    row = await db.email_optouts.find_one({"email": email.strip().lower()})
    if not row:
        return False
    scopes = row.get("scopes") or ["all"]
    return "all" in scopes or category in scopes


async def should_send(email: str | None, category: str = "notifications") -> bool:
    """False when this person has opted out of this kind of mail.

    Transactional mail never consults this — it always sends.
    """
    if category == "transactional":
        return bool(email)
    return bool(email) and not await is_unsubscribed(email, category)


async def unsubscribe(email: str, scopes: list[str] | None = None, source: str = "link") -> dict:
    """Record the opt-out. Takes effect on the next send, not in 10 days."""
    email = email.strip().lower()
    doc = {
        "email": email,
        "scopes": scopes or ["all"],
        "source": source,
        "updated_at": datetime.utcnow(),
    }
    await db.email_optouts.update_one(
        {"email": email},
        {"$set": doc, "$setOnInsert": {"created_at": datetime.utcnow()}},
        upsert=True,
    )
    return doc


async def resubscribe(email: str) -> bool:
    res = await db.email_optouts.delete_one({"email": email.strip().lower()})
    return bool(res.deleted_count)
