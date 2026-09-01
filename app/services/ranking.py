from datetime import datetime

from pymongo import UpdateOne

from app.database.mongodb import db


# ─── Tie-breaking sort key ────────────────────────────────────────────────────

def _sort_key(submission: dict):
    """
    Priority:
    1. Highest score wins (DESC)
    2. Least time_taken wins (ASC)
    3. Earliest submitted_at wins (ASC)
    """
    submitted_at = submission.get("submitted_at")
    if isinstance(submitted_at, str):
        try:
            submitted_at = datetime.fromisoformat(submitted_at)
        except ValueError:
            submitted_at = datetime.max
    elif submitted_at is None:
        submitted_at = datetime.max

    return (
        -submission.get("score", 0),
        submission.get("time_taken", 0),
        submitted_at
    )


def _medal(position: int):
    return {1: "gold", 2: "silver", 3: "bronze"}.get(position)


# ─── Write rankings for one scope ─────────────────────────────────────────────

async def _write_scope_rankings(
    quiz_id: str,
    scope_type: str,
    scope_value: str | None,
    submissions: list,
    snapshot_at: datetime
):
    """
    Sort submissions by tie-break rules, assign positions,
    upsert into db.rankings one record per submission per scope.

    The ordering, positions and medals are unchanged — the per-document
    ``update_one`` calls are just batched into one ``bulk_write`` round trip
    per collection so a regen over N submissions is N inserts of latency,
    not N sequential round trips.
    """
    if not submissions:
        return

    sorted_subs = sorted(submissions, key=_sort_key)

    ranking_ops: list[UpdateOne] = []
    submission_ops: list[UpdateOne] = []

    for position, sub in enumerate(sorted_subs, start=1):
        ranking_doc = {
            "quiz_id": quiz_id,
            "student_id": sub["student_id"],
            "student_name": sub.get("student_name"),
            "scope_type": scope_type,
            "scope_value": scope_value,
            "position": position,
            "medal": _medal(position),
            "score": sub.get("score", 0),
            "percentage": sub.get("percentage", 0),
            "time_taken": sub.get("time_taken", 0),
            "submitted_at": sub.get("submitted_at"),
            "snapshot_at": snapshot_at,
            # Scope fields for easy filtering
            "country": sub.get("country"),
            "state": sub.get("state"),
            "year_group": sub.get("year_group"),
            "organization_id": sub.get("organization_id"),
        }

        # Upsert: one record per (quiz_id, student_id, scope_type)
        ranking_ops.append(UpdateOne(
            {
                "quiz_id": quiz_id,
                "student_id": sub["student_id"],
                "scope_type": scope_type
            },
            {"$set": ranking_doc},
            upsert=True
        ))

        # Also update the legacy rank field on the submission for backwards compat
        if scope_type == "global":
            submission_ops.append(UpdateOne(
                {"_id": sub["_id"]},
                {"$set": {"rank": position, "medal": _medal(position)}}
            ))

    if ranking_ops:
        await db.rankings.bulk_write(ranking_ops, ordered=False)
    if submission_ops:
        await db.submissions.bulk_write(submission_ops, ordered=False)


# ─── Main entry point ─────────────────────────────────────────────────────────

async def generate_rankings(quiz_id: str) -> bool:
    """
    Called after every submission.
    Fetches all submissions for the quiz and generates rankings
    for all 5 scopes: global, country, state, school, year_group.
    """
    submissions = await db.submissions.find(
        {"quiz_id": quiz_id}
    ).to_list(length=None)

    if not submissions:
        return True

    snapshot_at = datetime.utcnow()

    # ── Global ────────────────────────────────────────────────────────────────
    await _write_scope_rankings(
        quiz_id, "global", None, submissions, snapshot_at
    )

    # ── Country ───────────────────────────────────────────────────────────────
    country_map: dict[str, list] = {}
    for sub in submissions:
        c = sub.get("country")
        if c:
            country_map.setdefault(c, []).append(sub)

    for country, subs in country_map.items():
        await _write_scope_rankings(
            quiz_id, "country", country, subs, snapshot_at
        )

    # ── State ─────────────────────────────────────────────────────────────────
    state_map: dict[str, list] = {}
    for sub in submissions:
        s = sub.get("state")
        if s:
            state_map.setdefault(s, []).append(sub)

    for state, subs in state_map.items():
        await _write_scope_rankings(
            quiz_id, "state", state, subs, snapshot_at
        )

    # ── School (organization) ─────────────────────────────────────────────────
    school_map: dict[str, list] = {}
    for sub in submissions:
        org = sub.get("organization_id")
        if org:
            school_map.setdefault(org, []).append(sub)

    for org_id, subs in school_map.items():
        await _write_scope_rankings(
            quiz_id, "school", org_id, subs, snapshot_at
        )

    # ── Year Group ────────────────────────────────────────────────────────────
    year_map: dict[str, list] = {}
    for sub in submissions:
        yg = sub.get("year_group")
        if yg:
            year_map.setdefault(yg, []).append(sub)

    for year_group, subs in year_map.items():
        await _write_scope_rankings(
            quiz_id, "year_group", year_group, subs, snapshot_at
        )

    # Bust cached leaderboards for this quiz
    try:
        from app.core.cache import cache_delete_prefix
        await cache_delete_prefix(f"rank:{quiz_id}:")
    except Exception:
        pass

    return True
