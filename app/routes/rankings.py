from fastapi import APIRouter, Depends, HTTPException, Query
from bson import ObjectId
from app.core.cache import cache_get_json, cache_set_json
from app.core.security import get_current_admin, viewer_is_admin
from app.database.mongodb import db
from app.services.ranking import generate_rankings
from app.services.results_visibility import results_visible


async def _rankings_hidden(quiz_id: str, is_admin: bool) -> bool:
    """True when this quiz's rankings must stay hidden from the caller."""
    if is_admin:
        return False
    quiz = (
        await db.quizzes.find_one({"_id": ObjectId(quiz_id)})
        if ObjectId.is_valid(quiz_id)
        else None
    )
    return not results_visible(quiz)

router = APIRouter(
    prefix="/rankings",
    tags=["Rankings"]
)


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _serialize(doc: dict) -> dict:
    doc["_id"] = str(doc["_id"])
    return doc


async def _get_scope_rankings(
    quiz_id: str,
    scope_type: str,
    scope_value: str | None = None,
    limit: int | None = None,
) -> list:
    """
    limit=None returns everything (needed by the admin results page for its
    full searchable table / CSV export). Anything calling this just to show a
    student their own rank should use GET /rankings/student/{student_id}
    instead — an indexed point-lookup — rather than pass a limit here and
    scan for one entry.
    """
    cache_key = f"rank:{quiz_id}:{scope_type}:{scope_value or ''}:{limit or 'all'}"
    cached = await cache_get_json(cache_key)
    if cached is not None:
        return cached

    query: dict = {"quiz_id": quiz_id, "scope_type": scope_type}
    if scope_value:
        query["scope_value"] = scope_value

    cursor = db.rankings.find(query).sort("position", 1)
    if limit:
        cursor = cursor.limit(limit)

    results = []
    async for doc in cursor:
        results.append(_serialize(doc))

    await cache_set_json(cache_key, results, ttl=60)
    return results


# ─── Per-Quiz Rankings ────────────────────────────────────────────────────────

_LimitQuery = Query(None, ge=1, le=5000, description="Cap the result count; omit for everything (admin export/table use).")


@router.get("/{quiz_id}/global")
async def global_rankings(
    quiz_id: str, is_admin: bool = Depends(viewer_is_admin), limit: int | None = _LimitQuery
):
    """All students ranked globally for this quiz."""
    if await _rankings_hidden(quiz_id, is_admin):
        return []
    return await _get_scope_rankings(quiz_id, "global", limit=limit)


@router.get("/{quiz_id}/country/{country}")
async def country_rankings(
    quiz_id: str, country: str, is_admin: bool = Depends(viewer_is_admin), limit: int | None = _LimitQuery
):
    """Rankings within a specific country for this quiz."""
    if await _rankings_hidden(quiz_id, is_admin):
        return []
    return await _get_scope_rankings(quiz_id, "country", country, limit=limit)


@router.get("/{quiz_id}/state/{state}")
async def state_rankings(
    quiz_id: str, state: str, is_admin: bool = Depends(viewer_is_admin), limit: int | None = _LimitQuery
):
    """Rankings within a specific state/province for this quiz."""
    if await _rankings_hidden(quiz_id, is_admin):
        return []
    return await _get_scope_rankings(quiz_id, "state", state, limit=limit)


@router.get("/{quiz_id}/school/{org_id}")
async def school_rankings(
    quiz_id: str, org_id: str, is_admin: bool = Depends(viewer_is_admin), limit: int | None = _LimitQuery
):
    """Rankings within a specific school/organization for this quiz."""
    if await _rankings_hidden(quiz_id, is_admin):
        return []
    return await _get_scope_rankings(quiz_id, "school", org_id, limit=limit)


@router.get("/{quiz_id}/year-group/{year_group}")
async def year_group_rankings(
    quiz_id: str, year_group: str, is_admin: bool = Depends(viewer_is_admin), limit: int | None = _LimitQuery
):
    """Rankings within a specific year group/grade for this quiz."""
    if await _rankings_hidden(quiz_id, is_admin):
        return []
    return await _get_scope_rankings(quiz_id, "year_group", year_group, limit=limit)


@router.get("/{quiz_id}")
async def quiz_leaderboard(
    quiz_id: str, is_admin: bool = Depends(viewer_is_admin), limit: int | None = _LimitQuery
):
    """
    Default leaderboard for a quiz — returns global scope.
    Kept for backwards compatibility with existing frontend calls.
    """
    if await _rankings_hidden(quiz_id, is_admin):
        return []
    return await _get_scope_rankings(quiz_id, "global", limit=limit)


# ─── Global Leaderboard (across all quizzes) ──────────────────────────────────

@router.get("/leaderboard/global")
async def global_leaderboard(
    limit: int = Query(50, ge=1, le=200),
    country: str = Query(None),
    year_group: str = Query(None),
    org_id: str = Query(None)
):
    """
    Top N students across ALL quizzes by total score.
    Optionally filter by country, year_group, or organization.
    """
    # Build match filter on submissions
    match: dict = {}
    if country:
        match["country"] = country
    if year_group:
        match["year_group"] = year_group
    if org_id:
        match["organization_id"] = org_id

    pipeline = [
        {"$match": match} if match else {"$match": {}},
        {
            "$group": {
                "_id": "$student_id",
                "student_name": {"$first": "$student_name"},
                "country": {"$first": "$country"},
                "state": {"$first": "$state"},
                "year_group": {"$first": "$year_group"},
                "organization_id": {"$first": "$organization_id"},
                "total_score": {"$sum": "$score"},
                "total_attempts": {"$sum": 1},
                "avg_percentage": {"$avg": "$percentage"},
                "best_score": {"$max": "$score"},
                "total_time": {"$sum": "$time_taken"},
            }
        },
        {"$sort": {"total_score": -1, "total_time": 1}},
        {"$limit": limit}
    ]

    leaderboard = []
    position = 1
    async for row in db.submissions.aggregate(pipeline):
        leaderboard.append({
            "position": position,
            "student_id": row["_id"],
            "student_name": row.get("student_name"),
            "country": row.get("country"),
            "state": row.get("state"),
            "year_group": row.get("year_group"),
            "organization_id": row.get("organization_id"),
            "total_score": row["total_score"],
            "total_attempts": row["total_attempts"],
            "avg_percentage": round(row["avg_percentage"], 2),
            "best_score": row["best_score"],
            "medal": {1: "gold", 2: "silver", 3: "bronze"}.get(position)
        })
        position += 1

    return leaderboard


# ─── Regenerate Rankings ──────────────────────────────────────────────────────

@router.post("/generate/{quiz_id}")
async def regenerate_rankings(quiz_id: str, admin: dict = Depends(get_current_admin)):
    """
    Manually trigger ranking generation for a quiz.
    Useful after admin edits or data corrections.
    """
    if not ObjectId.is_valid(quiz_id):
        raise HTTPException(status_code=400, detail="Invalid Quiz ID format")

    quiz = await db.quizzes.find_one({"_id": ObjectId(quiz_id)})
    if not quiz:
        raise HTTPException(status_code=404, detail="Quiz not found")

    await generate_rankings(quiz_id)
    return {"message": f"Rankings regenerated for quiz {quiz_id}"}


# ─── Student's ranking positions across all scopes ────────────────────────────

@router.get("/student/{student_id}")
async def student_rankings(
    student_id: str,
    quiz_id: str = Query(None, description="Filter to a specific quiz"),
    is_admin: bool = Depends(viewer_is_admin),
):
    """
    All ranking positions for a student across all scopes.
    Optionally filter to a specific quiz.
    Ranking rows for quizzes whose results are still hidden are omitted
    for non-admin callers.
    """
    query: dict = {"student_id": student_id}
    if quiz_id:
        query["quiz_id"] = quiz_id

    visible_cache: dict = {}
    results = []
    async for doc in db.rankings.find(query).sort("snapshot_at", -1):
        if not is_admin:
            qid = doc.get("quiz_id")
            if qid not in visible_cache:
                q = await db.quizzes.find_one({"_id": ObjectId(qid)}) if ObjectId.is_valid(str(qid)) else None
                visible_cache[qid] = results_visible(q)
            if not visible_cache[qid]:
                continue
        results.append(_serialize(doc))

    return results
