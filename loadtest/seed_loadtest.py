"""
Seed data for the Locust load test.

Creates:
  * one quiz  (title "__loadtest_quiz__")
  * one "everyone" assignment for it
  * N student accounts  (email loadtest+<i>@questx.test, student_id loadtest-<i>)

and writes ./config.json which locustfile.py reads.

Usage (repo root, venv active):

    python -m loadtest.seed_loadtest --num 5000

Re-run any time — it upserts the quiz/assignment and skips students that
already exist. To wipe everything afterwards: python -m loadtest.cleanup_loadtest
"""

import argparse
import asyncio
import json
import os
from datetime import datetime, timedelta
from pathlib import Path

from pymongo import UpdateOne

from app.core.security import hash_password
from app.database.mongodb import db

QUIZ_TITLE = "__loadtest_quiz__"
# example.com is RFC-2606 reserved and passes pydantic's EmailStr validation
# (a `.test` TLD is rejected as a special-use domain).
EMAIL_PATTERN = "loadtest+{i}@example.com"
CONFIG_PATH = Path(__file__).parent / "config.json"


def _build_questions(n: int) -> list[dict]:
    return [
        {
            "id": f"q{k+1}",
            "question_type": "mcq",
            "text": f"Load-test question {k + 1}?",
            "options": ["A", "B", "C", "D"],
            "correct_answer": str(k % 4),
            "image_url": None,
            "marks": 1,
        }
        for k in range(n)
    ]


DEFAULT_SETTINGS = {
    "allowBack": True, "allowSkip": True, "allowEdit": True, "allowEarlySubmit": True,
    "showCalculator": False, "showQuestionPanel": True, "showProgressBar": True,
    "autoSubmitOnTime": True,
    "fullscreenEnforce": False, "disableRightClick": False, "disableCopyPaste": False,
    "tabSwitchWarning": False,
    "playBackgroundMusic": False, "playCorrectSound": False, "playWrongSound": False,
    "playCountdownAlert": False,
    "violation_limit": 5,
}


async def seed(num_students: int, num_questions: int, password: str,
               year_group: str, country: str) -> None:
    questions = _build_questions(num_questions)

    # ── Quiz ────────────────────────────────────────────────────────────────
    existing = await db.quizzes.find_one({"title": QUIZ_TITLE})
    quiz_doc = {
        "title": QUIZ_TITLE,
        "description": "Automated load-test quiz. Safe to delete.",
        "access_type": "Student Login Portal",
        "access_opens": None,
        "access_closes": None,
        "timer_mode": "overall",
        "timer_value": "60",
        "questions": questions,
        "settings": DEFAULT_SETTINGS,
        "created_at": datetime.utcnow(),
    }
    if existing:
        quiz_id = str(existing["_id"])
        await db.quizzes.update_one({"_id": existing["_id"]}, {"$set": quiz_doc})
    else:
        res = await db.quizzes.insert_one(quiz_doc)
        quiz_id = str(res.inserted_id)
    print(f"quiz_id = {quiz_id}")

    # ── Assignment (everyone) ───────────────────────────────────────────────
    await db.quiz_assignments.update_one(
        {"quiz_id": quiz_id, "target_type": "everyone"},
        {"$set": {"quiz_id": quiz_id, "target_type": "everyone",
                  "target_ids": [], "assigned_at": datetime.utcnow().isoformat()}},
        upsert=True,
    )

    # ── Students ────────────────────────────────────────────────────────────
    emails = [EMAIL_PATTERN.format(i=i) for i in range(num_students)]
    have = set()
    async for u in db.users.find({"email": {"$in": emails}}, {"email": 1}):
        have.add(u["email"])
    print(f"{len(have)} of {num_students} test students already exist")

    # One bcrypt hash reused for every test account — login still verifies fine
    # and this keeps seeding fast.
    shared_hash = hash_password(password)
    now = datetime.utcnow()

    to_insert = []
    for i, email in enumerate(emails):
        if email in have:
            continue
        to_insert.append({
            "student_id": f"loadtest-{i}",
            "first_name": "Load", "last_name": f"Test{i}",
            "name": f"Load Test{i}",
            "email": email,
            "password": shared_hash,
            "role": "student",
            "student_type": "solo",
            "year_group": year_group,
            "organization_id": None,
            "organization_name": None,
            "country": country,
            "state": None,
            "status": "active",
            "is_verified": True,
            # Solo students need active paid access to open a quiz — grant it so
            # the load test exercises the quiz flow, not the paywall.
            "subscription_status": "active",
            "subscription_source": "loadtest",
            "created_at": now,
        })

    for j in range(0, len(to_insert), 1000):
        batch = to_insert[j:j + 1000]
        await db.users.insert_many(batch, ordered=False)
        print(f"inserted {j + len(batch)}/{len(to_insert)} new students")

    # ── Self-scheduled access ───────────────────────────────────────────────
    # Solo students must book a start window for a quiz before enforce_quiz_access
    # (app/services/quiz_schedule.py) lets them view or start it — without this,
    # every seeded student gets 403 "not_scheduled" on get_quiz/start_attempt.
    # Book one far enough in the past/future to cover the whole load test.
    opens_iso = (now - timedelta(days=1)).isoformat() + "Z"
    closes_iso = (now + timedelta(days=365)).isoformat() + "Z"
    schedule_ops = [
        UpdateOne(
            {"student_id": f"loadtest-{i}", "quiz_id": quiz_id},
            {
                "$set": {
                    "student_id": f"loadtest-{i}", "quiz_id": quiz_id,
                    "opens_at": opens_iso, "closes_at": closes_iso,
                    "updated_at": now,
                },
                "$setOnInsert": {"created_at": now},
            },
            upsert=True,
        )
        for i in range(num_students)
    ]
    for j in range(0, len(schedule_ops), 1000):
        batch = schedule_ops[j:j + 1000]
        await db.student_quiz_schedules.bulk_write(batch, ordered=False)
        print(f"scheduled {j + len(batch)}/{len(schedule_ops)} students")

    # ── config.json ─────────────────────────────────────────────────────────
    CONFIG_PATH.write_text(json.dumps({
        "quiz_id": quiz_id,
        "num_students": num_students,
        "email_pattern": EMAIL_PATTERN,
        "password": password,
        "num_questions": num_questions,
        "questions": [{"id": q["id"], "correct_answer": q["correct_answer"]}
                      for q in questions],
    }, indent=2))
    print(f"wrote {CONFIG_PATH}")
    print("\nNext: locust -f loadtest/locustfile.py --host <API_BASE_URL>")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--num", type=int, default=5000, help="number of test students")
    p.add_argument("--questions", type=int, default=10)
    p.add_argument(
        "--password",
        default=os.getenv("LOADTEST_PASSWORD"),
        help="test account password; defaults to LOADTEST_PASSWORD",
    )
    p.add_argument("--year-group", default="Grade 5")
    p.add_argument("--country", default="USA")
    args = p.parse_args()
    if not args.password:
        p.error("provide --password or set LOADTEST_PASSWORD")
    asyncio.run(seed(args.num, args.questions, args.password,
                     args.year_group, args.country))


if __name__ == "__main__":
    main()
