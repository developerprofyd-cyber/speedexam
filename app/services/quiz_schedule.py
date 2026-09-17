"""
Organization quiz scheduling overlay.

An organization can set its own access window for a quiz the admin assigned to
its students (stored in `org_quiz_schedules`). For that org's students, this
window replaces the quiz's own `access_opens` / `access_closes`.
"""

from datetime import datetime

from fastapi import HTTPException

from app.core.schooling import extract_level
from app.database.mongodb import db


async def org_scheduled_quiz_ids(organization_id: str | None) -> set:
    """Quiz ids this organization has set a start window for — i.e. released to
    its students.

    New flow: when an admin assigns a quiz to a whole organization, the org is
    notified and must schedule a start window for its students. The quiz stays
    hidden from that org's students until its id appears in this set.
    """
    if not organization_id:
        return set()
    return {
        s["quiz_id"]
        async for s in db.org_quiz_schedules.find(
            {"organization_id": organization_id}, {"quiz_id": 1}
        )
    }


async def org_assignment_access(quiz: dict, student: dict) -> str:
    """How an organization student reaches ``quiz``:

    - ``"granted"``          — a non-organization assignment covers them directly
                               (everyone / year_group / individual / group / session)
    - ``"org_scheduled"``    — reached via their school's assignment, and the
                               school has scheduled a start window
    - ``"org_unscheduled"``  — reached only via their school's assignment, which
                               the school hasn't scheduled yet → still hidden
    - ``"denied"``           — not assigned to this student at all
    """
    quiz_id = str(quiz["_id"])
    student_id = student.get("student_id")
    user_id = str(student.get("_id"))
    year_group = student.get("year_group")
    org_id = student.get("organization_id")
    level = student.get("level") or extract_level(year_group)
    session_name = student.get("session")

    group_ids = {
        str(gid)
        for gid in await db.groups.distinct(
            "_id", {"student_ids": {"$in": [student_id, user_id]}}
        )
    }

    org_match = False
    async for a in db.quiz_assignments.find({"quiz_id": quiz_id}):
        t = a.get("target_type")
        ids = a.get("target_ids", []) or []
        if t == "everyone":
            return "granted"
        if t == "individual" and (student_id in ids or user_id in ids):
            return "granted"
        if t == "year_group" and year_group in ids:
            return "granted"
        if t == "level" and level and level in ids and not org_id:
            sf = a.get("session_filter")
            if not sf or sf == session_name:
                return "granted"
        if t == "session" and session_name and session_name in ids:
            return "granted"
        if t == "group" and group_ids.intersection(ids):
            return "granted"
        if t == "organization" and org_id and org_id in ids:
            q_level = quiz.get("level")
            if not q_level or level == q_level:
                org_match = True

    if org_match:
        scheduled = await db.org_quiz_schedules.find_one(
            {"organization_id": org_id, "quiz_id": quiz_id}
        )
        return "org_scheduled" if scheduled else "org_unscheduled"
    return "denied"


async def org_windows_for_org(organization_id: str) -> dict[str, dict]:
    """{ quiz_id: {"access_opens": ..., "access_closes": ...} } for one org."""
    out: dict[str, dict] = {}
    async for s in db.org_quiz_schedules.find({"organization_id": organization_id}):
        out[s["quiz_id"]] = {
            "access_opens": s.get("opens_at"),
            "access_closes": s.get("closes_at"),
        }
    return out


async def org_window(quiz_id, organization_id: str | None) -> dict | None:
    if not organization_id:
        return None
    s = await db.org_quiz_schedules.find_one(
        {"organization_id": organization_id, "quiz_id": str(quiz_id)}
    )
    if not s:
        return None
    return {"access_opens": s.get("opens_at"), "access_closes": s.get("closes_at")}


def overlay_window(quiz: dict, window: dict | None) -> dict:
    """Return a copy of `quiz` with the org window applied (no-op if window is None)."""
    if not window:
        return quiz
    q = {**quiz}
    q["access_opens"] = window.get("access_opens")
    q["access_closes"] = window.get("access_closes")
    q["org_scheduled"] = True
    return q


# ── Solo student self-scheduling ─────────────────────────────────────────────
# A solo student can choose their own start time for a quiz that's been assigned
# to them (stored in `student_quiz_schedules`). For that student only, the chosen
# window replaces the quiz's own `access_opens` / `access_closes`.


async def student_windows_for_student(student_id: str) -> dict[str, dict]:
    """{ quiz_id: {"access_opens": ..., "access_closes": ...} } for one solo student."""
    out: dict[str, dict] = {}
    async for s in db.student_quiz_schedules.find({"student_id": student_id}):
        out[s["quiz_id"]] = {
            "access_opens": s.get("opens_at"),
            "access_closes": s.get("closes_at"),
        }
    return out


async def student_window(quiz_id, student_id: str | None) -> dict | None:
    if not student_id:
        return None
    s = await db.student_quiz_schedules.find_one(
        {"student_id": student_id, "quiz_id": str(quiz_id)}
    )
    if not s:
        return None
    return {"access_opens": s.get("opens_at"), "access_closes": s.get("closes_at")}


def overlay_student_window(quiz: dict, window: dict | None) -> dict:
    """Return a copy of `quiz` with the solo student's chosen window applied."""
    if not window:
        return quiz
    q = {**quiz}
    q["access_opens"] = window.get("access_opens")
    q["access_closes"] = window.get("access_closes")
    q["student_scheduled"] = True
    return q


# ── Shared access gate ───────────────────────────────────────────────────────
# The single source of truth for "may this student act on this quiz right now"
# (starting an attempt, submitting, etc). Every route that lets a student touch
# a quiz's content or record a result must call this — checking it in only one
# of those places lets the others be reached ungated.


async def enforce_quiz_access(quiz: dict, student: dict) -> None:
    """Raise 403 if `student` isn't currently allowed to take `quiz`.

    - Organization students need a licence from their school, and the school
      must have scheduled a start window for an org-assigned quiz.
    - Solo students need their own active paid access, and if they booked a
      start time for this quiz, that time must have arrived.
    """
    if student.get("status", "active") != "active":
        raise HTTPException(
            status_code=403,
            detail={
                "code": "student_inactive",
                "message": "This student account is not active.",
            },
        )

    access = await org_assignment_access(quiz, student)
    if access == "denied":
        raise HTTPException(
            status_code=403,
            detail={
                "code": "quiz_not_assigned",
                "message": "This quiz is not assigned to this student.",
            },
        )

    if student.get("organization_id"):
        if student.get("licensed") is False:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "licence_required",
                    "message": (
                        "Your school hasn't activated your account for quizzes yet. "
                        "Please ask your coordinator to assign you a licence."
                    ),
                },
            )
        if access == "org_unscheduled":
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "org_not_scheduled",
                    "message": (
                        "Your school hasn't scheduled this quiz yet. "
                        "Check back once your coordinator sets a time."
                    ),
                },
            )
    else:
        if student.get("subscription_status") != "active":
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "payment_required",
                    "message": (
                        "Activate your Quest X access from the Billing page "
                        "to unlock quizzes."
                    ),
                },
            )
        sched = await db.student_quiz_schedules.find_one({
            "student_id": student.get("student_id"),
            "quiz_id": str(quiz["_id"]),
        })
        if not sched:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "not_scheduled",
                    "message": (
                        "You need to schedule this quiz before you can take it. "
                        "Pick a start time from your dashboard."
                    ),
                },
            )

        def _parse(v):
            if isinstance(v, str):
                try:
                    return datetime.fromisoformat(v.replace("Z", ""))
                except ValueError:
                    return None
            return v

        opens_at = _parse(sched.get("opens_at"))
        closes_at = _parse(sched.get("closes_at"))
        now = datetime.utcnow()
        if opens_at and now < opens_at:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "scheduled",
                    "message": (
                        f"You scheduled this quiz for {opens_at.isoformat()}. "
                        "Come back then."
                    ),
                },
            )
        if closes_at and now > closes_at:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "schedule_expired",
                    "message": (
                        "Your scheduled window for this quiz has closed."
                    ),
                },
            )
