"""
Database index definitions.

Most entries mirror a query filter / sort that already exists in the
codebase and change performance only. The uniqueness and TTL entries at the
end also enforce behaviour (no duplicates; expiring rows).

`create_index` is idempotent: if an equivalent index already exists Mongo does
nothing, so this is safe to run on every startup and safe to run by hand.

The unique indexes at the end back up the routes' `find_one` checks, which
can't stop two simultaneous requests. A unique index can't be built over
existing duplicates; if that happens it is logged and the rest still apply.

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

    # Admin quiz-progress chart: every attempt for a quiz.
    ("quiz_attempts", [("quiz_id", ASCENDING), ("status", ASCENDING)],
     {"name": "quiz_id_1_status_1"}),

    # Exam Monitor: date-range scan of attempts, newest first.
    ("quiz_attempts", [("started_at", DESCENDING)], {"name": "started_at_-1"}),

    # Exam Monitor Recent Activity feed + per-attempt event log.
    ("attempt_activity", [("at", DESCENDING)], {"name": "at_-1"}),
    ("attempt_activity", [("attempt_id", ASCENDING), ("at", DESCENDING)],
     {"name": "attempt_id_1_at_-1"}),

    # Exam Monitor Chat View: thread fetch (`_id > after`) and unread counts.
    ("attempt_chat", [("attempt_id", ASCENDING), ("_id", ASCENDING)],
     {"name": "attempt_id_1__id_1"}),
    ("attempt_chat", [("attempt_id", ASCENDING), ("sender", ASCENDING), ("read", ASCENDING)],
     {"name": "attempt_id_1_sender_1_read_1"}),

    ("exam_feedback", [("attempt_id", ASCENDING)], {"name": "attempt_id_1", "unique": True}),
    ("exam_feedback", [("at", DESCENDING)], {"name": "at_-1"}),

    # ── quiz schedules ───────────────────────────────────────────────────────
    # quiz_reminders: find({"opens_at": {"$gt": .., "$lte": ..}}) every minute.
    ("org_quiz_schedules", [("opens_at", ASCENDING)], {"name": "opens_at_1"}),
    ("student_quiz_schedules", [("opens_at", ASCENDING)], {"name": "opens_at_1"}),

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
    ("payments", [("airwallex_payment_intent_id", ASCENDING)],
     {"name": "airwallex_payment_intent_id_1"}),
    ("payments", [("free_checkout_id", ASCENDING)], {"name": "free_checkout_id_1"}),
    # Payments taken before the move to Airwallex — still looked up by
    # old success links and shown on invoices.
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

    # ── promotions ───────────────────────────────────────────────────────────
    # Per-coupon usage pages, a payer's own uses (per-account limit), and the
    # payer's unfinished checkouts released when a new one starts.
    ("coupon_redemptions", [("coupon_id", ASCENDING), ("created_at", DESCENDING)],
     {"name": "coupon_id_1_created_at_-1"}),
    ("coupon_redemptions",
     [("payer_id", ASCENDING), ("payer_type", ASCENDING), ("status", ASCENDING)],
     {"name": "payer_id_1_payer_type_1_status_1"}),
    ("coupon_redemptions", [("status", ASCENDING), ("created_at", ASCENDING)],
     {"name": "status_1_created_at_1"}),
    ("referrals", [("referrer_id", ASCENDING), ("status", ASCENDING)],
     {"name": "referrer_id_1_status_1"}),
    ("referrals", [("signed_up_at", DESCENDING)], {"name": "signed_up_at_-1"}),
    ("wallet_transactions", [("user_id", ASCENDING), ("created_at", DESCENDING)],
     {"name": "user_id_1_created_at_-1"}),
    ("wallet_transactions", [("payment_id", ASCENDING)], {"name": "payment_id_1"}),
    ("promotion_audit", [("created_at", DESCENDING)], {"name": "created_at_-1"}),
    ("org_referrals", [("referrer_org_id", ASCENDING), ("status", ASCENDING)],
     {"name": "referrer_org_id_1_status_1"}),
    ("org_referrals", [("signed_up_at", DESCENDING)], {"name": "signed_up_at_-1"}),
    ("org_referral_rewards", [("org_id", ASCENDING)], {"name": "org_id_1"}),
    ("promotion_audit", [("coupon_id", ASCENDING)], {"name": "coupon_id_1"}),

    # ── organizations ────────────────────────────────────────────────────────
    ("organizations", [("contact_email", ASCENDING)], {"name": "contact_email_1"}),
    ("organizations", [("code", ASCENDING)], {"name": "code_1"}),

    # ── notifications ────────────────────────────────────────────────────────
    ("notifications", [("student_id", ASCENDING)], {"name": "student_id_1"}),

    # ── announcements (admin "Notifications") ─────────────────────────────────
    ("announcements", [("audience.type", ASCENDING), ("audience.value", ASCENDING)],
     {"name": "audience_1"}),

    # ── exams ────────────────────────────────────────────────────────────────
    # Public share links: one exam per token (only exams assigned to Links have one).
    ("quizzes", [("public_token", ASCENDING)],
     {"name": "uniq_public_token", "unique": True, "partialFilterExpression": {"public_token": {"$type": "string"}}}),

    # ── uniqueness ───────────────────────────────────────────────────────────
    # The find_one-then-insert checks in the routes can't stop two requests
    # that arrive together; these make the database refuse the second one
    # (routes turn the DuplicateKeyError into a normal 400). Partial filters
    # skip documents without the field (e.g. students with no email), and
    # keep these distinct from the plain indexes above on the same keys.
    # If existing data already holds duplicates, creation fails and is logged
    # — clean the duplicates up and restart to enable it.
    ("users", [("email", ASCENDING)],
     {"name": "uniq_email", "unique": True,
      "partialFilterExpression": {"email": {"$type": "string"}}}),
    ("users", [("username", ASCENDING)],
     {"name": "uniq_username", "unique": True,
      "partialFilterExpression": {"username": {"$type": "string"}}}),
    ("users", [("student_id", ASCENDING)],
     {"name": "uniq_student_id", "unique": True,
      "partialFilterExpression": {"student_id": {"$type": "string"}}}),
    ("organizations", [("contact_email", ASCENDING)],
     {"name": "uniq_contact_email", "unique": True,
      "partialFilterExpression": {"contact_email": {"$type": "string"}}}),
    # One submission per student per quiz.
    ("submissions", [("student_id", ASCENDING), ("quiz_id", ASCENDING)],
     {"name": "uniq_student_quiz", "unique": True,
      "partialFilterExpression": {"student_id": {"$type": "string"}}}),

    # One coupon per code, one referral code per student, and a friend can
    # only be referred once.
    ("coupons", [("code", ASCENDING)], {"name": "uniq_code", "unique": True}),
    ("users", [("referral_code", ASCENDING)],
     {"name": "uniq_referral_code", "unique": True,
      "partialFilterExpression": {"referral_code": {"$type": "string"}}}),
    ("referrals", [("referred_id", ASCENDING)], {"name": "uniq_referred_id", "unique": True}),
    ("organizations", [("org_referral_code", ASCENDING)],
     {"name": "uniq_org_referral_code", "unique": True,
      "partialFilterExpression": {"org_referral_code": {"$type": "string"}}}),
    ("org_referrals", [("referred_org_id", ASCENDING)],
     {"name": "uniq_referred_org_id", "unique": True}),

    # ── student_credentials ──────────────────────────────────────────────────
    # One saved login per student; listed per organization.
    ("student_credentials", [("student_id", ASCENDING)],
     {"name": "uniq_student_id", "unique": True}),
    ("student_credentials", [("organization_id", ASCENDING), ("created_at", ASCENDING)],
     {"name": "organization_id_1_created_at_1"}),

    # ── signup_attempts ──────────────────────────────────────────────────────
    # Guess counters / resend cooldowns for signup codes; Mongo deletes each
    # row once expires_at passes.
    ("signup_attempts", [("expires_at", ASCENDING)],
     {"name": "expires_at_ttl", "expireAfterSeconds": 0}),

    # ── question bank ────────────────────────────────────────────────────────
    ("bank_questions", [("section_id", ASCENDING), ("_id", DESCENDING)],
     {"name": "section_id_1__id_-1"}),
    ("bank_questions", [("direction_id", ASCENDING)], {"name": "direction_id_1"}),
    ("bank_questions", [("difficulty", ASCENDING)], {"name": "difficulty_1"}),
    ("bank_questions", [("type", ASCENDING), ("status", ASCENDING)],
     {"name": "type_1_status_1"}),
    ("bank_questions", [("tags", ASCENDING)], {"name": "tags_1"}),
    # Names are unique case-insensitively (name_key is the lower-cased name).
    ("bank_sections", [("name_key", ASCENDING)], {"name": "uniq_name_key", "unique": True}),
    ("bank_difficulties", [("name_key", ASCENDING)], {"name": "uniq_name_key", "unique": True}),

    # ── quiz_reminders ───────────────────────────────────────────────────────
    # One "starts in 1 hour" email per student per booked start time; the
    # claim is the insert, so this index is what prevents double sends.
    ("quiz_reminders", [("quiz_id", ASCENDING), ("student_id", ASCENDING), ("opens_at", ASCENDING)],
     {"name": "uniq_quiz_student_opens", "unique": True}),
    # Claims are only needed until the quiz has started; keep 30 days.
    ("quiz_reminders", [("created_at", ASCENDING)],
     {"name": "created_at_ttl", "expireAfterSeconds": 30 * 24 * 3600}),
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
