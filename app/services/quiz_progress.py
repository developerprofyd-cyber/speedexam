"""
Where every assigned student stands on a quiz, counted per level — the admin
dashboard's progress chart.

Each student a quiz reaches lands in exactly one bucket:

- ``not_scheduled`` — no start time yet: the school hasn't scheduled the quiz,
                      or the solo student hasn't booked one
- ``not_started``   — a start time is set but they haven't opened the quiz
- ``in_progress``   — taking it right now
- ``not_finished``  — started, then left; the attempt can no longer be
                      finished (timer ran out, quiz closed, or idle for hours)
- ``submitted``     — done

"Who a quiz reaches" follows the same rules as student-side access
(`quiz_schedule.org_assignment_access`), so the chart counts exactly the
students who can see the quiz.
"""

from datetime import datetime, timedelta

from bson import ObjectId

from app.core.schooling import LEVEL_NAMES, extract_level
from app.database.mongodb import db
from app.services.quiz_schedule import BLOCKED_STATUSES, SUBMIT_GRACE, latest_close

BUCKETS = ("not_scheduled", "not_started", "in_progress", "not_finished", "submitted")
NO_LEVEL = "No level"

# An attempt with no activity for this long is treated as abandoned even when
# its timer and the quiz window would still allow finishing.
IDLE_LIMIT = timedelta(hours=2)


def _access(student: dict, assignments: list[dict], quiz_level: str | None,
            group_members: dict[str, set]) -> str | None:
    """Mirror of `org_assignment_access`, against pre-fetched data:
    "granted", "org" (only via the school's assignment) or None."""
    sid = student.get("student_id")
    uid = str(student.get("_id"))
    year_group = student.get("year_group")
    org_id = student.get("organization_id")
    level = student.get("level") or extract_level(year_group)
    session_name = student.get("session")

    org_match = False
    for a in assignments:
        t = a.get("target_type")
        ids = a.get("target_ids", []) or []
        if t == "everyone":
            return "granted"
        if t == "individual" and (sid in ids or uid in ids):
            return "granted"
        if t == "year_group" and year_group in ids:
            return "granted"
        if t == "level" and level and level in ids and not org_id:
            sf = a.get("session_filter")
            if sf and sf == session_name:
                return "granted"
        if t == "session" and session_name and session_name in ids:
            return "granted"
        if t == "group" and any(
            gid in ids and (sid in members or uid in members)
            for gid, members in group_members.items()
        ):
            return "granted"
        if t == "organization" and org_id and org_id in ids:
            if not quiz_level or level == quiz_level:
                org_match = True
    return "org" if org_match else None


async def _reached_students(quiz: dict, assignments: list[dict]) -> list[tuple[dict, str]]:
    """[(student, access)] for every live student the quiz reaches."""
    if not assignments:
        return []

    group_ids = [
        gid for a in assignments if a.get("target_type") == "group"
        for gid in (a.get("target_ids") or [])
    ]
    group_members: dict[str, set] = {}
    if group_ids:
        oids = [ObjectId(g) for g in group_ids if ObjectId.is_valid(g)]
        async for g in db.groups.find({"_id": {"$in": oids}}, {"student_ids": 1}):
            group_members[str(g["_id"])] = set(g.get("student_ids") or [])

    # Narrow the student scan to plausible matches; _access decides for real.
    base = {"role": "student", "status": {"$nin": list(BLOCKED_STATUSES)}}
    query = base
    if not any(a.get("target_type") == "everyone" for a in assignments):
        ids_by_type: dict[str, set] = {}
        for a in assignments:
            ids_by_type.setdefault(a.get("target_type"), set()).update(a.get("target_ids") or [])
        person_ids = ids_by_type.get("individual", set()).union(*group_members.values())
        or_clauses: list[dict] = []
        if person_ids:
            or_clauses.append({"student_id": {"$in": list(person_ids)}})
            oids = [ObjectId(i) for i in person_ids if ObjectId.is_valid(i)]
            if oids:
                or_clauses.append({"_id": {"$in": oids}})
        for t, field in (("year_group", "year_group"), ("organization", "organization_id"),
                         ("session", "session")):
            if ids_by_type.get(t):
                or_clauses.append({field: {"$in": list(ids_by_type[t])}})
        if ids_by_type.get("level"):
            or_clauses.append({"organization_id": {"$in": [None, ""]}})
        if not or_clauses:
            return []
        query = {**base, "$or": or_clauses}

    projection = {"student_id": 1, "year_group": 1, "organization_id": 1,
                  "level": 1, "session": 1}
    out = []
    async for s in db.users.find(query, projection):
        if not s.get("student_id"):
            continue
        access = _access(s, assignments, quiz.get("level"), group_members)
        if access:
            out.append((s, access))
    return out


def _abandoned(attempt: dict, quiz_closed: bool, now: datetime) -> bool:
    if quiz_closed:
        return True
    started = attempt.get("started_at")
    total = attempt.get("total_duration_seconds") or 0
    if (attempt.get("timer_mode") == "overall" and total > 0
            and isinstance(started, datetime)
            and now > started + timedelta(seconds=total) + SUBMIT_GRACE):
        return True
    last = attempt.get("last_activity_at") or started
    return isinstance(last, datetime) and now - last > IDLE_LIMIT


async def _quiz_rows(quiz: dict, now: datetime) -> list[tuple[str, str]]:
    """[(level, bucket)] — one per student the quiz reaches."""
    qid = str(quiz["_id"])
    assignments = await db.quiz_assignments.find({"quiz_id": qid}).to_list(None)
    reached = await _reached_students(quiz, assignments)
    if not reached:
        return []

    submitted = set(await db.submissions.distinct("student_id", {"quiz_id": qid}))
    attempts = {
        a["student_id"]: a
        async for a in db.quiz_attempts.find(
            {"quiz_id": qid},
            {"student_id": 1, "status": 1, "started_at": 1, "last_activity_at": 1,
             "timer_mode": 1, "total_duration_seconds": 1},
        )
    }
    org_scheduled = set(await db.org_quiz_schedules.distinct("organization_id", {"quiz_id": qid}))
    solo_booked = set(await db.student_quiz_schedules.distinct("student_id", {"quiz_id": qid}))

    closes = latest_close(quiz.get("access_closes"))
    quiz_closed = bool(closes and now > closes + SUBMIT_GRACE)

    rows = []
    for s, access in reached:
        sid = s["student_id"]
        attempt = attempts.get(sid)
        if sid in submitted or (attempt and attempt.get("status") == "submitted"):
            bucket = "submitted"
        elif attempt:
            bucket = "not_finished" if _abandoned(attempt, quiz_closed, now) else "in_progress"
        else:
            org_id = s.get("organization_id")
            if org_id:
                booked = access == "granted" or org_id in org_scheduled
            else:
                booked = sid in solo_booked
            bucket = "not_started" if booked else "not_scheduled"
        level = s.get("level") or extract_level(s.get("year_group")) or NO_LEVEL
        rows.append((level, bucket))
    return rows


async def quiz_progress(quiz_id: str | None) -> dict:
    """Progress per level for one quiz, or summed over every non-draft quiz."""
    now = datetime.utcnow()
    all_quizzes = await db.quizzes.find(
        {"access_opens": {"$nin": [None, ""]}},
        {"title": 1, "level": 1, "access_opens": 1, "access_closes": 1},
    ).sort("access_opens", -1).to_list(None)

    if quiz_id:
        selected = [q for q in all_quizzes if str(q["_id"]) == quiz_id]
        if not selected and ObjectId.is_valid(quiz_id):
            # A draft (no start time yet) can still be looked at on its own.
            q = await db.quizzes.find_one(
                {"_id": ObjectId(quiz_id)},
                {"title": 1, "level": 1, "access_opens": 1, "access_closes": 1},
            )
            selected = [q] if q else []
    else:
        selected = all_quizzes

    counts: dict[str, dict[str, int]] = {}
    for quiz in selected:
        for level, bucket in await _quiz_rows(quiz, now):
            row = counts.setdefault(level, dict.fromkeys(BUCKETS, 0))
            row[bucket] += 1

    order = {name: i for i, name in enumerate(LEVEL_NAMES)}
    levels = [
        {"level": level, **row, "total": sum(row.values())}
        for level, row in sorted(counts.items(), key=lambda kv: order.get(kv[0], len(order)))
    ]
    totals = {b: sum(r[b] for r in levels) for b in BUCKETS}
    totals["total"] = sum(totals.values())

    return {
        "quiz_id": quiz_id,
        "quizzes": [
            {"id": str(q["_id"]), "title": q.get("title") or "Untitled",
             "level": q.get("level"), "access_opens": q.get("access_opens")}
            for q in all_quizzes
        ],
        "levels": levels,
        "totals": totals,
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
