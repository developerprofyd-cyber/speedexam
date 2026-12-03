from datetime import datetime, timezone
from typing import Optional
from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Request
from pymongo.errors import DuplicateKeyError

from app.database.mongodb import db
from app.core.security import get_current_student
from app.models.quiz_attempt import StartAttempt, ProgressUpdate, ActivityEvent, ChatMessage, FeedbackIn
from app.services.exam_chat import SENDER_STUDENT, clean_text, fetch_thread, message_doc, serialize_message
from app.services.exam_monitor import capture_client_info
from app.services.exam_builder import candidate_questions, public_question
from app.services.exam_access import ensure_ip_allowed
from app.services.scoring import calculate_score
from app.services.ranking_scheduler import schedule_ranking_regen
from app.services.results_visibility import results_visible
from app.services.quiz_schedule import SUBMIT_GRACE, enforce_quiz_access

router = APIRouter(
    prefix="/quiz-attempts",
    tags=["Quiz Attempts"]
)


# ─── Serializers ──────────────────────────────────────────────────────────────

def serialize_attempt(attempt: dict) -> dict:
    attempt["_id"] = str(attempt["_id"])
    # Convert any datetime fields to ISO strings for JSON serialisation
    for field in ("started_at", "last_activity_at", "submitted_at",
                  "current_question_started_at"):
        if isinstance(attempt.get(field), datetime):
            attempt[field] = attempt[field].isoformat()
    return attempt


def serialize_quiz(quiz: dict, student_id: str | None = None) -> dict:
    """The quiz as sent to the student taking it — never with the answer key.

    Scoring happens server-side; `correct_answer` in this payload let anyone
    read every answer from the network tab. Exams that draw a different random
    paper per candidate send only this student's questions.
    """
    quiz["questions"] = [public_question(q) for q in candidate_questions(quiz, student_id)]
    quiz["_id"] = str(quiz["_id"])
    return quiz


# ─── Timer helpers ────────────────────────────────────────────────────────────

def _parse_timer_value(timer_value) -> int:
    """
    Convert quiz.timer_value (stored as a string like "40") to an integer.
    Falls back to 0 if missing or invalid.
    """
    try:
        return int(str(timer_value).strip())
    except (TypeError, ValueError):
        return 0


def _now_utc() -> datetime:
    return datetime.utcnow()


def _calc_overall_remaining(attempt: dict) -> int:
    """
    Overall mode: remaining = total_duration_seconds - elapsed_since_start.
    Returns remaining seconds (minimum 0).
    """
    total: int = attempt.get("total_duration_seconds", 0)
    started_at: datetime = attempt.get("started_at")

    if not started_at or total <= 0:
        return 0

    elapsed = int((_now_utc() - started_at).total_seconds())
    remaining = total - elapsed
    return max(remaining, 0)


def _calc_per_question_remaining(attempt: dict) -> int:
    """
    Per-question mode: remaining = seconds_per_question - elapsed since question started.
    Returns remaining seconds for the CURRENT question (minimum 0).
    """
    per_q: int = attempt.get("seconds_per_question", 0)
    q_started_at: datetime = attempt.get("current_question_started_at")

    if not q_started_at or per_q <= 0:
        return per_q  # question hasn't started yet, full time available

    elapsed = int((_now_utc() - q_started_at).total_seconds())
    remaining = per_q - elapsed
    return max(remaining, 0)


def _get_timer_info(attempt: dict) -> dict:
    """
    Returns a dict with timer state the frontend needs for its display.
    """
    mode: str = attempt.get("timer_mode", "none")

    if mode == "overall":
        remaining = _calc_overall_remaining(attempt)
        return {
            "timer_mode": "overall",
            "total_duration_seconds": attempt.get("total_duration_seconds", 0),
            "remaining_seconds": remaining,
            "expired": remaining <= 0
        }

    if mode == "per-question":
        remaining = _calc_per_question_remaining(attempt)
        return {
            "timer_mode": "per-question",
            "seconds_per_question": attempt.get("seconds_per_question", 0),
            "remaining_seconds": remaining,
            "expired": remaining <= 0
        }

    # timer_mode == "none"
    return {
        "timer_mode": "none",
        "remaining_seconds": None,
        "expired": False
    }


# ─── Auto-submit helper ───────────────────────────────────────────────────────

async def _do_auto_submit(attempt: dict, attempt_id_str: str) -> dict:
    """
    Scores and submits the attempt. Called when the backend detects time has expired.
    Idempotent — safe to call even if already submitted.
    """
    if attempt.get("status") == "submitted":
        return {"already_submitted": True}

    # Guard: check no duplicate submission exists
    existing = await db.submissions.find_one({
        "quiz_id": attempt["quiz_id"],
        "student_id": attempt["student_id"]
    })
    if existing:
        await db.quiz_attempts.update_one(
            {"_id": ObjectId(attempt_id_str)},
            {"$set": {"status": "submitted", "submitted_at": _now_utc()}}
        )
        return {"already_submitted": True}

    result = await calculate_score(
        attempt["quiz_id"],
        attempt.get("answers", []),
        attempt["student_id"],
    )

    # Fetch student to denormalize ranking scope fields onto submission
    student = await db.users.find_one({"student_id": attempt["student_id"]})
    quiz = await db.quizzes.find_one({"_id": ObjectId(attempt["quiz_id"])})

    submission_payload = {
        "quiz_id": attempt["quiz_id"],
        "student_id": attempt["student_id"],
        "student_name": student.get("name") if student else None,
        "quiz_title": quiz.get("title") if quiz else None,
        "answers": attempt.get("answers", []),
        "time_taken": attempt.get("time_spent", 0),
        "warnings": attempt.get("warnings", 0),
        "score": result["score"],
        "percentage": result["percentage"],
        "submitted_at": _now_utc(),
        # Ranking scope fields — denormalized from student document
        "country": student.get("country") if student else None,
        "state": student.get("state") if student else None,
        "year_group": student.get("year_group") if student else None,
        "organization_id": student.get("organization_id") if student else None,
    }

    try:
        insert_result = await db.submissions.insert_one(submission_payload)
    except DuplicateKeyError:
        # Another request (a manual submit or a second tab) got there first.
        await db.quiz_attempts.update_one(
            {"_id": ObjectId(attempt_id_str)},
            {"$set": {"status": "submitted", "submitted_at": _now_utc()}}
        )
        return {"already_submitted": True}

    await db.quiz_attempts.update_one(
        {"_id": ObjectId(attempt_id_str)},
        {"$set": {"status": "submitted", "submitted_at": _now_utc()}}
    )

    schedule_ranking_regen(attempt["quiz_id"])

    out = {
        "auto_submitted": True,
        "submission_id": str(insert_result.inserted_id),
    }
    if results_visible(quiz):
        out["score"] = result["score"]
        out["percentage"] = result["percentage"]
    else:
        out["results_pending"] = True
        out["results_release_at"] = quiz.get("results_release_at") if quiz else None
    return out


# ─── Route helpers ────────────────────────────────────────────────────────────

async def get_quiz_or_404(quiz_id: str) -> dict:
    if not ObjectId.is_valid(quiz_id):
        raise HTTPException(status_code=400, detail="Invalid Quiz ID format")
    quiz = await db.quizzes.find_one({"_id": ObjectId(quiz_id)})
    if not quiz:
        raise HTTPException(status_code=404, detail="Quiz not found")
    return quiz


async def get_authenticated_student(student_id: str, token: dict) -> dict:
    """Resolve the requested student and require that the JWT owns the account."""
    if not ObjectId.is_valid(token.get("user_id", "")):
        raise HTTPException(status_code=401, detail="Invalid student identity")

    student = await db.users.find_one({
        "_id": ObjectId(token["user_id"]),
        "student_id": student_id,
        "role": "student",
    })
    if not student:
        raise HTTPException(status_code=403, detail="You can only access your own quiz attempt")
    return student


# ─── Start Attempt ────────────────────────────────────────────────────────────

@router.post("/start")
async def start_attempt(
    payload: StartAttempt,
    request: Request,
    token: dict = Depends(get_current_student),
):
    """
    Start or resume a quiz attempt.
    Reads timer_mode and timer_value from the quiz and stores derived
    timer fields on the attempt so the backend owns the timer truth.
    """
    quiz = await get_quiz_or_404(payload.quiz_id)

    student = await get_authenticated_student(payload.student_id, token)
    if payload.public_token:
        if quiz.get("assign_to") != "links":
            raise HTTPException(status_code=403, detail="This public exam link is not valid.")
        student_link = await db.quiz_student_links.find_one({"token": payload.public_token})
        if student_link:
            if student_link.get("quiz_id") != payload.quiz_id:
                raise HTTPException(status_code=403, detail="This public exam link is not valid.")
            if student_link.get("student_id") != payload.student_id:
                raise HTTPException(status_code=403, detail="This link is assigned to another student.")
        elif payload.public_token != quiz.get("public_token"):
            raise HTTPException(status_code=403, detail="This public exam link is not valid.")
        public_link_access = True
    else:
        public_link_access = False
    await enforce_quiz_access(quiz, student, public_link_access=public_link_access)

    # Block if already submitted
    existing_submission = await db.submissions.find_one({
        "quiz_id": payload.quiz_id,
        "student_id": payload.student_id
    })
    if existing_submission:
        raise HTTPException(
            status_code=400,
            detail="Quiz already submitted by this student"
        )

    # An admin ended this attempt from the Exam Monitor — no second try.
    if await db.quiz_attempts.find_one(
        {"quiz_id": payload.quiz_id, "student_id": payload.student_id, "status": "terminated"},
        {"_id": 1},
    ):
        raise HTTPException(
            status_code=403,
            detail="This attempt was terminated by an administrator"
        )

    client_info = capture_client_info(request)
    ensure_ip_allowed(quiz, client_info.get("ip_address"))

    # Resume existing in-progress attempt
    existing_attempt = await db.quiz_attempts.find_one({
        "quiz_id": payload.quiz_id,
        "student_id": payload.student_id,
        "public_link_access": public_link_access,
        "status": "in_progress"
    })
    if existing_attempt:
        # Refresh where they're connecting from (e.g. reopened on another device)
        await db.quiz_attempts.update_one(
            {"_id": existing_attempt["_id"]}, {"$set": client_info}
        )
        existing_attempt.update(client_info)
        timer_info = _get_timer_info(existing_attempt)

        # If time already expired on resume, auto-submit now
        if timer_info["expired"] and quiz.get("settings", {}).get("autoSubmitOnTime", True):
            attempt_id_str = str(existing_attempt["_id"])
            auto_result = await _do_auto_submit(existing_attempt, attempt_id_str)
            return {
                "message": "Time expired — attempt auto-submitted",
                **auto_result
            }

        return {
            "message": "Existing attempt resumed",
            "attempt": serialize_attempt(existing_attempt),
            "quiz": serialize_quiz(quiz, payload.student_id),
            "timer": timer_info
        }

    # ── Build timer fields from quiz ──────────────────────────────────────────
    timer_mode: str = quiz.get("timer_mode", "none")
    if timer_mode == "section":
        timer_mode = "overall"                         # total minutes = sum of the section timers
    raw_timer_value = quiz.get("timer_value")          # stored as string e.g. "40"
    timer_value_int: int = _parse_timer_value(raw_timer_value)

    # overall  → timer_value is minutes  → convert to seconds
    # per-question → timer_value is seconds per question
    total_duration_seconds: int = 0
    seconds_per_question: int = 0

    if timer_mode == "overall":
        total_duration_seconds = timer_value_int * 60   # 40 min → 2400 s
    elif timer_mode == "per-question":
        seconds_per_question = timer_value_int          # e.g. 60 s per question

    now = _now_utc()

    attempt_payload = {
        "quiz_id": payload.quiz_id,
        "student_id": payload.student_id,
        "status": "in_progress",
        "answers": [],
        "current_question_id": None,
        "current_question_index": 0,
        "time_spent": 0,
        "warnings": 0,
        "started_at": now,
        "last_activity_at": now,
        "submitted_at": None,

        # ── Timer fields ──────────────────────────────────────────────────────
        "timer_mode": timer_mode,

        # overall mode
        "total_duration_seconds": total_duration_seconds,

        # per-question mode
        "seconds_per_question": seconds_per_question,
        "current_question_started_at": now if timer_mode == "per-question" else None,

        # ── Exam Monitor: ip_address, platform, browser, user_agent ───────────
        **client_info,
    }

    result = await db.quiz_attempts.insert_one(attempt_payload)
    attempt_payload["_id"] = str(result.inserted_id)

    timer_info = _get_timer_info(attempt_payload)

    return {
        "message": "Quiz attempt started",
        "attempt": serialize_attempt(attempt_payload),
        "quiz": serialize_quiz(quiz, payload.student_id),
        "timer": timer_info
    }


# ─── Save Progress ────────────────────────────────────────────────────────────

@router.patch("/{attempt_id}/progress")
async def save_progress(
    attempt_id: str,
    payload: ProgressUpdate,
    token: dict = Depends(get_current_student),
):
    """
    Autosave endpoint.
    - Saves answers and current position.
    - Recalculates remaining time server-side.
    - If overall timer expired → auto-submits.
    - If per-question timer expired for current question → records it and moves on.
    - Returns updated timer state to frontend for display sync.
    """
    if not ObjectId.is_valid(attempt_id):
        raise HTTPException(status_code=400, detail="Invalid Attempt ID format")

    attempt = await db.quiz_attempts.find_one({"_id": ObjectId(attempt_id)})
    if not attempt:
        raise HTTPException(status_code=404, detail="Attempt not found")

    await get_authenticated_student(attempt["student_id"], token)

    if attempt.get("status") != "in_progress":
        raise HTTPException(status_code=400, detail="Cannot update a completed attempt")

    timer_mode: str = attempt.get("timer_mode", "none")
    now = _now_utc()

    # ── Overall timer: check expiry FIRST ────────────────────────────────────
    if timer_mode == "overall":
        remaining = _calc_overall_remaining(attempt)
        if remaining <= 0:
            auto_result = await _do_auto_submit(attempt, attempt_id)
            return {
                "message": "Time expired — attempt auto-submitted",
                "timer": {"timer_mode": "overall", "remaining_seconds": 0, "expired": True},
                **auto_result
            }

    # ── Per-question timer: detect question change ────────────────────────────
    update_extra = {}
    if timer_mode == "per-question":
        prev_index: int = attempt.get("current_question_index", 0)
        new_index: int = payload.current_question_index

        if new_index != prev_index:
            # Student moved to a new question — reset question timer
            update_extra["current_question_started_at"] = now

    # ── Build update payload ──────────────────────────────────────────────────
    update_data = {
        "answers": [answer.normalized() for answer in payload.answers],
        "current_question_id": payload.current_question_id,
        "current_question_index": payload.current_question_index,
        "time_spent": payload.time_spent,
        "warnings": payload.warnings,
        "last_activity_at": now,
        **update_extra
    }

    await db.quiz_attempts.update_one(
        {"_id": ObjectId(attempt_id)},
        {"$set": update_data}
    )

    # Fetch fresh attempt for timer calculation
    updated_attempt = await db.quiz_attempts.find_one({"_id": ObjectId(attempt_id)})
    timer_info = _get_timer_info(updated_attempt)

    return {
        "message": "Progress saved",
        "attempt": serialize_attempt(updated_attempt),
        "timer": timer_info
    }


# ─── Activity (tab leave / return) ────────────────────────────────────────────

@router.post("/{attempt_id}/activity")
async def log_activity(
    attempt_id: str,
    payload: ActivityEvent,
    request: Request,
    token: dict = Depends(get_current_student),
):
    """
    The browser reports `left` (tab hidden / window blurred) and `returned`.
    Feeds the Exam Monitor's Recent Activity list and counts as a heartbeat,
    so a student who is merely on another tab isn't shown as dropped.
    """
    if not ObjectId.is_valid(attempt_id):
        raise HTTPException(status_code=400, detail="Invalid Attempt ID format")

    attempt = await db.quiz_attempts.find_one({"_id": ObjectId(attempt_id)})
    if not attempt:
        raise HTTPException(status_code=404, detail="Attempt not found")

    student = await get_authenticated_student(attempt["student_id"], token)

    if attempt.get("status") != "in_progress":
        return {"message": "Attempt is not in progress; event ignored"}

    now = _now_utc()
    await db.attempt_activity.insert_one({
        "attempt_id": attempt_id,
        "quiz_id": attempt["quiz_id"],
        "student_id": attempt["student_id"],
        "student_name": student.get("name"),
        "event": payload.event,
        "at": now,
    })
    await db.quiz_attempts.update_one(
        {"_id": ObjectId(attempt_id)}, {"$set": {"last_activity_at": now}}
    )
    return {"message": "Activity recorded"}


# ─── Proctor chat ─────────────────────────────────────────────────────────────

async def _owned_attempt(attempt_id: str, token: dict) -> tuple[dict, dict]:
    if not ObjectId.is_valid(attempt_id):
        raise HTTPException(status_code=400, detail="Invalid Attempt ID format")
    attempt = await db.quiz_attempts.find_one({"_id": ObjectId(attempt_id)})
    if not attempt:
        raise HTTPException(status_code=404, detail="Attempt not found")
    student = await get_authenticated_student(attempt["student_id"], token)
    return attempt, student


@router.get("/{attempt_id}/chat")
async def get_chat(
    attempt_id: str,
    after: Optional[str] = None,
    token: dict = Depends(get_current_student),
):
    """
    The student's thread with the proctor. Poll with `after=<last message id>`
    to receive only new messages; fetching marks the admin's messages as read.
    """
    await _owned_attempt(attempt_id, token)
    return {"messages": await fetch_thread(attempt_id, reader="student", after=after)}


@router.post("/{attempt_id}/chat")
async def send_chat(
    attempt_id: str,
    payload: ChatMessage,
    token: dict = Depends(get_current_student),
):
    """Message the proctor. Only while the attempt is in progress."""
    attempt, student = await _owned_attempt(attempt_id, token)
    if attempt.get("status") != "in_progress":
        raise HTTPException(status_code=400, detail="Chat is closed for this attempt")

    doc = message_doc(attempt, student.get("name"), SENDER_STUDENT, clean_text(payload.text))
    result = await db.attempt_chat.insert_one(doc)
    doc["_id"] = result.inserted_id
    return {"message": serialize_message(doc)}


# ─── Post-exam feedback (separate from the proctor chat) ──────────────────────

async def _feedback_gate(attempt_id: str, token: dict):
    attempt, student = await _owned_attempt(attempt_id, token)
    quiz = await db.quizzes.find_one({"_id": ObjectId(attempt["quiz_id"])}, {"settings": 1}) if ObjectId.is_valid(attempt["quiz_id"]) else None
    enabled = bool(((quiz or {}).get("settings") or {}).get("allow_feedback"))
    return attempt, student, enabled


@router.get("/{attempt_id}/feedback")
async def feedback_state(attempt_id: str, token: dict = Depends(get_current_student)):
    """Whether to show the feedback pop-up after this attempt, and whether it was already answered."""
    attempt, _student, enabled = await _feedback_gate(attempt_id, token)
    done = await db.exam_feedback.find_one({"attempt_id": attempt_id}, {"_id": 1})
    return {"enabled": enabled and attempt.get("status") != "in_progress", "submitted": bool(done)}


@router.post("/{attempt_id}/feedback")
async def send_feedback(attempt_id: str, payload: FeedbackIn, token: dict = Depends(get_current_student)):
    """One rating + optional comment per finished attempt."""
    attempt, student, enabled = await _feedback_gate(attempt_id, token)
    if attempt.get("status") == "in_progress":
        raise HTTPException(status_code=400, detail="Feedback opens once the exam is submitted")
    if not enabled:
        raise HTTPException(status_code=400, detail="Feedback is not enabled for this exam")
    doc = {
        "attempt_id": attempt_id, "quiz_id": attempt["quiz_id"], "student_id": attempt["student_id"],
        "student_name": student.get("name"), "rating": payload.rating,
        "comment": (payload.comment or "").strip(), "at": datetime.now(timezone.utc),
    }
    try:
        await db.exam_feedback.insert_one(doc)
    except DuplicateKeyError:
        raise HTTPException(status_code=400, detail="You have already sent feedback for this exam")
    return {"message": "Thank you for your feedback"}


# ─── Resume Attempt ───────────────────────────────────────────────────────────

@router.get("/resume/{quiz_id}/{student_id}")
async def resume_attempt(
    quiz_id: str,
    student_id: str,
    token: dict = Depends(get_current_student),
):
    """
    Called on page refresh / reconnect.
    Returns the current attempt with recalculated timer — frontend syncs its countdown from this.
    """
    quiz = await get_quiz_or_404(quiz_id)
    student = await get_authenticated_student(student_id, token)
    attempt = await db.quiz_attempts.find_one({
        "quiz_id": quiz_id,
        "student_id": student_id,
        "status": "in_progress"
    })
    await enforce_quiz_access(
        quiz,
        student,
        enforce_close=False,
        public_link_access=bool(attempt and attempt.get("public_link_access")),
        allow_active_attempt=bool(attempt),
    )

    if not attempt:
        existing_submission = await db.submissions.find_one({
            "quiz_id": quiz_id,
            "student_id": student_id
        })
        if existing_submission:
            raise HTTPException(
                status_code=400,
                detail="Quiz already submitted by this student"
            )
        raise HTTPException(status_code=404, detail="No active attempt found")

    timer_info = _get_timer_info(attempt)

    # Auto-submit on resume if overall timer has expired
    if timer_info["expired"] and attempt.get("timer_mode") == "overall":
        auto_submit_on = quiz.get("settings", {}).get("autoSubmitOnTime", True)
        if auto_submit_on:
            attempt_id_str = str(attempt["_id"])
            auto_result = await _do_auto_submit(attempt, attempt_id_str)
            return {
                "message": "Time expired — attempt auto-submitted on resume",
                "timer": timer_info,
                **auto_result
            }

    return {
        "message": "Attempt found",
        "attempt": serialize_attempt(attempt),
        "quiz": serialize_quiz(quiz),
        "timer": timer_info         # ← frontend uses this to restore countdown
    }


# ─── Submit Attempt ───────────────────────────────────────────────────────────

@router.post("/{attempt_id}/submit")
async def submit_attempt(
    attempt_id: str,
    token: dict = Depends(get_current_student),
):
    """
    Manual submit by the student.
    Idempotent — repeated calls are safe.
    """
    if not ObjectId.is_valid(attempt_id):
        raise HTTPException(status_code=400, detail="Invalid Attempt ID format")

    attempt = await db.quiz_attempts.find_one({"_id": ObjectId(attempt_id)})
    if not attempt:
        raise HTTPException(status_code=404, detail="Attempt not found")

    student = await get_authenticated_student(attempt["student_id"], token)
    quiz = await get_quiz_or_404(attempt["quiz_id"])
    # Same gate as starting, plus the deadline (with a short grace so a
    # submit sent right at the close still lands).
    await enforce_quiz_access(
        quiz,
        student,
        close_grace=SUBMIT_GRACE,
        public_link_access=bool(attempt.get("public_link_access")),
        allow_active_attempt=True,
    )

    if attempt.get("status") != "in_progress":
        raise HTTPException(
            status_code=400,
            detail="Attempt is already submitted or closed"
        )

    existing_submission = await db.submissions.find_one({
        "quiz_id": attempt["quiz_id"],
        "student_id": attempt["student_id"]
    })
    if existing_submission:
        raise HTTPException(
            status_code=400,
            detail="Quiz already submitted by this student"
        )

    result = await calculate_score(
        attempt["quiz_id"],
        attempt.get("answers", []),
        attempt["student_id"],
    )

    # Fetch student to denormalize ranking scope fields onto submission
    submission_payload = {
        "quiz_id": attempt["quiz_id"],
        "student_id": attempt["student_id"],
        "student_name": student.get("name") if student else None,
        "quiz_title": quiz.get("title"),
        "answers": attempt.get("answers", []),
        "time_taken": attempt.get("time_spent", 0),
        "warnings": attempt.get("warnings", 0),
        "score": result["score"],
        "percentage": result["percentage"],
        "submitted_at": _now_utc(),
        # Ranking scope fields — denormalized from student document
        "country": student.get("country") if student else None,
        "state": student.get("state") if student else None,
        "year_group": student.get("year_group") if student else None,
        "organization_id": student.get("organization_id") if student else None,
    }

    try:
        insert_result = await db.submissions.insert_one(submission_payload)
    except DuplicateKeyError:
        raise HTTPException(status_code=400, detail="Quiz already submitted by this student")

    await db.quiz_attempts.update_one(
        {"_id": ObjectId(attempt_id)},
        {"$set": {"status": "submitted", "submitted_at": _now_utc()}}
    )

    schedule_ranking_regen(attempt["quiz_id"])

    out = {
        "message": "Quiz submitted successfully",
        "submission_id": str(insert_result.inserted_id),
    }
    if results_visible(quiz):
        out["score"] = result["score"]
        out["percentage"] = result["percentage"]
    else:
        out["results_pending"] = True
        out["results_release_at"] = quiz.get("results_release_at")
        out["message"] = (
            "Quiz submitted successfully. Results will be available once your "
            "administrator releases them."
        )
    return out
