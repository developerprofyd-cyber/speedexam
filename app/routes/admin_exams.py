"""
Admin exams — the "Exams" tab (list + Create New Exam form + row menu).

  GET    /admin/exams/meta                 choices for the form
  GET    /admin/exams                      table rows (search, paging)
  POST   /admin/exams                      create from the form
  GET    /admin/exams/{id}                 the exam as the form fills it in (for Edit)
  PUT    /admin/exams/{id}                 save the form again
  DELETE /admin/exams/{id}
  POST   /admin/exams/{id}/duplicate
  POST   /admin/exams/{id}/end             End Exam: close it now and stop attempts under way
  POST   /admin/exams/{id}/clear-history   remove every result and attempt
  POST   /admin/exams/{id}/regenerate-link new public link (exams assigned to Links)
  PUT    /admin/exams/{id}/ip-restriction  Add IP Restriction
  GET    /admin/exams/{id}/history         Exam History tab
  GET    /admin/exams/{id}/merit-list      Merit List tab
  GET    /public/exams/{token}             what a shared link shows before sign-in

An exam is a `quizzes` document (see services/exam_builder.py), so everything on the
student side keeps working. The older /quizzes routes are untouched.
"""

import ipaddress
import re
from datetime import datetime, timezone
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from pymongo.errors import DuplicateKeyError

from app.core.security import get_current_admin
from app.database.mongodb import db
from app.models.exam import ExamCreate, ExamSettings
from app.services.exam_builder import (
    EXAM_TYPES,
    FORM_ASSIGNED_BY,
    build_quiz_fields,
    duration_label,
    new_public_token,
    summarize,
    sync_assignments,
    validate_audience,
)

router = APIRouter(
    prefix="/admin/exams",
    tags=["Admin Exams"],
    dependencies=[Depends(get_current_admin)],
)
public_router = APIRouter(prefix="/public/exams", tags=["Public exam links"])


# ── Helpers ───────────────────────────────────────────────────────────────────

def _oid(exam_id: str) -> ObjectId:
    if not ObjectId.is_valid(exam_id):
        raise HTTPException(status_code=400, detail="Invalid exam ID")
    return ObjectId(exam_id)


async def _exam_or_404(exam_id: str) -> dict:
    quiz = await db.quizzes.find_one({"_id": _oid(exam_id)})
    if not quiz:
        raise HTTPException(status_code=404, detail="Exam not found")
    return quiz


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


async def _admin_name(admin: dict) -> Optional[str]:
    uid = admin.get("user_id", "")
    if ObjectId.is_valid(uid):
        u = await db.users.find_one({"_id": ObjectId(uid)}, {"name": 1})
        if u and u.get("name"):
            return u["name"]
    return "Admin"


async def _attempt_counts(quiz_ids: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    if quiz_ids:
        async for row in db.submissions.aggregate([
            {"$match": {"quiz_id": {"$in": quiz_ids}}},
            {"$group": {"_id": "$quiz_id", "n": {"$sum": 1}}},
        ]):
            out[row["_id"]] = row["n"]
    return out


async def _detail(quiz: dict) -> dict:
    """The exam in the shape of the form, plus read-only extras."""
    qid = str(quiz["_id"])
    assignments = [a async for a in db.quiz_assignments.find({"quiz_id": qid, "assigned_by": FORM_ASSIGNED_BY})]
    groups = [i for a in assignments if a.get("target_type") == "group" for i in a.get("target_ids", [])]
    candidates = [i for a in assignments if a.get("target_type") == "individual" for i in a.get("target_ids", [])]
    stored = quiz.get("settings") or {}
    known = {k: v for k, v in stored.items() if k in ExamSettings.model_fields}
    picking = quiz.get("question_picking") or "manual"
    form = {
        "name": quiz.get("title"),
        "description": quiz.get("description"),
        "duration": quiz.get("duration_input") or (
            "untimed" if (quiz.get("timer_mode") or "none") == "none" else duration_label(quiz)
        ),
        "question_seconds": quiz.get("question_seconds"),
        "negative_marks": quiz.get("negative_marking") or {"mode": "none", "percent": None},
        "question_picking": picking,
        "allow_early_submit": stored.get("allowEarlySubmit", True),
        "availability": quiz.get("availability") or ("specific" if quiz.get("access_opens") else "always"),
        "access_opens": quiz.get("access_opens"),
        "access_closes": quiz.get("access_closes"),
        "daily_slot": quiz.get("daily_slot") or {"enabled": False, "start": "09:00", "end": "17:00", "timezone": "UTC"},
        "show_countdown": stored.get("show_countdown", True),
        "assign_to": quiz.get("assign_to") or "groups",
        "group_ids": groups,
        "candidate_ids": candidates,
        "series_id": quiz.get("series_id"),
        "level": quiz.get("level"),
        "session": quiz.get("session"),
        "question_ids": [q.get("id") for q in quiz.get("questions") or []] if picking == "manual" else [],
        "pick_rules": quiz.get("pick_rules") or [],
        "section_attempt_limit": bool(quiz.get("section_attempt_limit")),
        "price": quiz.get("price") or {"type": "free", "amount": None, "currency": "USD"},
        "settings": ExamSettings(**known).model_dump(),
    }
    attempts = await db.submissions.count_documents({"quiz_id": qid})
    return {
        "id": qid,
        "form": form,
        "attempts": attempts,
        "questions_in_pool": len(quiz.get("questions") or []),
        "question_count": quiz.get("question_count"),
        "public_token": quiz.get("public_token"),
        "allowed_ips": quiz.get("allowed_ips") or [],
        "created_by": quiz.get("created_by_name"),
        "created_at": quiz["created_at"].isoformat() + "Z" if isinstance(quiz.get("created_at"), datetime) else quiz.get("created_at"),
        "ended_at": quiz.get("ended_at"),
    }


# ── Meta & list ───────────────────────────────────────────────────────────────

@router.get("/meta")
async def meta():
    """Dropdown contents for the Create New Exam form."""
    durations = [f"00:{m:02d}" for m in range(1, 61)] + [
        "01:05", "01:10", "01:15", "01:20", "01:25", "01:30", "01:35", "01:40", "01:45", "01:50",
        "01:55", "02:00", "02:15", "02:30", "02:45", "03:00", "03:30", "04:00", "04:30",
    ]
    return {
        "durations": durations + ["untimed", "section", "question"],
        "negative_percentages": [10, 12.5, 20, 25, 26.7, 33, 50, 75, 100],
        "question_picking": ["auto_random", "auto_same", "manual"],
        "usable_question_types": list(EXAM_TYPES),
        "assign_to": ["groups", "links", "series"],
    }


@router.get("")
async def list_exams(
    search: Optional[str] = Query(None, max_length=100),
    assign_to: Optional[str] = Query(None, pattern="^(groups|links|series)$"),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
):
    query: dict = {}
    if search and search.strip():
        query["title"] = {"$regex": re.escape(search.strip()), "$options": "i"}
    if assign_to:
        # Older exams have no assign_to; they behave as "groups".
        query["assign_to"] = assign_to if assign_to != "groups" else {"$in": ["groups", None]}
    total = await db.quizzes.count_documents(query)
    quizzes = await db.quizzes.find(query, {"questions": 0}).sort("_id", -1).skip(skip).limit(limit).to_list(limit)
    # `questions` is left out of the projection, so the count comes from question_count when stored.
    counts = await _attempt_counts([str(q["_id"]) for q in quizzes])
    sizes: dict[str, int] = {}
    legacy = [q["_id"] for q in quizzes if q.get("question_count") is None]
    if legacy:
        async for row in db.quizzes.aggregate([
            {"$match": {"_id": {"$in": legacy}}},
            {"$project": {"n": {"$size": {"$ifNull": ["$questions", []]}}}},
        ]):
            sizes[str(row["_id"])] = row["n"]
    items = []
    for q in quizzes:
        qid = str(q["_id"])
        row = summarize(q, counts.get(qid, 0), q.get("created_by_name"))
        if q.get("question_count") is None:
            row["questions"] = sizes.get(qid, 0)
        items.append(row)
    return {"items": items, "total": total, "skip": skip, "limit": limit}


# ── Create / read / update / delete ───────────────────────────────────────────

async def _prepare(exam: ExamCreate) -> tuple[dict, list[str], list[str]]:
    groups, candidates = await validate_audience(exam)
    fields = await build_quiz_fields(exam)
    fields["duration_input"] = exam.duration
    fields["question_seconds"] = exam.question_seconds
    return fields, groups, candidates


@router.post("", status_code=201)
async def create_exam(exam: ExamCreate, admin: dict = Depends(get_current_admin)):
    fields, groups, candidates = await _prepare(exam)
    doc = {
        **fields,
        "created_at": datetime.utcnow(),
        "created_by": admin.get("user_id"),
        "created_by_name": await _admin_name(admin),
        # Results stay hidden from candidates until an admin releases them (same as quizzes).
        "results_released": False,
        "results_release_at": None,
        "results_audience": "both",
    }
    if exam.assign_to == "links":
        doc["public_token"] = new_public_token()
    quiz_id = str((await db.quizzes.insert_one(doc)).inserted_id)
    await sync_assignments(quiz_id, groups, candidates, doc["level"], doc["session"], exam.assign_to)
    return await _detail(await _exam_or_404(quiz_id))


@router.get("/{exam_id}")
async def get_exam(exam_id: str):
    return await _detail(await _exam_or_404(exam_id))


@router.put("/{exam_id}")
async def update_exam(exam_id: str, exam: ExamCreate):
    old = await _exam_or_404(exam_id)
    fields, groups, candidates = await _prepare(exam)
    if exam.assign_to == "links":
        fields["public_token"] = old.get("public_token") or new_public_token()
    else:
        fields["public_token"] = None
    await db.quizzes.update_one({"_id": old["_id"]}, {"$set": {**fields, "updated_at": datetime.utcnow()}})
    await sync_assignments(exam_id, groups, candidates, fields["level"], fields["session"], exam.assign_to)
    out = await _detail(await _exam_or_404(exam_id))
    if out["attempts"]:
        out["warning"] = (
            f"{out['attempts']} candidate(s) have already taken this exam. "
            "Their saved results are not changed by edits to the questions or scoring."
        )
    return out


@router.delete("/{exam_id}")
async def delete_exam(exam_id: str):
    quiz = await _exam_or_404(exam_id)
    await db.quizzes.delete_one({"_id": quiz["_id"]})
    # Same clean-up as DELETE /quizzes/{id}: results are kept (they carry the exam title).
    await db.quiz_assignments.delete_many({"quiz_id": exam_id})
    await db.org_quiz_schedules.delete_many({"quiz_id": exam_id})
    await db.student_quiz_schedules.delete_many({"quiz_id": exam_id})
    await db.quiz_attempts.delete_many({"quiz_id": exam_id, "status": "in_progress"})
    return {"message": "Exam deleted"}


@router.post("/{exam_id}/duplicate", status_code=201)
async def duplicate_exam(exam_id: str, admin: dict = Depends(get_current_admin)):
    src = await _exam_or_404(exam_id)
    assignments = [a async for a in db.quiz_assignments.find({"quiz_id": exam_id, "assigned_by": FORM_ASSIGNED_BY})]
    copy = {k: v for k, v in src.items() if k not in ("_id", "public_token", "ended_at", "allowed_ips", "updated_at")}
    copy.update(
        title=f"Copy of {src.get('title', '')}"[:100],
        created_at=datetime.utcnow(),
        created_by=admin.get("user_id"),
        created_by_name=await _admin_name(admin),
        results_released=False,
        results_release_at=None,
    )
    if copy.get("assign_to") == "links":
        copy["public_token"] = new_public_token()
    new_id = str((await db.quizzes.insert_one(copy)).inserted_id)
    groups = [i for a in assignments if a["target_type"] == "group" for i in a.get("target_ids", [])]
    candidates = [i for a in assignments if a["target_type"] == "individual" for i in a.get("target_ids", [])]
    await sync_assignments(
        new_id, groups, candidates, copy.get("level"), copy.get("session"), copy.get("assign_to", "groups")
    )
    return await _detail(await _exam_or_404(new_id))


# ── Row menu actions ──────────────────────────────────────────────────────────

@router.post("/{exam_id}/end")
async def end_exam(exam_id: str, admin: dict = Depends(get_current_admin)):
    """Close the exam now and stop everyone who is part-way through it."""
    quiz = await _exam_or_404(exam_id)
    now = _now_iso()
    await db.quizzes.update_one({"_id": quiz["_id"]}, {"$set": {"access_closes": now, "ended_at": now}})
    stopped = await db.quiz_attempts.update_many(
        {"quiz_id": exam_id, "status": "in_progress"},
        {"$set": {
            "status": "terminated",
            "terminated_at": datetime.utcnow(),
            "terminated_by": admin.get("user_id"),
            "terminated_reason": "The exam was ended by an administrator",
        }},
    )
    return {"message": "Exam ended", "attempts_stopped": stopped.modified_count, "ended_at": now}


@router.post("/{exam_id}/clear-history")
async def clear_exam_history(exam_id: str):
    quiz = await _exam_or_404(exam_id)
    subs = await db.submissions.delete_many({"quiz_id": exam_id})
    attempts = await db.quiz_attempts.delete_many({"quiz_id": exam_id})
    await db.rankings.delete_many({"quiz_id": exam_id})
    return {
        "message": "Exam history cleared",
        "exam": quiz.get("title"),
        "results_removed": subs.deleted_count,
        "attempts_removed": attempts.deleted_count,
    }


class StudentLinkRequest(BaseModel):
    student_id: str = Field(min_length=1, max_length=100)


@router.post("/{exam_id}/student-link")
async def generate_student_link(exam_id: str, payload: StudentLinkRequest):
    """Create a quiz link that can only be used by the selected student."""
    quiz = await _exam_or_404(exam_id)
    if quiz.get("assign_to") != "links":
        raise HTTPException(status_code=400, detail="Only exams assigned to Links can generate a student link")
    student_id = payload.student_id.strip()
    student = await db.users.find_one({"student_id": student_id, "role": "student"}, {"_id": 1})
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    token = new_public_token()
    await db.quiz_assignments.update_one(
        {"quiz_id": exam_id, "target_type": "individual", "target_ids": student_id},
        {"$setOnInsert": {
            "quiz_id": exam_id,
            "target_type": "individual",
            "target_ids": [student_id],
            "assigned_by": FORM_ASSIGNED_BY,
            "assigned_at": datetime.now(timezone.utc).isoformat(),
        }},
        upsert=True,
    )
    await db.quiz_student_links.insert_one({
        "token": token,
        "quiz_id": exam_id,
        "student_id": student_id,
        "created_at": datetime.now(timezone.utc),
    })
    return {"public_token": token, "student_id": student_id}

@router.post("/{exam_id}/regenerate-link")
async def regenerate_link(exam_id: str):
    quiz = await _exam_or_404(exam_id)
    if quiz.get("assign_to") != "links":
        raise HTTPException(status_code=400, detail="Only exams assigned to Links have a public link")
    token = new_public_token()
    await db.quizzes.update_one({"_id": quiz["_id"]}, {"$set": {"public_token": token}})
    return {"public_token": token}


class IpRestriction(BaseModel):
    allowed_ips: list[str] = Field(default_factory=list, max_length=200)


@router.put("/{exam_id}/ip-restriction")
async def set_ip_restriction(exam_id: str, payload: IpRestriction):
    """Only these addresses / networks (e.g. 203.0.113.0/24) can start the exam. Empty = anyone."""
    quiz = await _exam_or_404(exam_id)
    clean = []
    for raw in payload.allowed_ips:
        entry = raw.strip()
        if not entry:
            continue
        try:
            ipaddress.ip_network(entry, strict=False)
        except ValueError:
            raise HTTPException(status_code=400, detail=f"“{entry}” is not a valid IP address or range")
        clean.append(entry)
    await db.quizzes.update_one({"_id": quiz["_id"]}, {"$set": {"allowed_ips": clean}})
    return {"allowed_ips": clean}


# ── Tabs: history & merit list ────────────────────────────────────────────────

def _iso(value) -> Optional[str]:
    return value.isoformat() + "Z" if isinstance(value, datetime) else value


async def _submission_rows(exam_id: str) -> list[dict]:
    subs = await db.submissions.find({"quiz_id": exam_id}).to_list(5000)
    ids = [s["student_id"] for s in subs]
    groups: dict[str, list[str]] = {}
    if ids:
        async for g in db.groups.find({"student_ids": {"$in": ids}}, {"name": 1, "student_ids": 1}):
            for sid in g.get("student_ids", []):
                groups.setdefault(sid, []).append(g["name"])
    return [
        {
            "id": str(s["_id"]),
            "student_id": s["student_id"],
            "name": s.get("student_name"),
            "groups": groups.get(s["student_id"], []),
            "score": s.get("score"),
            "percentage": s.get("percentage"),
            "time_taken": s.get("time_taken"),
            "warnings": s.get("warnings", 0) or 0,
            "submitted_at": _iso(s.get("submitted_at")),
            "_sort": s.get("submitted_at") or datetime.min,
        }
        for s in subs
    ]


@router.get("/{exam_id}/history")
async def exam_history(exam_id: str):
    quiz = await _exam_or_404(exam_id)
    rows = await _submission_rows(exam_id)
    rows.sort(key=lambda r: r["_sort"], reverse=True)
    for r in rows:
        r.pop("_sort")
    terminated = await db.quiz_attempts.count_documents({"quiz_id": exam_id, "status": "terminated"})
    return {"exam": quiz.get("title"), "items": rows, "total": len(rows), "terminated": terminated}


@router.get("/{exam_id}/merit-list")
async def merit_list(exam_id: str):
    """Best first: higher score, then faster, then earlier submission (the ranking tie-break)."""
    quiz = await _exam_or_404(exam_id)
    rows = await _submission_rows(exam_id)
    rows.sort(key=lambda r: (-(r["score"] or 0), r["time_taken"] if r["time_taken"] is not None else 10**9, r["_sort"]))
    for i, r in enumerate(rows, start=1):
        r["rank"] = i
        r.pop("_sort")
    return {"exam": quiz.get("title"), "items": rows, "total": len(rows)}


# ── Public link ───────────────────────────────────────────────────────────────

@public_router.get("/{token}")
async def public_exam(token: str):
    """What anyone with a shared link sees before signing in: enough to say what the exam is."""
    student_link = await db.quiz_student_links.find_one({"token": token})
    quiz_query = {"_id": _oid(student_link["quiz_id"]), "assign_to": "links"} if student_link else {"public_token": token, "assign_to": "links"}
    quiz = await db.quizzes.find_one(
        quiz_query,
        {"title": 1, "description": 1, "timer_mode": 1, "timer_value": 1, "question_count": 1, "questions": 1,
         "access_opens": 1, "access_closes": 1, "settings.special_instructions": 1, "price": 1},
    )
    if not quiz:
        raise HTTPException(status_code=404, detail="This link is not valid any more")
    now = _now_iso()
    closed = bool(quiz.get("access_closes") and quiz["access_closes"] < now)
    return {
        "exam_id": str(quiz["_id"]),
        "assigned_student_id": student_link.get("student_id") if student_link else None,
        "title": quiz.get("title"),
        "description": quiz.get("description"),
        "duration": duration_label(quiz),
        "questions": quiz.get("question_count") if quiz.get("question_count") is not None else len(quiz.get("questions") or []),
        "opens": quiz.get("access_opens"),
        "closes": quiz.get("access_closes"),
        "closed": closed,
        "instructions": (quiz.get("settings") or {}).get("special_instructions"),
        "price": (quiz.get("price") or {"type": "free"}).get("type"),
    }
