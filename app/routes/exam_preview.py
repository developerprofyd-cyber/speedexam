"""
Admin Exam Preview.

  GET /admin/exam-preview/{quiz_id}?show_answers=false

Everything an admin needs to look over an exam before (or while) students sit
it, in one response: the questions exactly as the quiz page shows them, the
timer and proctoring settings, the access window, who it is assigned to, live
attempt stats, and a list of problems found in the quiz itself (blank options,
bad answer keys, duplicate question ids, ...).

Read-only: it never creates an attempt or a submission, and it does not use the
student flow, so previewing can't consume anyone's one attempt. The answer key
is left out unless `show_answers=true`, so the screen can be shared safely.
"""

from datetime import datetime
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query

from app.core.security import get_current_admin
from app.database.mongodb import db
from app.services.exam_builder import answer_summary, public_question
from app.services.quiz_schedule import parse_utc

router = APIRouter(
    prefix="/admin/exam-preview",
    tags=["Admin Exam Preview"],
    dependencies=[Depends(get_current_admin)],
)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _timer_info(quiz: dict) -> dict:
    mode = quiz.get("timer_mode") or "none"
    try:
        value = int(str(quiz.get("timer_value")).strip())
    except (TypeError, ValueError):
        value = 0

    info = {"mode": mode, "value": value or None, "total_seconds": None,
            "seconds_per_question": None, "display": "No time limit"}
    if mode == "overall" and value > 0:
        info.update(total_seconds=value * 60, display=f"{value} minutes in total")
    elif mode == "per-question" and value > 0:
        info.update(seconds_per_question=value, display=f"{value} seconds per question")
    return info


def _access_status(opens: Optional[datetime], closes: Optional[datetime]) -> str:
    now = datetime.utcnow()
    if opens and now < opens:
        return "upcoming"
    if closes and now > closes:
        return "closed"
    return "open" if (opens or closes) else "always_open"


def _question_view(index: int, q: dict, show_answers: bool) -> dict:
    options = [str(o) for o in (q.get("options") or [])]
    # Same shape the candidate gets (no answer key), plus the numbering.
    view = {**public_question(q), "number": index, "options": options, "marks": q.get("marks", 1)}
    if show_answers and q.get("question_type") not in (None, "mcq"):
        view["answer_text"] = answer_summary(q)
        view["correct_options"] = q.get("correct_options")
        view["pairs"] = q.get("pairs")
        view["correct_value"] = q.get("correct_value")
        view["hotspots"] = q.get("hotspots")
        view["blanks"] = q.get("blanks")
        view["statements"] = q.get("statements")
    elif show_answers:
        raw = str(q.get("correct_answer", "")).strip()
        valid = raw.isdigit() and int(raw) < len(options)
        view["correct_index"] = int(raw) if valid else None
        view["correct_option"] = options[int(raw)] if valid else None
    return view


def _find_issues(quiz: dict, timer: dict, opens, closes, assignment_count: int) -> list[dict]:
    """Problems an admin would want to fix before students see the quiz."""
    issues: list[dict] = []

    def add(severity: str, message: str, number: Optional[int] = None) -> None:
        issues.append({"severity": severity, "question_number": number, "message": message})

    questions = quiz.get("questions") or []
    if not questions:
        add("error", "The quiz has no questions.")

    seen_ids: dict = {}
    for i, q in enumerate(questions, start=1):
        qid = q.get("id")
        if not qid:
            add("error", "Question has no id, so its answer can't be scored.", i)
        elif qid in seen_ids:
            add("error", f"Question id is the same as question {seen_ids[qid]}; scoring matches answers by id.", i)
        else:
            seen_ids[qid] = i

        if not (q.get("text") or "").strip() and not q.get("image_url"):
            add("error", "Question has neither text nor an image.", i)

        if q.get("question_type") not in (None, "mcq"):
            if (q.get("marks", 1) or 0) <= 0:
                add("warning", "Question is worth 0 marks.", i)
            continue                      # the checks below are for single-answer choice questions

        options = [str(o).strip() for o in (q.get("options") or [])]
        if any(not o for o in options):
            add("error", "One or more options are blank.", i)
        if len({o for o in options if o}) < len([o for o in options if o]):
            add("warning", "Two options have identical text, so they can't be told apart when scoring.", i)

        raw = str(q.get("correct_answer", "")).strip()
        if not raw.isdigit() or int(raw) >= len(options):
            add("error", "The correct answer doesn't point at any option.", i)

        if (q.get("marks", 1) or 0) <= 0:
            add("warning", "Question is worth 0 marks.", i)

    if timer["mode"] in ("overall", "per-question") and not timer["value"]:
        add("error", f"Timer mode is '{timer['mode']}' but no timer value is set.")
    if opens and closes and closes <= opens:
        add("error", "The access window closes before it opens.")
    elif closes and closes < datetime.utcnow():
        add("warning", "The access window has already closed.")
    if assignment_count == 0:
        add("warning", "The quiz isn't assigned to anyone yet.")

    return issues


async def _stats(quiz_id: str) -> dict:
    by_status = {"in_progress": 0, "submitted": 0, "terminated": 0}
    async for g in db.quiz_attempts.aggregate([
        {"$match": {"quiz_id": quiz_id}},
        {"$group": {"_id": "$status", "n": {"$sum": 1}}},
    ]):
        by_status[g["_id"]] = g["n"]

    average = None
    async for g in db.submissions.aggregate([
        {"$match": {"quiz_id": quiz_id}},
        {"$group": {"_id": None, "n": {"$sum": 1}, "avg": {"$avg": "$percentage"}}},
    ]):
        average = {"submissions": g["n"], "average_percentage": round(g["avg"] or 0, 2)}

    return {
        "attempts": sum(by_status.values()),
        "in_progress": by_status["in_progress"],
        "submitted": by_status["submitted"],
        "terminated": by_status["terminated"],
        "submissions": (average or {}).get("submissions", 0),
        "average_percentage": (average or {}).get("average_percentage"),
    }


# ── Route ─────────────────────────────────────────────────────────────────────

@router.get("/{quiz_id}")
async def exam_preview(
    quiz_id: str,
    show_answers: bool = Query(False, description="Include the answer key (correct_index / correct_option)"),
):
    if not ObjectId.is_valid(quiz_id):
        raise HTTPException(status_code=400, detail="Invalid Quiz ID format")
    quiz = await db.quizzes.find_one({"_id": ObjectId(quiz_id)})
    if not quiz:
        raise HTTPException(status_code=404, detail="Quiz not found")

    questions = quiz.get("questions") or []
    timer = _timer_info(quiz)
    opens, closes = parse_utc(quiz.get("access_opens")), parse_utc(quiz.get("access_closes"))

    assignments = [
        {
            "target_type": a.get("target_type"),
            "target_ids": [str(t) for t in (a.get("target_ids") or [])],
            "session_filter": a.get("session_filter"),
        }
        async for a in db.quiz_assignments.find({"quiz_id": quiz_id})
    ]

    return {
        "quiz": {
            "id": quiz_id,
            "title": quiz.get("title"),
            "description": quiz.get("description"),
            "level": quiz.get("level"),
            "session": quiz.get("session"),
            "year_group": quiz.get("year_group"),
            "access_type": quiz.get("access_type"),
            "access_opens": quiz.get("access_opens"),
            "access_closes": quiz.get("access_closes"),
            "access_status": _access_status(opens, closes),  # upcoming | open | closed | always_open
        },
        "timer": timer,
        "settings": quiz.get("settings") or {},
        "summary": {
            "question_count": len(questions),
            "total_marks": sum((q.get("marks", 1) or 0) for q in questions),
            "questions_with_images": sum(1 for q in questions if q.get("image_url")),
        },
        "show_answers": show_answers,
        "questions": [_question_view(i, q, show_answers) for i, q in enumerate(questions, start=1)],
        "assignments": assignments,
        "stats": await _stats(quiz_id),
        "issues": _find_issues(quiz, timer, opens, closes, len(assignments)),
    }
