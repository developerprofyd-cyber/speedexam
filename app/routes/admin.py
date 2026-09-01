from datetime import datetime, timedelta

from bson import ObjectId
from fastapi import APIRouter, Query

from app.core.cache import cache_get_json, cache_set_json
from app.database.mongodb import db

router = APIRouter(
    prefix="/admin",
    tags=["Admin"],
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
    total_students = await db.users.count_documents({"role": "student"})
    active_students = await db.users.count_documents({
        "role": "student", "status": "active",
    })
    students_this_week = await db.users.count_documents({
        "role": "student",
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
        yg for yg in await db.users.distinct("year_group", {"role": "student"}) if yg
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

    if group_ids:
        oids = [ObjectId(g) for g in group_ids if ObjectId.is_valid(g)]
        async for g in db.groups.find({"_id": {"$in": oids}}, {"student_ids": 1}):
            student_ids.update(g.get("student_ids", []))

    or_clauses = []
    if year_groups:
        or_clauses.append({"year_group": {"$in": list(year_groups)}})
    if org_ids:
        or_clauses.append({"organization_id": {"$in": list(org_ids)}})
    if or_clauses:
        async for u in db.users.find(
            {"role": "student", "$or": or_clauses}, {"student_id": 1}
        ):
            student_ids.add(u["student_id"])

    return len(student_ids)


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
