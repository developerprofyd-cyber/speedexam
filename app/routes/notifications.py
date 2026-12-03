"""
Announcements.

Admin (`/admin/notifications`):
  GET    /                 list (search with ?q=), newest first
  POST   /                 create (optionally emails the audience once)
  GET    /{id}             one announcement
  PUT    /{id}             edit
  PATCH  /{id}/status      show / hide without editing
  POST   /{id}/send-email  email it now (only if it hasn't been emailed)
  DELETE /{id}
  GET    /meta             levels for the audience picker

Everyone signed in (`/notifications`):
  GET    /active           what this student / organization should see today

See services/announcements.py for audiences and dates.
"""

import re
from datetime import date, datetime, timezone
from typing import Literal, Optional

from bson import ObjectId
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import BaseModel, Field, model_validator

from app.core.html_sanitize import sanitize_html, strip_tags
from app.core.security import get_current_admin, get_current_user
from app.database.mongodb import db
from app.services.announcements import (
    AUDIENCE_TYPES,
    LEVEL_NAMES,
    audience_label,
    parse_day,
    send_announcement_email,
    state_of,
    today_utc,
    validate_audience,
    visible_to_student_query,
)

admin_router = APIRouter(
    prefix="/admin/notifications",
    tags=["Admin Notifications"],
    dependencies=[Depends(get_current_admin)],
)
router = APIRouter(prefix="/notifications", tags=["Notifications"])


class AnnouncementIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    message: str = Field(min_length=1, max_length=20000)
    audience_type: Literal["students", "organizations", "level", "group"] = "students"
    audience_value: Optional[str] = None
    visible_from: Optional[date] = None
    visible_until: Optional[date] = None
    send_email: bool = False

    @model_validator(mode="after")
    def _dates(self):
        if self.visible_from and self.visible_until and self.visible_until < self.visible_from:
            raise ValueError("“Visible until” can't be before “Visible from”")
        return self


class StatusIn(BaseModel):
    status: Literal["live", "hidden"]


def _oid(value: str) -> ObjectId:
    if not ObjectId.is_valid(value):
        raise HTTPException(status_code=400, detail="Invalid notification ID")
    return ObjectId(value)


async def _serialize(doc: dict, labels: Optional[dict] = None) -> dict:
    aud = doc["audience"]
    key = (aud["type"], aud.get("value"))
    if labels is not None and key in labels:
        label = labels[key]
    else:
        label = await audience_label(*key)
        if labels is not None:
            labels[key] = label
    return {
        "id": str(doc["_id"]),
        "title": doc["title"],
        "message": doc["message"],
        "audience_type": aud["type"],
        "audience_value": aud.get("value"),
        "audience": label,
        "visible_from": doc.get("visible_from"),
        "visible_until": doc.get("visible_until"),
        "status": doc.get("status", "live"),
        "state": state_of(doc),
        "send_email": bool(doc.get("send_email")),
        "email_sent": bool(doc.get("email_started_at")),
        "email_stats": doc.get("email_stats"),
        "created_at": doc.get("created_at"),
    }


async def _body(payload: AnnouncementIn) -> dict:
    try:
        value = await validate_audience(payload.audience_type, payload.audience_value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    message = sanitize_html(payload.message).strip()
    if not strip_tags(message).strip() and "<img" not in message:
        raise HTTPException(status_code=400, detail="Write a message")
    return {
        "title": payload.title.strip(),
        "message": message,
        "audience": {"type": payload.audience_type, "value": value},
        "visible_from": parse_day(payload.visible_from),
        "visible_until": parse_day(payload.visible_until),
        "send_email": payload.send_email,
    }


# ── Admin ─────────────────────────────────────────────────────────────────────

@admin_router.get("/meta")
async def meta():
    return {"audience_types": list(AUDIENCE_TYPES), "levels": LEVEL_NAMES}


@admin_router.get("")
async def list_announcements(q: Optional[str] = Query(None, max_length=100)):
    query: dict = {}
    if q and q.strip():
        query["title"] = {"$regex": re.escape(q.strip()), "$options": "i"}
    labels: dict = {}
    return [await _serialize(d, labels) async for d in db.announcements.find(query).sort("_id", -1).limit(500)]


@admin_router.post("", status_code=201)
async def create_announcement(payload: AnnouncementIn, background: BackgroundTasks, admin: dict = Depends(get_current_admin)):
    doc = await _body(payload)
    now = datetime.now(timezone.utc).isoformat()
    doc.update(status="live", email_started_at=None, created_at=now, updated_at=now, created_by=admin.get("user_id"))
    doc["_id"] = (await db.announcements.insert_one(doc)).inserted_id
    if doc["send_email"]:
        background.add_task(send_announcement_email, doc["_id"])
    return await _serialize(doc)


@admin_router.get("/{announcement_id}")
async def get_announcement(announcement_id: str):
    doc = await db.announcements.find_one({"_id": _oid(announcement_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Notification not found")
    return await _serialize(doc)


@admin_router.put("/{announcement_id}")
async def update_announcement(announcement_id: str, payload: AnnouncementIn, background: BackgroundTasks):
    oid = _oid(announcement_id)
    if not await db.announcements.find_one({"_id": oid}, {"_id": 1}):
        raise HTTPException(status_code=404, detail="Notification not found")
    changes = await _body(payload)
    changes["updated_at"] = datetime.now(timezone.utc).isoformat()
    await db.announcements.update_one({"_id": oid}, {"$set": changes})
    if changes["send_email"]:
        background.add_task(send_announcement_email, oid)  # no-op if it was already emailed
    return await _serialize(await db.announcements.find_one({"_id": oid}))


@admin_router.patch("/{announcement_id}/status")
async def set_status(announcement_id: str, payload: StatusIn):
    oid = _oid(announcement_id)
    result = await db.announcements.update_one({"_id": oid}, {"$set": {"status": payload.status}})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Notification not found")
    return await _serialize(await db.announcements.find_one({"_id": oid}))


@admin_router.post("/{announcement_id}/send-email")
async def send_now(announcement_id: str, background: BackgroundTasks):
    oid = _oid(announcement_id)
    doc = await db.announcements.find_one({"_id": oid}, {"email_started_at": 1})
    if not doc:
        raise HTTPException(status_code=404, detail="Notification not found")
    if doc.get("email_started_at"):
        raise HTTPException(status_code=400, detail="This notification has already been emailed")
    background.add_task(send_announcement_email, oid)
    return {"message": "Sending emails now"}


@admin_router.delete("/{announcement_id}")
async def delete_announcement(announcement_id: str):
    result = await db.announcements.delete_one({"_id": _oid(announcement_id)})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Notification not found")
    return {"message": "Notification deleted"}


# ── Students / organizations ──────────────────────────────────────────────────

@router.get("/active")
async def active_for_me(token: dict = Depends(get_current_user)):
    """Announcements this signed-in student or organization should see today."""
    today = today_utc()
    role = token.get("role")
    if role == "organization":
        query = {
            "status": {"$ne": "hidden"},
            "audience.type": "organizations",
            "$and": [
                {"$or": [{"visible_from": None}, {"visible_from": {"$lte": today}}]},
                {"$or": [{"visible_until": None}, {"visible_until": {"$gte": today}}]},
            ],
        }
    elif role == "student":
        user_id = token.get("user_id", "")
        student = await db.users.find_one({"_id": ObjectId(user_id)}, {"student_id": 1, "year_group": 1}) if ObjectId.is_valid(user_id) else None
        if not student:
            return []
        group_ids = [str(g) for g in await db.groups.distinct("_id", {"student_ids": student.get("student_id")})]
        query = visible_to_student_query(student, group_ids, today)
    else:
        return []
    items = await db.announcements.find(query).sort("_id", -1).limit(50).to_list(50)
    return [
        {"id": str(d["_id"]), "title": d["title"], "message": d["message"], "visible_until": d.get("visible_until")}
        for d in items
    ]
