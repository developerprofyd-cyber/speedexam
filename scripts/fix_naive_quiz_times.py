"""
Give a timezone to quiz times that were saved without one.

An older version of the quiz editor saved times like "2026-10-12T00:00:00".
The server reads such a value as UTC; the admin's browser reads it as local
time. In Pakistan that is a 5-hour gap — the quiz opens and closes 5 hours
later than the editor shows.

This rewrites each bare time as the wall-clock time in --tz (default
Asia/Karachi, the timezone these quizzes were entered in), converted to UTC:

    2026-10-12T00:00:00  (Asia/Karachi)  ->  2026-10-11T19:00:00Z

Dry run by default — it only prints what it would change:

    python -m scripts.fix_naive_quiz_times
    python -m scripts.fix_naive_quiz_times --apply

Org and student schedule times with no timezone are listed but not changed:
they were entered by schools / students whose timezone isn't known.
"""

import argparse
import asyncio
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from bson import ObjectId

from app.database.mongodb import db

_HAS_TZ = re.compile(r"(Z|[+-]\d\d:?\d\d)$")


def _is_naive(value) -> bool:
    return isinstance(value, str) and bool(value.strip()) and not _HAS_TZ.search(value.strip())


def _to_utc(value: str, tz: ZoneInfo) -> str:
    local = datetime.fromisoformat(value.strip()).replace(tzinfo=tz)
    return local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--tz", default="Asia/Karachi", help="timezone the bare times were entered in")
    parser.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    args = parser.parse_args()
    tz = ZoneInfo(args.tz)

    print(f"Reading bare quiz times as {args.tz}. {'APPLYING' if args.apply else 'Dry run — nothing is written.'}\n")

    changed = 0
    async for quiz in db.quizzes.find({}, {"title": 1, "access_opens": 1, "access_closes": 1}):
        update = {}
        for field in ("access_opens", "access_closes"):
            value = quiz.get(field)
            if _is_naive(value):
                update[field] = _to_utc(value, tz)
        if not update:
            continue
        changed += 1
        print(f"Quiz: {quiz.get('title')}")
        for field, new in update.items():
            print(f"  {field}: {quiz[field]}  ->  {new}")
        if args.apply:
            await db.quizzes.update_one({"_id": quiz["_id"]}, {"$set": update})

    print(f"\n{changed} quiz(zes) {'updated' if args.apply else 'would be updated'}.")

    for coll in ("org_quiz_schedules", "student_quiz_schedules"):
        rows = []
        async for s in db[coll].find({}, {"opens_at": 1, "quiz_id": 1, "organization_id": 1, "student_id": 1}):
            if not _is_naive(s.get("opens_at")):
                continue
            qid = s.get("quiz_id") or ""
            quiz = await db.quizzes.find_one({"_id": ObjectId(qid)}, {"title": 1}) if ObjectId.is_valid(qid) else None
            rows.append(f"  opens_at={s['opens_at']}  quiz={quiz.get('title') if quiz else '<deleted quiz>'}")
        if rows:
            print(f"\n{coll}: {len(rows)} time(s) with no timezone (not changed — re-save them from the app):")
            print("\n".join(rows))


if __name__ == "__main__":
    asyncio.run(main())
