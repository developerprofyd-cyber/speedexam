"""
Admin-managed registration "sessions" (intakes) — e.g. "October", "April".

Shown to solo students on the registration form (they pick which intake they're
joining) and to admins when creating a quiz (target students by the intake they
registered under). See app/models/session.py for the shape.
"""

import re
from datetime import datetime

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query

from app.core.security import get_current_admin
from app.database.mongodb import db
from app.models.session import (
    RegistrationSessionCreate,
    RegistrationSessionUpdate,
)

router = APIRouter(prefix="/sessions", tags=["Registration Sessions"])

DEFAULT_SESSION_LABEL = "October"


def _serialize(doc: dict) -> dict:
    return {
        "id": str(doc["_id"]),
        "label": doc["label"],
        "is_active": doc.get("is_active", True),
        "created_at": doc.get("created_at"),
    }


async def _ensure_default_session() -> None:
    """First run: seed the default 'October' intake so registration never shows an empty list."""
    if await db.registration_sessions.count_documents({}) == 0:
        await db.registration_sessions.insert_one({
            "label": DEFAULT_SESSION_LABEL,
            "is_active": True,
            "created_at": datetime.utcnow(),
        })


@router.get("/")
async def list_sessions(active_only: bool = Query(True)):
    """
    Public. The registration form calls this with active_only=true (default).
    Admin screens pass active_only=false to see + manage every intake ever created.
    """
    await _ensure_default_session()
    query = {"is_active": True} if active_only else {}
    sessions = [
        _serialize(doc)
        async for doc in db.registration_sessions.find(query).sort("created_at", 1)
    ]
    return sessions


@router.post("/", status_code=201)
async def create_session(
    payload: RegistrationSessionCreate,
    admin: dict = Depends(get_current_admin),
):
    label = payload.label.strip()
    if not label:
        raise HTTPException(status_code=400, detail="Label is required")

    existing = await db.registration_sessions.find_one(
        {"label": {"$regex": f"^{re.escape(label)}$", "$options": "i"}}
    )
    if existing:
        raise HTTPException(status_code=400, detail="A session with this label already exists")

    doc = {"label": label, "is_active": payload.is_active, "created_at": datetime.utcnow()}
    result = await db.registration_sessions.insert_one(doc)
    doc["_id"] = result.inserted_id
    return _serialize(doc)


@router.patch("/{session_id}")
async def update_session(
    session_id: str,
    payload: RegistrationSessionUpdate,
    admin: dict = Depends(get_current_admin),
):
    if not ObjectId.is_valid(session_id):
        raise HTTPException(status_code=400, detail="Invalid session id")

    update = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None}
    if "label" in update:
        update["label"] = update["label"].strip()
    if not update:
        raise HTTPException(status_code=400, detail="No changes supplied")

    current = await db.registration_sessions.find_one({"_id": ObjectId(session_id)})
    if not current:
        raise HTTPException(status_code=404, detail="Session not found")

    old_label = current.get("label")
    new_label = update.get("label")
    if new_label and new_label != old_label:
        clash = await db.registration_sessions.find_one({
            "label": {"$regex": f"^{re.escape(new_label)}$", "$options": "i"},
            "_id": {"$ne": ObjectId(session_id)},
        })
        if clash:
            raise HTTPException(status_code=400, detail="A session with this label already exists")

    await db.registration_sessions.update_one(
        {"_id": ObjectId(session_id)}, {"$set": update}
    )

    if new_label and old_label and new_label != old_label:
        # Students and quiz assignments store the label itself.
        await db.users.update_many(
            {"role": "student", "session": old_label}, {"$set": {"session": new_label}}
        )
        await db.quiz_assignments.update_many(
            {"session_filter": old_label}, {"$set": {"session_filter": new_label}}
        )
        await db.quiz_assignments.update_many(
            {"target_type": "session", "target_ids": old_label},
            {"$set": {"target_ids.$": new_label}},
        )
        await db.quizzes.update_many({"session": old_label}, {"$set": {"session": new_label}})

    doc = await db.registration_sessions.find_one({"_id": ObjectId(session_id)})
    return _serialize(doc)


@router.delete("/{session_id}")
async def delete_session(session_id: str, admin: dict = Depends(get_current_admin)):
    if not ObjectId.is_valid(session_id):
        raise HTTPException(status_code=400, detail="Invalid session id")
    result = await db.registration_sessions.delete_one({"_id": ObjectId(session_id)})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Session not found")
    return {"message": "Session deleted"}
