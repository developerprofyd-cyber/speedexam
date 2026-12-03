"""
Organization quiz scheduling overlay.

An organization can set its own access window for a quiz the admin assigned to
its students (stored in `org_quiz_schedules`). For that org's students, this
window replaces the quiz's own `access_opens` / `access_closes`.
"""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException

from app.core.schooling import extract_level
from app.database.mongodb import db


def parse_utc(value) -> datetime | None:
    """Naive-UTC datetime from a stored window value.

    Values carry "Z" or an offset; legacy ones without either are taken as UTC.
    """
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def utc_iso(value) -> str | None:
    """Stored window value -> "YYYY-MM-DDTHH:MM:SSZ" (what the frontend parses)."""
    dt = parse_utc(value)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


# ── Worldwide local-time windows ─────────────────────────────────────────────
# Quiz windows are local times everywhere: an admin who sets "27 Oct, 12:00 AM"
# means midnight on 27 Oct on *each student's own clock* — midnight in New York,
# midnight in Sydney — not one instant converted around the world (that made a
# US student see "26 Oct, 2:00 PM"). The admin enters times in ADMIN_TIMEZONE
# and they're stored as UTC, so to find a student's window we read the stored
# value back as an ADMIN_TIMEZONE wall time and re-read that same wall time in
# the student's zone. Keep ADMIN_TIMEZONE in sync with lib/quizTime.ts.

ADMIN_TIMEZONE = "Asia/Karachi"

# The last clocks on Earth (UTC-12): a window there ends after everyone else's.
_LATEST_ZONE = "Etc/GMT+12"


def valid_timezone(tz_name: str | None) -> str | None:
    """`tz_name` if it's a real IANA zone, else None."""
    if not tz_name or not isinstance(tz_name, str):
        return None
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        return None
    return tz_name


def local_window_time(value, tz_name: str | None) -> datetime | None:
    """A stored admin window time, moved to the same wall-clock time in `tz_name`.

    Naive UTC in, naive UTC out. With no valid zone the value is unchanged.
    """
    dt = parse_utc(value)
    tz_name = valid_timezone(tz_name)
    if not dt or not tz_name:
        return dt
    wall = dt.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(ADMIN_TIMEZONE)).replace(tzinfo=None)
    return wall.replace(tzinfo=ZoneInfo(tz_name)).astimezone(timezone.utc).replace(tzinfo=None)


def format_local(dt: datetime | None, tz_name: str | None) -> str:
    """Naive UTC -> "Tue, 27 Oct 2026, 12:00 AM" on `tz_name`'s clock (UTC if none)."""
    if not dt:
        return ""
    zone = ZoneInfo(valid_timezone(tz_name) or "UTC")
    local = dt.replace(tzinfo=timezone.utc).astimezone(zone)
    hour = local.hour % 12 or 12
    return f"{local:%a}, {local.day} {local:%b %Y}, {hour}:{local:%M} {'AM' if local.hour < 12 else 'PM'}"


def window_opens_message(opens: datetime, tz_name: str | None) -> str:
    """Why a start time before the quiz opens was refused — with the time to use."""
    return (
        f"This quiz opens at {format_local(opens, tz_name)} your time. "
        "You can schedule it from then onwards."
    )


def window_closes_message(closes: datetime, tz_name: str | None) -> str:
    return (
        f"This quiz closes at {format_local(closes, tz_name)} your time. "
        "Please pick a start time before then."
    )


def latest_close(value) -> datetime | None:
    """When a quiz's local-time window has closed for every timezone."""
    return local_window_time(value, _LATEST_ZONE)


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
        ids = {str(value) for value in (a.get("target_ids", []) or [])}
        if t == "everyone":
            return "granted"
        if t == "individual" and ({str(student_id), str(user_id)} & ids):
            return "granted"
        if t == "year_group" and str(year_group) in ids:
            return "granted"
        if t == "level" and level and str(level) in ids and not org_id:
            # Needs the quiz's session too; no session → reaches nobody.
            sf = a.get("session_filter")
            if sf and sf == session_name:
                return "granted"
        if t == "session" and session_name and str(session_name) in ids:
            return "granted"
        if t == "group" and group_ids.intersection(ids):
            return "granted"
        if t == "organization" and org_id and str(org_id) in ids:
            q_level = quiz.get("level")
            if not q_level or level == q_level:
                org_match = True

    if org_match:
        scheduled = await db.org_quiz_schedules.find_one(
            {"organization_id": org_id, "quiz_id": quiz_id}
        )
        return "org_scheduled" if scheduled else "org_unscheduled"
    return "denied"


# ── Who a quiz actually reaches inside an organization ───────────────────────
# `org_assignment_access` for a whole roster at once. Keep the two in step:
# anyone emailed about a quiz must be able to open it.


async def _org_roster(organization_id: str) -> tuple[list[dict], dict[str, set]]:
    """The org's live students, plus {group_id: member ids} covering them."""
    students = await db.users.find(
        {
            "role": "student",
            "organization_id": organization_id,
            "status": {"$nin": ["deleted", "suspended"]},
        }
    ).to_list(length=None)
    if not students:
        return [], {}

    ids = [s["student_id"] for s in students if s.get("student_id")]
    ids += [str(s["_id"]) for s in students]
    groups = await db.groups.find(
        {"student_ids": {"$in": ids}}, {"student_ids": 1}
    ).to_list(length=None)
    return students, {str(g["_id"]): set(g.get("student_ids") or []) for g in groups}


def _student_matches(
    student: dict,
    assignments: list[dict],
    organization_id: str,
    quiz_level: str | None,
    group_members: dict[str, set],
) -> bool:
    """`org_assignment_access` rules, against pre-fetched data."""
    sid = student.get("student_id")
    uid = str(student.get("_id"))
    year_group = student.get("year_group")
    level = student.get("level") or extract_level(year_group)
    session_name = student.get("session")

    for a in assignments:
        t = a.get("target_type")
        ids = a.get("target_ids", []) or []
        if t == "everyone":
            return True
        if t == "individual" and (sid in ids or uid in ids):
            return True
        if t == "year_group" and year_group in ids:
            return True
        if t == "session" and session_name and session_name in ids:
            return True
        if t == "group" and any(
            gid in ids and (sid in members or uid in members)
            for gid, members in group_members.items()
        ):
            return True
        if t == "organization" and organization_id in ids:
            # A whole-school assignment is narrowed by the quiz's own level.
            if not quiz_level or level == quiz_level:
                return True
    # "level" targets solo students only — same as in org_assignment_access.
    return False


async def org_students_by_quiz(
    organization_id: str, quizzes: list[dict]
) -> dict[str, list[dict]]:
    """{quiz_id: [students]} — the org students each quiz actually reaches.

    Three queries total, however many quizzes are passed in.
    """
    quiz_ids = [str(q["_id"]) for q in quizzes]
    out: dict[str, list[dict]] = {qid: [] for qid in quiz_ids}
    if not quiz_ids:
        return out

    students, group_members = await _org_roster(organization_id)
    if not students:
        return out

    assignments: dict[str, list[dict]] = {}
    async for a in db.quiz_assignments.find({"quiz_id": {"$in": quiz_ids}}):
        assignments.setdefault(a["quiz_id"], []).append(a)

    for quiz in quizzes:
        qid = str(quiz["_id"])
        quiz_assignments = assignments.get(qid, [])
        if not quiz_assignments:
            continue
        out[qid] = [
            s
            for s in students
            if _student_matches(
                s, quiz_assignments, organization_id, quiz.get("level"), group_members
            )
        ]
    return out


async def org_students_for_quiz(quiz: dict, organization_id: str) -> list[dict]:
    """The org students a single quiz actually reaches."""
    by_quiz = await org_students_by_quiz(organization_id, [quiz])
    return by_quiz[str(quiz["_id"])]


def _schedule_window(s: dict) -> dict:
    """A stored schedule -> {"access_opens", "access_closes"}.

    `closes_at` is the admin's deadline on the scheduler's own clock; schedules
    saved before that existed have none and keep the quiz's own close.
    """
    return {
        "access_opens": utc_iso(s.get("opens_at")),
        "access_closes": utc_iso(s.get("closes_at")),
    }


def _apply_window(quiz: dict, window: dict) -> dict:
    q = {**quiz}
    q["access_opens"] = window.get("access_opens")
    if window.get("access_closes"):
        q["access_closes"] = window["access_closes"]
    return q


async def org_windows_for_org(organization_id: str) -> dict[str, dict]:
    """{ quiz_id: {"access_opens": ..., "access_closes": ...} } for one org."""
    out: dict[str, dict] = {}
    async for s in db.org_quiz_schedules.find({"organization_id": organization_id}):
        out[s["quiz_id"]] = _schedule_window(s)
    return out


async def org_window(quiz_id, organization_id: str | None) -> dict | None:
    if not organization_id:
        return None
    s = await db.org_quiz_schedules.find_one(
        {"organization_id": organization_id, "quiz_id": str(quiz_id)}
    )
    if not s:
        return None
    return _schedule_window(s)


def overlay_window(quiz: dict, window: dict | None) -> dict:
    """Return a copy of `quiz` with the org's start time applied (no-op if None).

    Schedules only set a start — the quiz still closes at the admin's deadline,
    read on the organization's own clock.
    """
    if not window:
        return quiz
    q = _apply_window(quiz, window)
    q["org_scheduled"] = True
    return q


# ── Solo student self-scheduling ─────────────────────────────────────────────
# A solo student can choose their own start time for a quiz that's been assigned
# to them (stored in `student_quiz_schedules`). For that student only, it
# replaces the quiz's own `access_opens`; the quiz's close still applies.


async def student_windows_for_student(student_id: str) -> dict[str, dict]:
    """{ quiz_id: {"access_opens": ..., "access_closes": ...} } for one solo student."""
    out: dict[str, dict] = {}
    async for s in db.student_quiz_schedules.find({"student_id": student_id}):
        out[s["quiz_id"]] = _schedule_window(s)
    return out


async def student_window(quiz_id, student_id: str | None) -> dict | None:
    if not student_id:
        return None
    s = await db.student_quiz_schedules.find_one(
        {"student_id": student_id, "quiz_id": str(quiz_id)}
    )
    if not s:
        return None
    return _schedule_window(s)


def overlay_student_window(quiz: dict, window: dict | None) -> dict:
    """Return a copy of `quiz` with the solo student's chosen start applied,
    and the deadline moved to the student's own clock."""
    if not window:
        return quiz
    q = _apply_window(quiz, window)
    q["student_scheduled"] = True
    return q


# ── Shared access gate ───────────────────────────────────────────────────────
# The single source of truth for "may this student act on this quiz right now"
# (starting an attempt, submitting, etc). Every route that lets a student touch
# a quiz's content or record a result must call this — checking it in only one
# of those places lets the others be reached ungated.


# How long after a quiz closes a submission is still accepted — covers the
# auto-submit fired at the deadline and a slow network, nothing more. After
# this the answers may already be public (GET /quizzes/past).
SUBMIT_GRACE = timedelta(minutes=2)

# Account statuses that stop a student taking quizzes. "pending" is NOT one:
# it only means the email address hasn't been confirmed, and with sign-in
# verification switched off nothing ever moves an account out of it — a
# licensed or paid student left "pending" (an older signup, or a school
# adding an email to a username-only pupil) could never sit a quiz, and only
# found out after the intro video.
BLOCKED_STATUSES = ("suspended", "deleted")


def account_blocked(student: dict) -> bool:
    return student.get("status") in BLOCKED_STATUSES


def ensure_account_can_take_quizzes(student: dict) -> None:
    if account_blocked(student):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "student_inactive",
                "message": (
                    "Your account is suspended, so you can't take quizzes right now. "
                    "Please contact your school or Quest X support."
                ),
            },
        )


async def enforce_quiz_access(
    quiz: dict,
    student: dict,
    *,
    enforce_close: bool = True,
    close_grace: timedelta = timedelta(0),
    public_link_access: bool = False,
    allow_active_attempt: bool = False,
) -> None:
    """Raise 403 if `student` isn't currently allowed to take `quiz`.

    A validated public-link token replaces assignment and personal-booking
    requirements, but not account, subscription, organization licence, or
    exam-window checks. Otherwise, organization students need an assigned and
    scheduled quiz, while solo students need active paid access and a booking.
    """
    ensure_account_can_take_quizzes(student)
    # Once a valid attempt is in progress, assignment and scheduling changes
    # must not interrupt or prevent it from being resumed/submitted.
    if allow_active_attempt:
        return
    # "Available during fixed time slot each day" — only when starting or resuming, not when
    # an attempt already under way is being finished.
    if enforce_close:
        from app.services.exam_access import ensure_in_daily_slot

        ensure_in_daily_slot(quiz)

    access = await org_assignment_access(quiz, student)
    if access == "denied" and not public_link_access:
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
        if access == "org_unscheduled" and not public_link_access:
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
    elif student.get("admin_managed"):
        # Added by an admin from the admin panel: the admin decides what they sit, so no
        # payment and no self-booked start time. The exam's own window still applies.
        pass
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
        if not public_link_access:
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

    if public_link_access:
        effective = quiz
    elif student.get("organization_id"):
        effective = overlay_window(
            quiz, await org_window(quiz["_id"], student.get("organization_id"))
        )
    elif student.get("admin_managed"):
        effective = quiz
    else:
        effective = overlay_student_window(quiz, _schedule_window(sched))

    now = datetime.utcnow()
    opens_at = parse_utc(effective.get("access_opens"))
    closes_at = parse_utc(effective.get("access_closes"))
    if opens_at and now < opens_at:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "scheduled" if not student.get("organization_id") else "not_open_yet",
                "message": "This quiz hasn't opened for you yet.",
                "opens_at": utc_iso(opens_at),
            },
        )
    if enforce_close and closes_at and now > closes_at + close_grace:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "quiz_closed",
                "message": "The deadline for this quiz has passed.",
            },
        )
