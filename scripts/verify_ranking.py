"""
Verify the ranking pipeline end-to-end without touching real data.

It creates a throwaway quiz + synthetic submissions under a random quiz_id,
runs the real generate_rankings() / scheduler, checks the results against
hand-computed expectations, then deletes everything it created.

Usage (repo root, venv active):

    python -m scripts.verify_ranking
"""

import asyncio
from datetime import datetime, timedelta

from bson import ObjectId

from app.database.mongodb import db
from app.services.ranking import generate_rankings
from app.services import ranking_scheduler as sched

QUIZ_OID = ObjectId()
QUIZ_ID = str(QUIZ_OID)

# (student_id, score, time_taken, minutes_ago, country, year_group)
FIXTURES = [
    ("stu_a", 90, 300, 10, "USA", "Grade 5"),
    ("stu_b", 90, 250, 12, "USA", "Grade 5"),   # same score, faster -> beats A
    ("stu_c", 90, 250,  5, "UK",  "Grade 5"),   # ties B on score+time, submitted later -> after B
    ("stu_d", 75, 100, 20, "UK",  "Grade 6"),
    ("stu_e", 40, 500, 30, "USA", "Grade 6"),
]

EXPECTED_GLOBAL_ORDER = ["stu_b", "stu_c", "stu_a", "stu_d", "stu_e"]
EXPECTED_MEDALS = {1: "gold", 2: "silver", 3: "bronze", 4: None, 5: None}


async def seed():
    await db.quizzes.insert_one({
        "_id": QUIZ_OID,
        "title": "__verify_ranking__",
        "questions": [{"id": "q1", "marks": 1, "options": ["a", "b", "c", "d"],
                       "correct_answer": "0"}],
        "created_at": datetime.utcnow(),
    })
    now = datetime.utcnow()
    docs = []
    for sid, score, t, mins, country, yg in FIXTURES:
        docs.append({
            "quiz_id": QUIZ_ID,
            "student_id": sid,
            "student_name": sid.upper(),
            "answers": [],
            "score": score,
            "percentage": score,
            "time_taken": t,
            "submitted_at": now - timedelta(minutes=mins),
            "country": country,
            "state": None,
            "year_group": yg,
            "organization_id": None,
        })
    await db.submissions.insert_many(docs)


async def cleanup():
    await db.quizzes.delete_one({"_id": QUIZ_OID})
    await db.submissions.delete_many({"quiz_id": QUIZ_ID})
    await db.rankings.delete_many({"quiz_id": QUIZ_ID})


def check(label, cond):
    print(f"  [{'PASS' if cond else 'FAIL'}] {label}")
    return cond


async def test_correctness() -> bool:
    await generate_rankings(QUIZ_ID)
    ok = True

    g = await db.rankings.find(
        {"quiz_id": QUIZ_ID, "scope_type": "global"}
    ).sort("position", 1).to_list(None)

    ok &= check("global has 5 rows", len(g) == 5)
    ok &= check(f"global order == {EXPECTED_GLOBAL_ORDER}",
               [r["student_id"] for r in g] == EXPECTED_GLOBAL_ORDER)
    ok &= check("positions are 1..5", [r["position"] for r in g] == [1, 2, 3, 4, 5])
    ok &= check("medals gold/silver/bronze/none/none",
               {r["position"]: r["medal"] for r in g} == EXPECTED_MEDALS)

    usa = await db.rankings.find(
        {"quiz_id": QUIZ_ID, "scope_type": "country", "scope_value": "USA"}
    ).sort("position", 1).to_list(None)
    ok &= check("USA country scope = [stu_b, stu_a, stu_e]",
               [r["student_id"] for r in usa] == ["stu_b", "stu_a", "stu_e"])
    ok &= check("USA winner has position 1 + gold",
               usa[0]["position"] == 1 and usa[0]["medal"] == "gold")

    g5 = await db.rankings.find(
        {"quiz_id": QUIZ_ID, "scope_type": "year_group", "scope_value": "Grade 5"}
    ).sort("position", 1).to_list(None)
    ok &= check("Grade 5 scope = [stu_b, stu_c, stu_a]",
               [r["student_id"] for r in g5] == ["stu_b", "stu_c", "stu_a"])

    legacy = await db.submissions.find_one({"quiz_id": QUIZ_ID, "student_id": "stu_b"})
    ok &= check("legacy rank field written on submission (stu_b rank 1)",
               legacy.get("rank") == 1 and legacy.get("medal") == "gold")

    # Re-run: results must be stable (idempotent)
    before = [(r["student_id"], r["position"]) for r in g]
    await generate_rankings(QUIZ_ID)
    g2 = await db.rankings.find(
        {"quiz_id": QUIZ_ID, "scope_type": "global"}
    ).sort("position", 1).to_list(None)
    ok &= check("re-run is idempotent",
               before == [(r["student_id"], r["position"]) for r in g2])
    ok &= check("re-run did not duplicate rows",
               await db.rankings.count_documents(
                   {"quiz_id": QUIZ_ID, "scope_type": "global"}) == 5)
    return ok


async def test_debounce() -> bool:
    calls = {"n": 0}
    real = sched.generate_rankings

    async def counting(qid):
        calls["n"] += 1
        return await real(qid)

    sched.generate_rankings = counting
    try:
        for _ in range(10):
            sched.schedule_ranking_regen(QUIZ_ID)
        pending = sched._pending.get(QUIZ_ID)
        ok = check("10 schedule calls -> 1 pending task",
                  pending is not None and not pending.done())
        await asyncio.sleep(sched.DEBOUNCE_SECONDS + 2)
        ok &= check("burst of 10 collapsed into exactly 1 regen", calls["n"] == 1)
        return ok
    finally:
        sched.generate_rankings = real


async def test_sweep() -> bool:
    # Make rankings look stale: newest submission far in the future vs snapshot.
    await db.submissions.update_one(
        {"quiz_id": QUIZ_ID, "student_id": "stu_a"},
        {"$set": {"submitted_at": datetime.utcnow() + timedelta(days=1)}},
    )
    n = await sched.resync_stale_rankings()
    return check("resync_stale_rankings regenerated the stale quiz", n >= 1)


async def main():
    await cleanup()
    await seed()
    try:
        print("correctness:")
        c1 = await test_correctness()
        print("debounce:")
        c2 = await test_debounce()
        print("sweep:")
        c3 = await test_sweep()
    finally:
        await cleanup()

    print()
    print("ALL PASSED" if (c1 and c2 and c3) else "SOME CHECKS FAILED")
    raise SystemExit(0 if (c1 and c2 and c3) else 1)


if __name__ == "__main__":
    asyncio.run(main())
