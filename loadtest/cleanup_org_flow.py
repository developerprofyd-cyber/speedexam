"""
Delete everything the organization-flow load test created.

    python -m loadtest.cleanup_org_flow          # dry run — shows counts
    python -m loadtest.cleanup_org_flow --yes    # actually delete

Finds the data by its markers (org "__loadtest_org__", quiz
"__loadtest_org_quiz__"), so it works even if org_flow_config.json is gone.
Only students whose organization_id is the test org are touched.
"""

import argparse
import asyncio
import json
from pathlib import Path
from urllib.parse import urlparse

from app.core.config import settings
from app.core.storage import _get_s3_client
from app.database.mongodb import db
from loadtest.seed_org_flow import ORG_NAME, QUIZ_TITLE, CONFIG_PATH

RESULTS_PATH = Path(__file__).parent / "org_flow_results.json"


async def cleanup(confirm: bool) -> None:
    org_ids = [str(o["_id"]) async for o in db.organizations.find({"name": ORG_NAME, "loadtest": True}, {"_id": 1})]
    quizzes = [q async for q in db.quizzes.find({"title": QUIZ_TITLE, "loadtest": True}, {"questions.image_url": 1})]
    quiz_ids = [str(q["_id"]) for q in quizzes]
    student_ids = [u["student_id"] async for u in db.users.find(
        {"role": "student", "organization_id": {"$in": org_ids}}, {"student_id": 1})] if org_ids else []
    user_oids = [str(u["_id"]) async for u in db.users.find(
        {"role": "student", "organization_id": {"$in": org_ids}}, {"_id": 1})] if org_ids else []
    sids = student_ids + user_oids
    print(f"test orgs={len(org_ids)} quizzes={len(quiz_ids)} students={len(student_ids)}")

    by_student_or_quiz = {"$or": [{"student_id": {"$in": sids}}, {"quiz_id": {"$in": quiz_ids}}]}
    targets = {
        "quiz_attempts": by_student_or_quiz,
        "submissions": by_student_or_quiz,
        "rankings": by_student_or_quiz,
        "student_quiz_schedules": by_student_or_quiz,
        "notifications": {"student_id": {"$in": sids}},
        "org_quiz_schedules": {"$or": [{"organization_id": {"$in": org_ids}}, {"quiz_id": {"$in": quiz_ids}}]},
        "quiz_assignments": {"quiz_id": {"$in": quiz_ids}},
        "users": {"role": "student", "organization_id": {"$in": org_ids}},
        "quizzes": {"title": QUIZ_TITLE, "loadtest": True},
        "organizations": {"name": ORG_NAME, "loadtest": True},
    }
    totals = {}
    for coll, filt in targets.items():
        if confirm:
            totals[coll] = (await db[coll].delete_many(filt)).deleted_count
        else:
            totals[coll] = await db[coll].count_documents(filt)
    verb = "deleted" if confirm else "would delete"
    for coll, n in totals.items():
        print(f"{coll:<24} {verb} {n}")

    # The question image uploaded by the seed.
    image_urls = {qq.get("image_url") for q in quizzes for qq in q.get("questions", []) if qq.get("image_url")}
    bucket = settings.S3_BUCKET_NAME or settings.DO_BUCKET_NAME
    for url in image_urls:
        key = urlparse(url).path.lstrip("/")
        if key.startswith(f"{bucket}/"):
            key = key[len(bucket) + 1:]
        if not key.startswith("loadtest/"):
            print(f"skipping non-loadtest image {url}")
            continue
        if confirm:
            _get_s3_client().delete_object(Bucket=bucket, Key=key)
        print(f"image {key}: {verb}")

    if confirm:
        if CONFIG_PATH.exists():
            CONFIG_PATH.unlink()
        # Keep the metrics, drop the generated usernames.
        if RESULTS_PATH.exists():
            data = json.loads(RESULTS_PATH.read_text())
            data.pop("students", None)
            data["cleanup"] = totals
            RESULTS_PATH.write_text(json.dumps(data, indent=2))
        left = await db.users.count_documents({"role": "student", "organization_id": {"$in": org_ids}}) if org_ids else 0
        print(f"done. remaining test students: {left}")
    else:
        print("\ndry run — re-run with --yes to delete")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--yes", action="store_true", help="actually delete")
    asyncio.run(cleanup(p.parse_args().yes))


if __name__ == "__main__":
    main()
