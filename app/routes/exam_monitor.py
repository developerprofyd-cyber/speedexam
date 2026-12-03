"""
Admin Exam Monitor APIs (the SpeedExam-style monitoring screen).

  GET  /admin/exam-monitor                      list view: status counts +
                                                attempt cards + recent activity
  GET  /admin/exam-monitor/activity             recent tab-leave / return feed
  GET  /admin/exam-monitor/attempts/{id}        one attempt in full detail
  POST /admin/exam-monitor/attempts/{id}/terminate   end a live attempt

Chat View (proctor <-> student, see services/exam_chat.py):
  GET  /admin/exam-monitor/chat                 conversations + unread counts
  GET  /admin/exam-monitor/chat/{attempt_id}    thread (?after=<message id>)
  POST /admin/exam-monitor/chat/{attempt_id}    message one student
  POST /admin/exam-monitor/chat/broadcast       message everyone taking a quiz

The page polls the list endpoint (the UI shows "monitor will be updated in N
seconds"), so it is one round trip for everything on screen. Statuses are
derived in `services/exam_monitor.py`, not stored. Admin only.
"""

from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from app.core.security import get_current_admin
from app.database.mongodb import db
from app.services.exam_chat import (
    SENDER_ADMIN,
    admin_display_name,
    clean_text,
    fetch_thread,
    message_doc,
    serialize_message,
    thread_summaries,
)
from app.services.exam_builder import candidate_questions
from app.services.exam_monitor import (
    ALL_STATUSES,
    STATUS_FINISHED,
    STATUS_TAKING,
    attempt_status,
    client_label,
    count_answered,
    iso,
    now_utc,
    range_start,
)

router = APIRouter(
    prefix="/admin/exam-monitor",
    tags=["Admin Exam Monitor"],
)

# Hard cap on attempts scanned per request; the monitor is a live view, not a report.
MAX_ATTEMPTS = 2000


class TerminateRequest(BaseModel):
    reason: Optional[str] = None


class ChatSend(BaseModel):
    text: str


class ChatBroadcast(BaseModel):
    text: str
    quiz_id: Optional[str] = None  # omit = every student currently taking any quiz


# ── Helpers ───────────────────────────────────────────────────────────────────

async def _lookups(attempts: list[dict]) -> tuple[dict, dict, dict]:
    """Batch-load students, quizzes (title + question count) and submissions."""
    student_ids = list({a["student_id"] for a in attempts})
    quiz_ids = list({a["quiz_id"] for a in attempts})

    students = {}
    if student_ids:
        async for u in db.users.find(
            {"student_id": {"$in": student_ids}},
            {"student_id": 1, "name": 1, "year_group": 1, "organization_id": 1},
        ):
            students[u["student_id"]] = u

    quizzes = {}
    valid_quiz_ids = [ObjectId(q) for q in quiz_ids if ObjectId.is_valid(q)]
    if valid_quiz_ids:
        pipeline = [
            {"$match": {"_id": {"$in": valid_quiz_ids}}},
            {"$project": {
                "title": 1,
                "total_questions": {"$ifNull": ["$question_count", {"$size": {"$ifNull": ["$questions", []]}}]},
            }},
        ]
        async for q in db.quizzes.aggregate(pipeline):
            quizzes[str(q["_id"])] = q

    submissions = {}
    if student_ids and quiz_ids:
        async for s in db.submissions.find(
            {"quiz_id": {"$in": quiz_ids}, "student_id": {"$in": student_ids}},
            {"quiz_id": 1, "student_id": 1, "score": 1, "percentage": 1,
             "time_taken": 1, "submitted_at": 1},
        ):
            submissions[(s["quiz_id"], s["student_id"])] = s

    return students, quizzes, submissions


def _card(attempt: dict, status: str, students: dict, quizzes: dict, submissions: dict) -> dict:
    student = students.get(attempt["student_id"]) or {}
    quiz = quizzes.get(attempt["quiz_id"]) or {}
    sub = submissions.get((attempt["quiz_id"], attempt["student_id"]))
    finished_at = attempt.get("submitted_at") if status == STATUS_FINISHED else None
    return {
        "attempt_id": str(attempt["_id"]),
        "quiz_id": attempt["quiz_id"],
        "student_id": attempt["student_id"],
        "student_name": student.get("name") or (sub or {}).get("student_name"),
        "year_group": student.get("year_group"),
        "quiz_title": quiz.get("title"),
        "status": status,
        "answered": count_answered(attempt),
        "total_questions": quiz.get("total_questions", 0),
        "warnings": attempt.get("warnings", 0),
        "started_at": iso(attempt.get("started_at")),
        "last_activity_at": iso(attempt.get("last_activity_at")),
        "finished_at": iso(finished_at or (sub or {}).get("submitted_at")),
        "terminated_at": iso(attempt.get("terminated_at")),
        "ip_address": attempt.get("ip_address"),
        "platform": attempt.get("platform"),
        "browser": attempt.get("browser"),
        "browser_version": attempt.get("browser_version"),
        "client_label": client_label(attempt),   # "Chrome (151.0.0.0) on Android"
        # Only meaningful once finished
        "percentage": sub.get("percentage") if sub else None,
        "score": sub.get("score") if sub else None,
    }


def _timeline(attempt: dict, card: dict) -> list[dict]:
    """The right-hand panel of Chat View: Exam Started (with browser/platform + IP),
    then Exam Finished / Exam Terminated once that has happened."""
    steps = [{
        "event": "started",
        "title": "Exam Started",
        "at": card["started_at"],
        "client": card["client_label"],
        "ip_address": card["ip_address"],
    }]
    if card["status"] == STATUS_FINISHED and card["finished_at"]:
        steps.append({"event": "finished", "title": "Exam Finished", "at": card["finished_at"]})
    elif card["status"] == "terminated":
        steps.append({
            "event": "terminated",
            "title": "Exam Terminated",
            "at": card["terminated_at"],
            "reason": attempt.get("terminated_reason"),
        })
    return steps


def _activity_row(e: dict) -> dict:
    return {
        "id": str(e["_id"]),
        "attempt_id": e.get("attempt_id"),
        "quiz_id": e.get("quiz_id"),
        "student_id": e.get("student_id"),
        "student_name": e.get("student_name"),
        "event": e.get("event"),  # "left" (red down arrow) | "returned" (green up arrow)
        "at": iso(e.get("at")),
    }


async def _recent_activity(since, limit: int, quiz_id: Optional[str] = None) -> list[dict]:
    query: dict = {}
    if since:
        query["at"] = {"$gte": since}
    if quiz_id:
        query["quiz_id"] = quiz_id
    cursor = db.attempt_activity.find(query).sort("at", -1).limit(limit)
    return [_activity_row(e) async for e in cursor]


# ── List view ─────────────────────────────────────────────────────────────────

@router.get("")
async def exam_monitor(
    range: str = Query("30d", pattern="^(today|7d|30d|all)$"),
    status: Optional[str] = Query(None, description="taking | finished | dropped | terminated"),
    quiz_id: Optional[str] = Query(None),
    search: Optional[str] = Query(None, description="Student name / id or quiz title"),
    activity_limit: int = Query(10, ge=0, le=100),
    _: dict = Depends(get_current_admin),
):
    """
    Everything the monitor list view shows in one response:
    `counts` (All Attempts / Taking / Finished / Dropped / Terminated, always
    for the whole range so the tabs stay stable), `attempts` (newest first,
    optionally filtered by `status` and `search`) and `recent_activity`.
    """
    if status and status not in ALL_STATUSES:
        raise HTTPException(status_code=400, detail=f"status must be one of {', '.join(ALL_STATUSES)}")

    query: dict = {}
    since = range_start(range)
    if since:
        query["started_at"] = {"$gte": since}
    if quiz_id:
        query["quiz_id"] = quiz_id

    attempts = await db.quiz_attempts.find(query).sort("started_at", -1).limit(MAX_ATTEMPTS).to_list(MAX_ATTEMPTS)

    now = now_utc()
    statuses = [attempt_status(a, now) for a in attempts]
    counts = {"all": len(attempts), **{s: 0 for s in ALL_STATUSES}}
    for s in statuses:
        counts[s] += 1

    selected = [(a, s) for a, s in zip(attempts, statuses) if not status or s == status]
    students, quizzes, submissions = await _lookups([a for a, _ in selected])
    cards = [_card(a, s, students, quizzes, submissions) for a, s in selected]

    if search and search.strip():
        needle = search.strip().lower()
        cards = [
            c for c in cards
            if needle in (c["student_name"] or "").lower()
            or needle in (c["student_id"] or "").lower()
            or needle in (c["quiz_title"] or "").lower()
        ]

    return {
        "range": range,
        "server_time": iso(now),
        "counts": counts,
        "attempts": cards,
        "recent_activity": await _recent_activity(since, activity_limit, quiz_id) if activity_limit else [],
    }


@router.get("/activity")
async def exam_monitor_activity(
    range: str = Query("30d", pattern="^(today|7d|30d|all)$"),
    quiz_id: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    _: dict = Depends(get_current_admin),
):
    """The Recent Activity feed on its own (longer than the list view's)."""
    return {"activity": await _recent_activity(range_start(range), limit, quiz_id)}


# ── Attempt detail ────────────────────────────────────────────────────────────

def _oid_or_400(attempt_id: str) -> ObjectId:
    if not ObjectId.is_valid(attempt_id):
        raise HTTPException(status_code=400, detail="Invalid Attempt ID format")
    return ObjectId(attempt_id)


@router.get("/attempts/{attempt_id}")
async def attempt_detail(attempt_id: str, _: dict = Depends(get_current_admin)):
    attempt = await db.quiz_attempts.find_one({"_id": _oid_or_400(attempt_id)})
    if not attempt:
        raise HTTPException(status_code=404, detail="Attempt not found")

    quiz_doc = await db.quizzes.find_one({"_id": ObjectId(attempt["quiz_id"])}) if ObjectId.is_valid(attempt.get("quiz_id", "")) else None

    status = attempt_status(attempt)
    students, quizzes, submissions = await _lookups([attempt])
    card = _card(attempt, status, students, quizzes, submissions)
    card.update({
        "timeline": _timeline(attempt, card),
        "current_question_index": attempt.get("current_question_index", 0),
        "time_spent": attempt.get("time_spent", 0),
        "timer_mode": attempt.get("timer_mode", "none"),
        "user_agent": attempt.get("user_agent"),
        "terminated_reason": attempt.get("terminated_reason"),
        "question_ids": [q.get("id") for q in candidate_questions(quiz_doc, attempt["student_id"])] if quiz_doc else [],
        "answers": attempt.get("answers", []),
    })
    events = db.attempt_activity.find({"attempt_id": attempt_id}).sort("at", -1).limit(200)
    card["activity"] = [_activity_row(e) async for e in events]
    return card


# ── Chat View ─────────────────────────────────────────────────────────────────

async def _get_attempt_or_404(attempt_id: str) -> dict:
    attempt = await db.quiz_attempts.find_one({"_id": _oid_or_400(attempt_id)})
    if not attempt:
        raise HTTPException(status_code=404, detail="Attempt not found")
    return attempt


@router.get("/chat")
async def chat_conversations(
    range: str = Query("30d", pattern="^(today|7d|30d|all)$"),
    status: Optional[str] = Query(None, description="taking | finished | dropped | terminated"),
    quiz_id: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    only_with_messages: bool = Query(False),
    _: dict = Depends(get_current_admin),
):
    """
    Chat View sidebar: one row per attempt (same cards as the list view) with
    its chat summary. Threads with unread student messages come first, then by
    most recent message, then newest attempt.
    """
    if status and status not in ALL_STATUSES:
        raise HTTPException(status_code=400, detail=f"status must be one of {', '.join(ALL_STATUSES)}")

    query: dict = {}
    since = range_start(range)
    if since:
        query["started_at"] = {"$gte": since}
    if quiz_id:
        query["quiz_id"] = quiz_id

    attempts = await db.quiz_attempts.find(query).sort("started_at", -1).limit(MAX_ATTEMPTS).to_list(MAX_ATTEMPTS)
    now = now_utc()
    selected = [(a, attempt_status(a, now)) for a in attempts]
    selected = [(a, s) for a, s in selected if not status or s == status]

    students, quizzes, submissions = await _lookups([a for a, _ in selected])
    summaries = await thread_summaries([str(a["_id"]) for a, _ in selected])

    rows = []
    for a, s in selected:
        card = _card(a, s, students, quizzes, submissions)
        summary = summaries.get(card["attempt_id"])
        card["last_message"] = summary["last_message"] if summary else None
        card["unread_from_student"] = summary["unread_from_student"] if summary else 0
        card["total_messages"] = summary["total_messages"] if summary else 0
        rows.append(card)

    if only_with_messages:
        rows = [r for r in rows if r["total_messages"]]
    if search and search.strip():
        needle = search.strip().lower()
        rows = [
            r for r in rows
            if needle in (r["student_name"] or "").lower()
            or needle in (r["student_id"] or "").lower()
            or needle in (r["quiz_title"] or "").lower()
        ]

    # Stable multi-key sort: newest attempt, then last message, then unread first.
    rows.sort(key=lambda r: r["started_at"] or "", reverse=True)
    rows.sort(key=lambda r: (r["last_message"] or {}).get("at") or "", reverse=True)
    rows.sort(key=lambda r: r["unread_from_student"] > 0, reverse=True)

    return {
        "server_time": iso(now),
        "total_unread": sum(r["unread_from_student"] for r in rows),
        "conversations": rows,
    }


@router.post("/chat/broadcast")
async def chat_broadcast(payload: ChatBroadcast, admin: dict = Depends(get_current_admin)):
    """
    Send one announcement to every student currently *taking* (in progress and
    active, so dropped students aren't spammed) — optionally limited to one quiz.
    It lands in each student's own thread, flagged `broadcast: true`.
    """
    text = clean_text(payload.text)
    query: dict = {"status": "in_progress"}
    if payload.quiz_id:
        query["quiz_id"] = payload.quiz_id

    now = now_utc()
    targets = [a async for a in db.quiz_attempts.find(query) if attempt_status(a, now) == STATUS_TAKING]
    if not targets:
        return {"message": "No students are currently taking an exam", "sent": 0}

    students, _q, _s = await _lookups(targets)
    admin_name = await admin_display_name(admin)
    docs = [
        message_doc(a, (students.get(a["student_id"]) or {}).get("name"), SENDER_ADMIN, text,
                    broadcast=True, admin_name=admin_name)
        for a in targets
    ]
    await db.attempt_chat.insert_many(docs)
    return {"message": "Broadcast sent", "sent": len(docs)}


@router.get("/chat/{attempt_id}")
async def chat_thread(
    attempt_id: str,
    after: Optional[str] = Query(None, description="Last message id already held; returns only newer ones"),
    _: dict = Depends(get_current_admin),
):
    """A thread, oldest first. Fetching marks the student's messages as read."""
    attempt = await _get_attempt_or_404(attempt_id)
    students, quizzes, submissions = await _lookups([attempt])
    card = _card(attempt, attempt_status(attempt), students, quizzes, submissions)
    return {
        # Header (name + quiz), "Attempts 20 / 20" bar (answered / total_questions)
        # and the Exam Started / Finished timeline all come from here.
        "attempt": card,
        "timeline": _timeline(attempt, card),
        "messages": await fetch_thread(attempt_id, reader=SENDER_ADMIN, after=after),
    }


@router.post("/chat/{attempt_id}")
async def chat_send(attempt_id: str, payload: ChatSend, admin: dict = Depends(get_current_admin)):
    """Message a student. Only while their attempt is still in progress."""
    attempt = await _get_attempt_or_404(attempt_id)
    if attempt.get("status") != "in_progress":
        raise HTTPException(status_code=400, detail="This attempt is no longer in progress")

    text = clean_text(payload.text)
    students, _q, _s = await _lookups([attempt])
    doc = message_doc(attempt, (students.get(attempt["student_id"]) or {}).get("name"), SENDER_ADMIN, text,
                      admin_name=await admin_display_name(admin))
    result = await db.attempt_chat.insert_one(doc)
    doc["_id"] = result.inserted_id
    return {"message": serialize_message(doc)}


# ── Terminate ─────────────────────────────────────────────────────────────────

@router.post("/attempts/{attempt_id}/terminate")
async def terminate_attempt(
    attempt_id: str,
    payload: TerminateRequest,
    admin: dict = Depends(get_current_admin),
):
    """
    End a live attempt. The student's next autosave/submit is rejected and
    they cannot start the quiz again (see quiz_attempts.start_attempt).
    Only in-progress attempts can be terminated.
    """
    result = await db.quiz_attempts.update_one(
        {"_id": _oid_or_400(attempt_id), "status": "in_progress"},
        {"$set": {
            "status": "terminated",
            "terminated_at": now_utc(),
            "terminated_by": admin.get("user_id"),
            "terminated_reason": (payload.reason or "").strip()[:500] or None,
        }},
    )
    if result.matched_count == 0:
        exists = await db.quiz_attempts.find_one({"_id": ObjectId(attempt_id)}, {"status": 1})
        if not exists:
            raise HTTPException(status_code=404, detail="Attempt not found")
        raise HTTPException(status_code=400, detail="Only in-progress attempts can be terminated")
    return {"message": "Attempt terminated", "attempt_id": attempt_id, "status": "terminated"}
