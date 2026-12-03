"""
Admin announcements ("Notifications" in the admin portal).

An announcement is a message shown on the dashboard of a chosen audience
between two dates, optionally also emailed once. It lives in `announcements`.
The older `notifications` collection (one document per student) is unrelated
and untouched.

Audiences:
  students        every student
  organizations   every organization (school) account
  level           students at one level, e.g. "Novas"   (value = level name)
  group           members of one admin group             (value = group id)

Dates are calendar days (UTC), inclusive: visible_from <= today <= visible_until.
"""

import asyncio
import logging
import re
from datetime import date, datetime, timezone
from typing import Optional

from bson import ObjectId

from app.core.email import _shell, send_email
from app.core.schooling import LEVEL_NAMES, extract_level
from app.database.mongodb import db
from app.services.email_prefs import should_send, unsubscribe_url

logger = logging.getLogger(__name__)

AUDIENCE_TYPES = ("students", "organizations", "level", "group")
MAX_EMAIL_RECIPIENTS = 2000


def today_utc() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def state_of(doc: dict, today: Optional[str] = None) -> str:
    """live | scheduled | expired | hidden."""
    if doc.get("status") == "hidden":
        return "hidden"
    today = today or today_utc()
    if doc.get("visible_from") and today < doc["visible_from"]:
        return "scheduled"
    if doc.get("visible_until") and today > doc["visible_until"]:
        return "expired"
    return "live"


async def validate_audience(kind: str, value: Optional[str]) -> Optional[str]:
    """Normalised `value` for the audience, or raises ValueError with a message."""
    if kind not in AUDIENCE_TYPES:
        raise ValueError("Unknown audience")
    if kind in ("students", "organizations"):
        return None
    if kind == "level":
        match = next((n for n in LEVEL_NAMES if n.lower() == (value or "").strip().lower()), None)
        if not match:
            raise ValueError("Pick a valid level")
        return match
    if not value or not ObjectId.is_valid(value) or not await db.groups.find_one({"_id": ObjectId(value)}, {"_id": 1}):
        raise ValueError("Group not found")
    return value


async def audience_label(kind: str, value: Optional[str]) -> str:
    if kind == "students":
        return "All candidates"
    if kind == "organizations":
        return "Organizations (schools)"
    if kind == "level":
        return f"Level: {value}"
    group = await db.groups.find_one({"_id": ObjectId(value)}, {"name": 1}) if value and ObjectId.is_valid(value) else None
    return f"Group: {group['name']}" if group else "Group (deleted)"


def visible_to_student_query(student: dict, group_ids: list[str], today: str) -> dict:
    """Mongo filter for the announcements one student should see right now."""
    level = extract_level(student.get("year_group"))
    audience = [{"audience.type": "students"}]
    if level:
        audience.append({"audience.type": "level", "audience.value": level})
    if group_ids:
        audience.append({"audience.type": "group", "audience.value": {"$in": group_ids}})
    return {
        "status": {"$ne": "hidden"},
        "$and": [
            {"$or": audience},
            {"$or": [{"visible_from": None}, {"visible_from": {"$lte": today}}]},
            {"$or": [{"visible_until": None}, {"visible_until": {"$gte": today}}]},
        ],
    }


# ── Email ─────────────────────────────────────────────────────────────────────

async def _recipient_emails(kind: str, value: Optional[str]) -> list[str]:
    emails: list[str] = []
    if kind == "organizations":
        async for o in db.organizations.find({"contact_email": {"$type": "string"}}, {"contact_email": 1}):
            emails.append(o["contact_email"])
    else:
        query: dict = {"role": "student", "email": {"$type": "string"}}
        if kind == "level":
            query["year_group"] = {"$regex": rf"\({re.escape(value or '')}\)", "$options": "i"}
        elif kind == "group":
            group = await db.groups.find_one({"_id": ObjectId(value)}, {"student_ids": 1})
            query["student_id"] = {"$in": (group or {}).get("student_ids", [])}
        async for u in db.users.find(query, {"email": 1}):
            emails.append(u["email"])
    seen: dict[str, None] = {}
    for e in emails:
        e = e.strip().lower()
        if e:
            seen.setdefault(e)
    return list(seen)


async def send_announcement_email(announcement_id: ObjectId) -> None:
    """Email an announcement to its audience once. Run as a background task.

    The `email_started_at` claim makes this idempotent: a second call (or a
    retry after the edit form is saved again) does nothing. Recipients who have
    unsubscribed from notification mail are skipped.
    """
    claimed = await db.announcements.find_one_and_update(
        {"_id": announcement_id, "email_started_at": None},
        {"$set": {"email_started_at": datetime.now(timezone.utc).isoformat()}},
    )
    if not claimed:
        return
    sent = skipped = failed = 0
    try:
        recipients = (await _recipient_emails(claimed["audience"]["type"], claimed["audience"].get("value")))[:MAX_EMAIL_RECIPIENTS]
        for email in recipients:
            if not await should_send(email, "notifications"):
                skipped += 1
                continue
            url = unsubscribe_url(email)
            html = _shell(
                claimed["title"],
                claimed["message"],
                unsubscribe_url=url,
                why="You are receiving this because you have a Quest X account.",
            )
            try:
                await asyncio.to_thread(send_email, email, claimed["title"], html, unsubscribe_url=url)
                sent += 1
            except Exception:  # noqa: BLE001 - one bad address must not stop the rest
                failed += 1
                logger.exception("Announcement email to %s failed", email)
    finally:
        await db.announcements.update_one(
            {"_id": announcement_id},
            {"$set": {"email_finished_at": datetime.now(timezone.utc).isoformat(),
                      "email_stats": {"sent": sent, "skipped": skipped, "failed": failed}}},
        )


def parse_day(value: Optional[date]) -> Optional[str]:
    return value.isoformat() if value else None


__all__ = [
    "AUDIENCE_TYPES", "LEVEL_NAMES", "audience_label", "parse_day", "send_announcement_email",
    "state_of", "today_utc", "validate_audience", "visible_to_student_query",
]
