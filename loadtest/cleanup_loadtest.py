"""
Delete everything the load test created.

    python -m loadtest.cleanup_loadtest          # dry run — shows counts
    python -m loadtest.cleanup_loadtest --yes     # actually delete
"""

import argparse
import asyncio
import json
from pathlib import Path

from app.database.mongodb import db

QUIZ_TITLE = "__loadtest_quiz__"
CONFIG_PATH = Path(__file__).parent / "config.json"


async def cleanup(confirm: bool) -> None:
    quiz_ids: list[str] = []
    async for q in db.quizzes.find({"title": QUIZ_TITLE}, {"_id": 1}):
        quiz_ids.append(str(q["_id"]))

    email_re = {
        "$regex": r"^loadtest(\+\d+|-signup\+\d+-[0-9a-f]+)@(example\.com|questx\.test)$"
    }
    sid_re = {"$regex": r"^loadtest-\d+$"}

    targets = {
        "users": {"email": email_re},
        "quizzes": {"title": QUIZ_TITLE},
        "quiz_assignments": {"quiz_id": {"$in": quiz_ids}} if quiz_ids else None,
        "quiz_attempts": {"student_id": sid_re},
        "submissions": {"student_id": sid_re},
        "rankings": ({"$or": [{"student_id": sid_re}, {"quiz_id": {"$in": quiz_ids}}]}
                     if quiz_ids else {"student_id": sid_re}),
        "student_quiz_schedules": {"student_id": sid_re},
        "notifications": {"student_id": sid_re},
    }

    for coll, filt in targets.items():
        if filt is None:
            continue
        n = await db[coll].count_documents(filt)
        if confirm:
            res = await db[coll].delete_many(filt)
            print(f"{coll}: deleted {res.deleted_count}")
        else:
            print(f"{coll}: would delete {n}")

    if confirm:
        await db.system_locks.delete_one({"_id": "ranking_sweep"})
        if CONFIG_PATH.exists():
            CONFIG_PATH.unlink()
            print("removed config.json")
        print("done.")
    else:
        print("\ndry run — re-run with --yes to delete")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--yes", action="store_true", help="actually delete")
    args = p.parse_args()
    asyncio.run(cleanup(args.yes))


if __name__ == "__main__":
    main()
