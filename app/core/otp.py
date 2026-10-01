"""
One-time codes stored on an account (email verification, password reset).

Every stored code is:
  * six digits from `secrets` — never `random`, which is predictable;
  * short-lived (the caller picks the TTL);
  * limited to MAX_ATTEMPTS checks, after which it is wiped and the person has
    to ask for a new one — without this a 6-digit code falls to brute force;
  * rate-limited on re-issue (RESEND_COOLDOWN), so the endpoints that email a
    code can't be used to flood someone's inbox or to reset the attempt count.

Codes are never logged or returned in an API response.
"""

import secrets
from datetime import datetime, timedelta

from fastapi import HTTPException
from pymongo import ReturnDocument

MAX_ATTEMPTS = 5
RESEND_COOLDOWN = timedelta(seconds=60)


def new_code() -> str:
    return f"{secrets.randbelow(900000) + 100000}"


def _fields(code_field: str) -> tuple[str, str, str]:
    """(expiry, attempts, sent_at) field names that belong with `code_field`."""
    return f"{code_field}_expiry", f"{code_field}_attempts", f"{code_field}_sent_at"


def issue_fields(code_field: str, code: str, ttl: timedelta) -> dict:
    """The `$set` document that stores a freshly issued code."""
    expiry, attempts, sent_at = _fields(code_field)
    now = datetime.utcnow()
    return {code_field: code, expiry: now + ttl, attempts: 0, sent_at: now}


def clear_fields(code_field: str) -> dict:
    """The `$unset` document that removes a code and its bookkeeping."""
    return {name: "" for name in (code_field, *_fields(code_field))}


def recently_sent(doc: dict, code_field: str) -> bool:
    """True if a code was issued to this account within the cooldown."""
    sent_at = doc.get(_fields(code_field)[2])
    return isinstance(sent_at, datetime) and datetime.utcnow() - sent_at < RESEND_COOLDOWN


async def check_code(collection, doc: dict, code_field: str, submitted: str) -> None:
    """Raise unless `submitted` matches the live code stored on `doc`.

    Each call spends one attempt, counted atomically in the database so
    parallel guesses can't slip past the limit. A correct code is left in
    place — the caller removes it (with `clear_fields`) in the same update
    that acts on it.
    """
    expiry_field, attempts_field, _ = _fields(code_field)
    stored = doc.get(code_field)
    expiry = doc.get(expiry_field)

    if not stored or not expiry:
        raise HTTPException(status_code=400, detail="No valid code found. Please request a new one.")
    if datetime.utcnow() > expiry:
        raise HTTPException(status_code=400, detail="This code has expired. Please request a new one.")

    updated = await collection.find_one_and_update(
        {"_id": doc["_id"], code_field: stored},
        {"$inc": {attempts_field: 1}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        # Wiped or replaced between the read and now.
        raise HTTPException(status_code=400, detail="No valid code found. Please request a new one.")

    if updated.get(attempts_field, 0) > MAX_ATTEMPTS:
        await collection.update_one({"_id": doc["_id"]}, {"$unset": clear_fields(code_field)})
        raise HTTPException(
            status_code=429,
            detail="Too many incorrect attempts. Please request a new code.",
        )

    if not secrets.compare_digest(str(stored), (submitted or "").strip()):
        raise HTTPException(status_code=400, detail="Invalid code.")
