"""
Exam Monitor "Chat View": proctor <-> student chat, one thread per attempt.

Messages live in `attempt_chat`:
  {attempt_id, quiz_id, student_id, student_name, sender: "admin"|"student",
   text, at, read, broadcast}

`read` means "the other side has fetched it": admin fetching a thread marks the
student's messages read, and the student fetching marks the admin's read. That
gives the admin an unread badge per student and the student a "new message"
indicator. Both sides poll with `after=<last message id>` (ObjectIds are
monotonic per process, so `_id > after` is a cheap incremental fetch); there
are no websockets in this backend.
"""

from typing import Optional

from bson import ObjectId
from fastapi import HTTPException

from app.database.mongodb import db
from app.services.exam_monitor import iso, now_utc

MAX_MESSAGE_LENGTH = 1000
MAX_MESSAGES_PER_FETCH = 200

SENDER_ADMIN = "admin"
SENDER_STUDENT = "student"


def clean_text(text: str) -> str:
    text = (text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Message cannot be empty")
    if len(text) > MAX_MESSAGE_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Message must be at most {MAX_MESSAGE_LENGTH} characters",
        )
    return text


def serialize_message(m: dict) -> dict:
    return {
        "id": str(m["_id"]),
        "attempt_id": m["attempt_id"],
        "sender": m["sender"],
        # Name shown above each bubble (the student's name, or the proctor's).
        "sender_name": m.get("sender_name") or (
            m.get("student_name") if m["sender"] == SENDER_STUDENT else "Proctor"
        ),
        "text": m["text"],
        "at": iso(m.get("at")),
        "read": bool(m.get("read")),
        "broadcast": bool(m.get("broadcast")),
    }


async def admin_display_name(admin_token: dict) -> str:
    """The proctor's name for chat bubbles (falls back to 'Proctor')."""
    user_id = admin_token.get("user_id", "")
    if ObjectId.is_valid(user_id):
        admin = await db.users.find_one({"_id": ObjectId(user_id)}, {"name": 1})
        if admin and admin.get("name"):
            return admin["name"]
    return "Proctor"


def message_doc(attempt: dict, student_name: Optional[str], sender: str, text: str,
                broadcast: bool = False, admin_name: Optional[str] = None) -> dict:
    return {
        "attempt_id": str(attempt["_id"]),
        "quiz_id": attempt["quiz_id"],
        "student_id": attempt["student_id"],
        "student_name": student_name,
        "sender": sender,
        "sender_name": admin_name if sender == SENDER_ADMIN else student_name,
        "text": text,
        "at": now_utc(),
        "read": False,
        "broadcast": broadcast,
    }


async def fetch_thread(attempt_id: str, reader: str, after: Optional[str] = None) -> list[dict]:
    """Messages of a thread (oldest first), marking the other side's as read."""
    query: dict = {"attempt_id": attempt_id}
    if after:
        if not ObjectId.is_valid(after):
            raise HTTPException(status_code=400, detail="Invalid 'after' message id")
        query["_id"] = {"$gt": ObjectId(after)}

    # Newest N, returned oldest-first, so a long thread still shows the latest.
    rows = await db.attempt_chat.find(query).sort("_id", -1).limit(MAX_MESSAGES_PER_FETCH).to_list(
        MAX_MESSAGES_PER_FETCH
    )
    rows.reverse()

    other = SENDER_STUDENT if reader == SENDER_ADMIN else SENDER_ADMIN
    unread_ids = [m["_id"] for m in rows if m["sender"] == other and not m.get("read")]
    if unread_ids:
        await db.attempt_chat.update_many({"_id": {"$in": unread_ids}}, {"$set": {"read": True}})
        for m in rows:
            if m["_id"] in unread_ids:
                m["read"] = True
    return [serialize_message(m) for m in rows]


async def thread_summaries(attempt_ids: list[str]) -> dict[str, dict]:
    """attempt_id -> {last_message, unread_from_student, total_messages} in one aggregation."""
    if not attempt_ids:
        return {}
    pipeline = [
        {"$match": {"attempt_id": {"$in": attempt_ids}}},
        {"$sort": {"_id": 1}},
        {"$group": {
            "_id": "$attempt_id",
            "last": {"$last": "$$ROOT"},
            "total": {"$sum": 1},
            "unread": {"$sum": {"$cond": [
                {"$and": [{"$eq": ["$sender", SENDER_STUDENT]}, {"$ne": ["$read", True]}]}, 1, 0
            ]}},
        }},
    ]
    out = {}
    async for g in db.attempt_chat.aggregate(pipeline):
        out[g["_id"]] = {
            "last_message": serialize_message(g["last"]),
            "unread_from_student": g["unread"],
            "total_messages": g["total"],
        }
    return out
