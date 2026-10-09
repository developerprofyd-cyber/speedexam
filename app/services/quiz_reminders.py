"""
Email students about an hour before their quiz starts.

A background loop looks every minute for booked start times — a school's
schedule for its students (`org_quiz_schedules`) or a solo student's own
booking (`student_quiz_schedules`) — that fall within the next hour, and
emails each student who hasn't started the quiz yet.

Every reminder is claimed in `quiz_reminders` (unique on quiz, student and
start time) *before* it is sent, so two workers, a restart mid-batch or an
overlapping tick can never email a student twice. Moving a booking to a new
time is a new start time, so the student is reminded again for that one.
"""

import asyncio
import logging
from datetime import datetime, timedelta

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from app.core.email import send_quiz_reminder_email
from app.database.mongodb import db
from app.services.email_prefs import should_send, unsubscribe_url
from app.services.quiz_schedule import (
    BLOCKED_STATUSES, org_students_for_quiz, parse_utc, utc_iso,
)
from app.services.ranking_scheduler import _acquire_lock  # reuse the tiny mutex

logger = logging.getLogger(__name__)

CHECK_INTERVAL_SECONDS = 60

# Remind for starts between these two offsets from now. The upper bound is
# "an hour before"; the lower one stops a reminder going out once the quiz is
# practically open (e.g. after downtime), when it would only be noise.
REMIND_BEFORE = timedelta(minutes=60)
TOO_LATE = timedelta(minutes=10)

# Stay under the SES per-second sending quota (14/s on a default production
# account) when a whole school starts at once.
SENDS_PER_SECOND = 10

_task: "asyncio.Task | None" = None


def _just_booked(schedule: dict, opens: datetime) -> bool:
    """Booked (or moved) inside the last hour before its start — the person
    who set it already knows, and a school can notify on save."""
    updated = schedule.get("updated_at")
    return isinstance(updated, datetime) and updated > opens - REMIND_BEFORE


async def _claim(quiz_id: str, student_id: str, opens_iso: str) -> bool:
    try:
        await db.quiz_reminders.insert_one({
            "quiz_id": quiz_id,
            "student_id": student_id,
            "opens_at": opens_iso,
            "created_at": datetime.utcnow(),
        })
        return True
    except DuplicateKeyError:
        return False


async def _release(quiz_id: str, student_id: str, opens_iso: str) -> None:
    """Undo a claim whose email didn't go out, so the next tick retries it."""
    await db.quiz_reminders.delete_one(
        {"quiz_id": quiz_id, "student_id": student_id, "opens_at": opens_iso}
    )


async def _started_or_done(quiz_id: str, student_ids: list[str]) -> set[str]:
    """Of `student_ids`, those who have already started or submitted the quiz."""
    if not student_ids:
        return set()
    started = await db.quiz_attempts.distinct(
        "student_id", {"quiz_id": quiz_id, "student_id": {"$in": student_ids}}
    )
    submitted = await db.submissions.distinct(
        "student_id", {"quiz_id": quiz_id, "student_id": {"$in": student_ids}}
    )
    return set(started) | set(submitted)


async def _remind(student: dict, quiz: dict, opens: datetime, opens_iso: str,
                  tz_name: str | None) -> bool:
    """Claim and send one reminder. True if an email went out."""
    email = student.get("email")
    sid = student.get("student_id")
    if not email or not sid:
        return False
    if not await should_send(email, "notifications"):
        return False

    qid = str(quiz["_id"])
    if not await _claim(qid, sid, opens_iso):
        return False

    try:
        sent = await asyncio.to_thread(
            send_quiz_reminder_email,
            email,
            student.get("name") or student.get("first_name") or "there",
            quiz.get("title") or "Quiz",
            opens,
            tz_name,
            unsubscribe_url(email),
        )
    except Exception:
        logger.exception("quiz reminder to %s failed", email)
        sent = False

    if not sent:
        await _release(qid, sid, opens_iso)
        return False
    await asyncio.sleep(1 / SENDS_PER_SECOND)
    return True


async def _quiz(quiz_id: str, cache: dict) -> dict | None:
    if quiz_id not in cache:
        cache[quiz_id] = (
            await db.quizzes.find_one({"_id": ObjectId(quiz_id)}, {"title": 1, "level": 1})
            if ObjectId.is_valid(quiz_id) else None
        )
    return cache[quiz_id]


async def send_due_reminders() -> int:
    """Send every reminder that's due now. Returns how many emails went out."""
    now = datetime.utcnow()
    window = {"$gt": utc_iso(now + TOO_LATE), "$lte": utc_iso(now + REMIND_BEFORE)}
    quizzes: dict = {}
    sent = 0

    # ── Schools: one booking covers every student the quiz reaches ──────────
    async for s in db.org_quiz_schedules.find({"opens_at": window}):
        opens = parse_utc(s.get("opens_at"))
        quiz = await _quiz(s.get("quiz_id") or "", quizzes)
        if not opens or not quiz or _just_booked(s, opens):
            continue
        students = [
            st for st in await org_students_for_quiz(quiz, s["organization_id"])
            if st.get("licensed") is not False
        ]
        done = await _started_or_done(
            str(quiz["_id"]), [st["student_id"] for st in students if st.get("student_id")]
        )
        for st in students:
            if st.get("student_id") in done:
                continue
            if await _remind(st, quiz, opens, s["opens_at"], s.get("timezone")):
                sent += 1

    # ── Solo students: their own booking ───────────────────────────────────
    async for s in db.student_quiz_schedules.find({"opens_at": window}):
        opens = parse_utc(s.get("opens_at"))
        quiz = await _quiz(s.get("quiz_id") or "", quizzes)
        if not opens or not quiz or _just_booked(s, opens):
            continue
        student = await db.users.find_one({
            "role": "student",
            "student_id": s.get("student_id"),
            "status": {"$nin": list(BLOCKED_STATUSES)},
        })
        # A student who has since joined a school follows the school's times.
        if not student or student.get("organization_id"):
            continue
        if student.get("subscription_status") != "active":
            continue
        if await _started_or_done(str(quiz["_id"]), [student["student_id"]]):
            continue
        if await _remind(student, quiz, opens, s["opens_at"], s.get("timezone")):
            sent += 1

    if sent:
        logger.info("Sent %d quiz reminder email(s)", sent)
    return sent


async def _loop() -> None:
    while True:
        try:
            await asyncio.sleep(CHECK_INTERVAL_SECONDS)
            # Claims in quiz_reminders already stop double sends; the lock just
            # keeps the other workers from all doing the same scan.
            if await _acquire_lock("quiz_reminders", ttl_seconds=CHECK_INTERVAL_SECONDS - 10):
                await send_due_reminders()
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("quiz reminder tick failed")


def start_quiz_reminder_scheduler() -> None:
    global _task
    if _task and not _task.done():
        return
    _task = asyncio.create_task(_loop())


async def stop_quiz_reminder_scheduler() -> None:
    global _task
    if _task:
        _task.cancel()
        _task = None
