from datetime import datetime, timedelta

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query

from app.core.cache import cache_get_json, cache_set_json
from app.core.security import get_current_admin
from app.database.mongodb import db
from app.services.quiz_progress import quiz_progress
from app.services.quiz_schedule import utc_iso

router = APIRouter(
    prefix="/admin",
    tags=["Admin"],
    dependencies=[Depends(get_current_admin)],
)


@router.get("/stats")
async def admin_stats():
    """
    Aggregate numbers for the admin dashboard tiles.

    Uses count/aggregate only — it never loads full collections, so it stays
    cheap as the data grows.
    """
    cached = await cache_get_json("admin:stats")
    if cached is not None:
        return cached

    now_iso = datetime.utcnow().isoformat()
    week_ago = datetime.utcnow() - timedelta(days=7)

    # ── Students ────────────────────────────────────────────────────────────
    # Counted the same way as the Solo Students and Organizations pages, so the
    # tile matches their totals: solo students, plus students of organizations
    # that still exist. A student left pointing at a deleted organization is
    # on neither page and isn't counted.
    org_ids = [str(o["_id"]) async for o in db.organizations.find({}, {"_id": 1})]
    students_query = {
        "role": "student",
        "status": {"$ne": "deleted"},
        "$or": [
            {"student_type": "solo"},
            {"student_type": "organization", "organization_id": {"$in": org_ids}},
        ],
    }
    total_students = await db.users.count_documents(students_query)
    active_students = await db.users.count_documents({**students_query, "status": "active"})
    students_this_week = await db.users.count_documents({
        **students_query,
        "created_at": {"$gte": week_ago},
    })

    # ── Quizzes ─────────────────────────────────────────────────────────────
    # access_opens / access_closes are stored as ISO strings (or null), so a
    # lexicographic comparison against an ISO "now" works — same pattern the
    # /quizzes/past endpoint uses.
    total_quizzes = await db.quizzes.count_documents({})
    live_quizzes = await db.quizzes.count_documents({
        "access_opens": {"$ne": None, "$lte": now_iso},
        "$or": [
            {"access_closes": None},
            {"access_closes": {"$exists": False}},
            {"access_closes": {"$gte": now_iso}},
        ],
    })

    # ── Average score ───────────────────────────────────────────────────────
    avg_rows = await db.submissions.aggregate([
        {"$group": {
            "_id": None,
            "avg_pct": {"$avg": "$percentage"},
            "count": {"$sum": 1},
        }},
    ]).to_list(1)

    if avg_rows and avg_rows[0].get("avg_pct") is not None:
        avg_percentage = round(avg_rows[0]["avg_pct"], 1)
        total_submissions = avg_rows[0]["count"]
    else:
        avg_percentage = None
        total_submissions = 0

    year_groups = sorted(
        yg for yg in await db.users.distinct("year_group", students_query) if yg
    )

    result = {
        "total_students": total_students,
        "active_students": active_students,
        "students_this_week": students_this_week,
        "total_quizzes": total_quizzes,
        "live_quizzes": live_quizzes,
        "avg_percentage": avg_percentage,
        "total_submissions": total_submissions,
        "year_groups": year_groups,
    }
    await cache_set_json("admin:stats", result, ttl=60)
    return result


def _quiz_status(access_opens, access_closes, now_iso: str) -> str:
    """Mirror of the frontend getStatus() so both agree."""
    if not access_opens:
        return "draft"
    if now_iso < access_opens:
        return "scheduled"
    if access_closes and now_iso > access_closes:
        return "closed"
    return "live"


async def _assigned_student_count(quiz_id: str, total_students: int) -> int:
    """
    How many students this quiz is assigned to. Resolves each assignment
    target type to student ids and counts the de-duplicated union.
    """
    assignments = await db.quiz_assignments.find({"quiz_id": quiz_id}).to_list(None)
    if not assignments:
        return 0

    year_groups: set[str] = set()
    org_ids: set[str] = set()
    group_ids: list[str] = []
    student_ids: set[str] = set()
    sessions: set[str] = set()
    # Level assignments reach solo students only, and only those registered
    # under the quiz's session — same rule as student-side access.
    level_clauses: list[dict] = []

    for a in assignments:
        t = a.get("target_type")
        ids = a.get("target_ids") or []
        if t == "everyone":
            return total_students
        if t == "year_group":
            year_groups.update(ids)
        elif t == "organization":
            org_ids.update(ids)
        elif t == "group":
            group_ids.extend(ids)
        elif t == "individual":
            student_ids.update(ids)
        elif t == "session":
            sessions.update(ids)
        elif t == "level" and ids and a.get("session_filter"):
            # A level quiz reaches solo students at that level registered
            # under its session; with no session it reaches nobody.
            level_clauses.append({
                "level": {"$in": ids},
                "organization_id": {"$in": [None, ""]},
                "session": a["session_filter"],
            })

    if group_ids:
        oids = [ObjectId(g) for g in group_ids if ObjectId.is_valid(g)]
        async for g in db.groups.find({"_id": {"$in": oids}}, {"student_ids": 1}):
            student_ids.update(g.get("student_ids", []))

    or_clauses = []
    if year_groups:
        or_clauses.append({"year_group": {"$in": list(year_groups)}})
    if org_ids:
        or_clauses.append({"organization_id": {"$in": list(org_ids)}})
    if sessions:
        or_clauses.append({"session": {"$in": list(sessions)}})
    or_clauses.extend(level_clauses)
    if or_clauses:
        async for u in db.users.find(
            {"role": "student", "$or": or_clauses}, {"student_id": 1}
        ):
            student_ids.add(u["student_id"])

    return len(student_ids)


@router.get("/organizations")
async def list_organizations(search: str | None = Query(None)):
    """
    Every registered organization with roster and licence counts, for the
    admin Organizations directory.
    """
    query: dict = {}
    if search and search.strip():
        import re as _re
        rx = {"$regex": _re.escape(search.strip()), "$options": "i"}
        query["$or"] = [{"name": rx}, {"contact_email": rx}, {"code": rx}]

    out = []
    async for org in db.organizations.find(query).sort("_id", -1):
        oid = str(org["_id"])
        base = {"role": "student", "organization_id": oid, "status": {"$ne": "deleted"}}
        student_count = await db.users.count_documents(base)
        licensed_count = await db.users.count_documents({**base, "licensed": {"$ne": False}})
        created = org.get("created_at")
        out.append({
            "id": oid,
            "name": org.get("name"),
            "contact_email": org.get("contact_email"),
            "code": org.get("code"),
            "is_verified": bool(org.get("is_verified")),
            "created_at": created.isoformat() if isinstance(created, datetime) else created,
            "seats_total": int(org.get("seats_total", 0) or 0),
            "student_count": student_count,
            "licensed_count": licensed_count,
            # Everything the organization entered at registration.
            "school_email": org.get("school_email"),
            "school_phone": org.get("school_phone"),
            "coordinator_name": org.get("coordinator_name"),
            "coordinator_email": org.get("coordinator_email"),
            "coordinator_phone": org.get("coordinator_phone"),
            "country": org.get("country"),
            "state": org.get("state"),
            "city": org.get("city"),
            "address": org.get("address"),
        })
    return out


@router.delete("/organizations/{org_id}")
async def delete_organization(org_id: str):
    """
    Permanently remove an organization and its roster — mirrors the solo
    student delete: blocked once any of its students has quiz results, so
    graded history is never silently lost.
    """
    if not ObjectId.is_valid(org_id):
        raise HTTPException(status_code=404, detail="Organization not found")
    org = await db.organizations.find_one({"_id": ObjectId(org_id)})
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")

    student_ids = [
        s["student_id"]
        async for s in db.users.find(
            {"role": "student", "organization_id": org_id}, {"student_id": 1}
        )
    ]

    if student_ids:
        has_result = await db.submissions.find_one({"student_id": {"$in": student_ids}})
        if has_result:
            raise HTTPException(
                status_code=409,
                detail=(
                    "This organization has students with quiz results and can no "
                    "longer be deleted. Remove those students individually first."
                ),
            )

    await db.organizations.delete_one({"_id": ObjectId(org_id)})

    if student_ids:
        await db.users.delete_many({"organization_id": org_id, "role": "student"})
        await db.quiz_attempts.delete_many({"student_id": {"$in": student_ids}})
        await db.student_credentials.delete_many({"organization_id": org_id})
        await db.groups.update_many({}, {"$pull": {"student_ids": {"$in": student_ids}}})
        await db.quiz_assignments.update_many(
            {"target_type": "individual"},
            {"$pull": {"target_ids": {"$in": student_ids}}},
        )

    await db.quiz_assignments.update_many(
        {"target_type": "organization"},
        {"$pull": {"target_ids": org_id}},
    )
    await db.org_quiz_schedules.delete_many({"organization_id": org_id})
    await db.payments.delete_many({"payer_type": "organization", "payer_id": org_id})

    return {"message": "Organization deleted"}


@router.get("/organizations/{org_id}/schedules")
async def organization_schedules(org_id: str):
    """Quiz windows this organization has set for its own students — shown to
    the admin on the organization detail page."""
    out = []
    async for s in db.org_quiz_schedules.find({"organization_id": org_id}):
        qid = s.get("quiz_id") or ""
        quiz = (
            await db.quizzes.find_one({"_id": ObjectId(qid)}, {"title": 1})
            if ObjectId.is_valid(qid)
            else None
        )
        # Skip schedules whose quiz has since been deleted — they're dead data.
        if not quiz:
            continue
        updated = s.get("updated_at")
        out.append({
            "quiz_id": qid,
            "quiz_title": quiz.get("title"),
            "opens_at": utc_iso(s.get("opens_at")),
            "closes_at": None,
            "updated_at": updated.isoformat() if isinstance(updated, datetime) else updated,
        })
    out.sort(key=lambda x: str(x.get("opens_at") or ""))
    return out


@router.get("/students/{student_id}/schedules")
async def admin_student_schedules(student_id: str):
    """Start times a solo student has booked for their assigned quizzes."""
    schedules = []
    async for s in db.student_quiz_schedules.find({"student_id": student_id}):
        qid = s.get("quiz_id") or ""
        quiz = (
            await db.quizzes.find_one({"_id": ObjectId(qid)}, {"title": 1})
            if ObjectId.is_valid(qid)
            else None
        )
        if not quiz:
            continue
        opens = s.get("opens_at")
        submitted = bool(await db.submissions.find_one({"student_id": student_id, "quiz_id": qid}))
        schedules.append({
            "quiz_id": qid,
            "quiz_title": quiz.get("title"),
            "opens_at": utc_iso(opens),
            "closes_at": None,
            "submitted": submitted,
        })
    schedules.sort(key=lambda x: str(x.get("opens_at") or ""))
    return schedules


@router.get("/quiz-progress")
async def admin_quiz_progress(quiz_id: str | None = Query(None)):
    """Per-level counts of students who haven't scheduled, haven't started,
    are taking, abandoned, or submitted a quiz (all non-draft quizzes when
    `quiz_id` is omitted). Cached for a minute — it scans every assigned
    student."""
    key = f"admin:quiz-progress:{quiz_id or 'all'}"
    cached = await cache_get_json(key)
    if cached is not None:
        return cached
    result = await quiz_progress(quiz_id)
    await cache_set_json(key, result, ttl=60)
    return result


@router.get("/recent-quizzes")
async def recent_quizzes(limit: int = Query(5, ge=1, le=20)):
    """Most recently created quizzes with live submission / assignment counts."""
    now_iso = datetime.utcnow().isoformat()
    total_students = await db.users.count_documents({"role": "student"})

    quizzes = await db.quizzes.find().sort("_id", -1).limit(limit).to_list(limit)

    out = []
    for q in quizzes:
        qid = str(q["_id"])
        submitted = await db.submissions.count_documents({"quiz_id": qid})
        assigned = await _assigned_student_count(qid, total_students)
        out.append({
            "id": qid,
            "title": q.get("title") or "Untitled",
            "status": _quiz_status(q.get("access_opens"), q.get("access_closes"), now_iso),
            "access_opens": q.get("access_opens"),
            "question_count": len(q.get("questions") or []),
            "submitted": submitted,
            "assigned": assigned,
        })
    return out
