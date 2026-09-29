"""
Database index definitions.

Every entry here mirrors a query filter / sort that already exists in the
codebase — creating these indexes changes performance only, never behaviour.

`create_index` is idempotent: if an equivalent index already exists Mongo does
nothing, so this is safe to run on every startup and safe to run by hand.

Nothing here is a UNIQUE index. The application already guards inserts with
explicit `find_one` checks, and a unique index built on top of pre-existing
duplicate data would fail. Adding uniqueness is a separate, deliberate step.

"""

import logging

from pymongo import ASCENDING, DESCENDING

from app.database.mongodb import db

logger = logging.getLogger(__name__)


# (collection, [(field, direction), ...], {options})
INDEXES: list[tuple[str, list[tuple[str, int]], dict]] = [
    # ── users ────────────────────────────────────────────────────────────────
    # Looked up by student_id on almost every student-facing request.
    ("users", [("student_id", ASCENDING)], {"name": "student_id_1"}),
    # Login, registration dedupe, password-reset flows.
    ("users", [("email", ASCENDING)], {"name": "email_1"}),
    # Sign-in for organization students who have no email address.
    ("users", [("username", ASCENDING)], {"name": "username_1"}),
    # Directory listings: find({"role": "student"}) — prefix of this compound.
    # Also serves find({"role": .., "organization_id": ..}).
    ("users", [("role", ASCENDING), ("organization_id", ASCENDING)],
     {"name": "role_1_organization_id_1"}),
    # find({"role": "student", "year_group": ..}).
    ("users", [("role", ASCENDING), ("year_group", ASCENDING)],
     {"name": "role_1_year_group_1"}),
    # Unpaid-students report: role + subscription_status.
    ("users", [("role", ASCENDING), ("subscription_status", ASCENDING)],
     {"name": "role_1_subscription_status_1"}),
    # get_org_students: find({"student_type": "organization", "organization_id": ..}).
    ("users", [("student_type", ASCENDING), ("organization_id", ASCENDING)],
     {"name": "student_type_1_organization_id_1"}),

    # ── submissions ──────────────────────────────────────────────────────────
    # ranking.generate_rankings + per-quiz result/export queries.
    ("submissions", [("quiz_id", ASCENDING)], {"name": "quiz_id_1"}),
    # "already submitted?" checks, student result lists, per-student counts
    # (the {student_id} prefix covers find({"student_id": ..})).
    ("submissions", [("student_id", ASCENDING), ("quiz_id", ASCENDING)],
     {"name": "student_id_1_quiz_id_1"}),
    # Organisation leaderboard / top-performer aggregations.
    ("submissions", [("organization_id", ASCENDING)], {"name": "organization_id_1"}),

    # ── quiz_assignments ─────────────────────────────────────────────────────
    # get_quiz access loop: find({"quiz_id": ..}).
    ("quiz_assignments", [("quiz_id", ASCENDING)], {"name": "quiz_id_1"}),
    # available-quizzes / dashboard: $or over target_type + target_ids.
    ("quiz_assignments", [("target_type", ASCENDING), ("target_ids", ASCENDING)],
     {"name": "target_type_1_target_ids_1"}),

    # ── quiz_attempts ────────────────────────────────────────────────────────
    # start / resume: find({"quiz_id": .., "student_id": .., "status": ..}).
    ("quiz_attempts",
     [("quiz_id", ASCENDING), ("student_id", ASCENDING), ("status", ASCENDING)],
     {"name": "quiz_id_1_student_id_1_status_1"}),

    # ── rankings ─────────────────────────────────────────────────────────────
    # _get_scope_rankings: find({"quiz_id": .., "scope_type": .., "scope_value": ..})
    # .sort("position", 1)[.limit(n)] — includes position so the sort (and any
    # limit) is index-backed instead of an in-memory sort of the whole scope.
    # Supersedes the older 3-field index below, which is now a redundant
    # prefix of this one but is left in place rather than dropped here.
    ("rankings",
     [("quiz_id", ASCENDING), ("scope_type", ASCENDING), ("scope_value", ASCENDING), ("position", ASCENDING)],
     {"name": "quiz_id_1_scope_type_1_scope_value_1_position_1"}),
    ("rankings",
     [("quiz_id", ASCENDING), ("scope_type", ASCENDING), ("scope_value", ASCENDING)],
     {"name": "quiz_id_1_scope_type_1_scope_value_1"}),
    # generate_rankings upsert key: {quiz_id, student_id, scope_type}.
    ("rankings",
     [("quiz_id", ASCENDING), ("student_id", ASCENDING), ("scope_type", ASCENDING)],
     {"name": "quiz_id_1_student_id_1_scope_type_1"}),
    # student_rankings: find({"student_id": ..[, "quiz_id": ..]}).
    ("rankings", [("student_id", ASCENDING), ("quiz_id", ASCENDING)],
     {"name": "student_id_1_quiz_id_1"}),

    # ── groups ───────────────────────────────────────────────────────────────
    # distinct("_id", {"student_ids": {"$in": [..]}}) on every student quiz load
    # (multikey index over the array).
    ("groups", [("student_ids", ASCENDING)], {"name": "student_ids_1"}),
    # Duplicate-name guard on create/update.
    ("groups", [("name", ASCENDING)], {"name": "name_1"}),

    # ── blogs ────────────────────────────────────────────────────────────────
    ("blogs", [("slug", ASCENDING)], {"name": "slug_1"}),
    ("blogs", [("status", ASCENDING), ("created_at", DESCENDING)],
     {"name": "status_1_created_at_-1"}),
    ("blogs", [("tags", ASCENDING)], {"name": "tags_1"}),

    # ── payments ─────────────────────────────────────────────────────────────
    ("payments", [("stripe_session_id", ASCENDING)], {"name": "stripe_session_id_1"}),
    ("payments",
     [("payer_id", ASCENDING), ("payer_type", ASCENDING), ("status", ASCENDING)],
     {"name": "payer_id_1_payer_type_1_status_1"}),

    # ── invoices ─────────────────────────────────────────────────────────────
    # Listing a payer's invoices, and the "does this payment already have one"
    # check that keeps issuing idempotent.
    ("invoices", [("payer_id", ASCENDING), ("payer_type", ASCENDING)],
     {"name": "payer_id_1_payer_type_1"}),
    ("invoices", [("payment_id", ASCENDING)], {"name": "payment_id_1"}),

    # ── organizations ────────────────────────────────────────────────────────
    ("organizations", [("contact_email", ASCENDING)], {"name": "contact_email_1"}),
    ("organizations", [("code", ASCENDING)], {"name": "code_1"}),

    # ── notifications ────────────────────────────────────────────────────────
    ("notifications", [("student_id", ASCENDING)], {"name": "student_id_1"}),
]


async def ensure_indexes() -> None:
    """
    Create every index in INDEXES if it does not already exist.

    Failures are logged and swallowed — a missing index must never stop the
    API from serving requests.
    """
    created = 0
    for collection_name, keys, options in INDEXES:
        try:
            await db[collection_name].create_index(keys, **options)
            created += 1
        except Exception as exc:  # noqa: BLE001 - index build must not break startup
            logger.warning(
                "Could not ensure index %s on %s: %s",
                options.get("name"), collection_name, exc,
            )
    logger.info("Index check complete (%d/%d ensured)", created, len(INDEXES))
