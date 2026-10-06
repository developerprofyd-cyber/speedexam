"""
Seed for the organization-flow load test (locustfile_org_flow.py).

Signup for organizations needs a code that is only ever emailed, so the test
organization can't register itself through the API. This creates the parts
that need an admin or a mailbox, and nothing else:

  * one verified organization  ("__loadtest_org__", seats for every student)
  * one quiz                    ("__loadtest_org_quiz__", N questions, each with
                                 an image uploaded once to Spaces/CDN)
  * an "organization" assignment of that quiz to the org — the org still has
    to schedule it (done by the load test), exactly like production

Students are NOT seeded: the load test adds them through the org roster API.

    python -m loadtest.seed_org_flow --students 500 --questions 25

Writes loadtest/org_flow_config.json. Undo everything with:

    python -m loadtest.cleanup_org_flow --yes
"""

import argparse
import asyncio
import json
import mimetypes
import os
import uuid
from datetime import datetime
from pathlib import Path

from app.core.security import hash_password
from app.core.storage import upload_file_to_storage
from app.database.mongodb import db

ORG_NAME = "__loadtest_org__"
QUIZ_TITLE = "__loadtest_org_quiz__"
IMAGE_FOLDER = "loadtest"
CONFIG_PATH = Path(__file__).parent / "org_flow_config.json"
IMAGE_DIR = Path(__file__).parent / "quiz_image"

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


def _upload_image() -> str:
    paths = sorted(
        p for p in IMAGE_DIR.iterdir()
        if p.is_file() and (mimetypes.guess_type(p.name)[0] or "").startswith("image/")
    ) if IMAGE_DIR.exists() else []
    if not paths:
        raise FileNotFoundError(f"No image found in {IMAGE_DIR}")
    path = paths[0]
    content_type = mimetypes.guess_type(path.name)[0] or "image/jpeg"
    url = upload_file_to_storage(path.read_bytes(), "loadtest.jpg", content_type, folder=IMAGE_FOLDER)
    print(f"uploaded quiz image: {url}")
    return url


async def seed(students: int, questions: int, password: str) -> None:
    if await db.organizations.find_one({"name": ORG_NAME}) or await db.quizzes.find_one({"title": QUIZ_TITLE}):
        raise SystemExit("Leftover load-test data found — run: python -m loadtest.cleanup_org_flow --yes")

    image_url = _upload_image()
    run_id = uuid.uuid4().hex[:8]
    now = datetime.utcnow()

    org_email = f"loadtest-org+{run_id}@example.com"
    org_res = await db.organizations.insert_one({
        "name": ORG_NAME,
        "contact_email": org_email,
        "school_email": org_email,
        "school_phone": "0000000000",
        "coordinator_name": "Load Test",
        "coordinator_email": org_email,
        "coordinator_phone": "0000000000",
        "country": "USA",
        "password": hash_password(password),
        "code": f"ORG-LT{run_id[:6].upper()}",
        "is_verified": True,
        # One seat per simulated student plus headroom for retries.
        "seats_total": students + max(50, students // 10),
        "loadtest": True,
        "created_at": now,
    })
    org_id = str(org_res.inserted_id)

    qs = [
        {
            "id": f"q{k + 1}",
            "question_type": "mcq",
            "text": f"Load-test question {k + 1}: what is shown in the image?",
            "options": ["A", "B", "C", "D"],
            "correct_answer": str(k % 4),
            "image_url": image_url,
            "marks": 1,
        }
        for k in range(questions)
    ]
    quiz_res = await db.quizzes.insert_one({
        "title": QUIZ_TITLE,
        "description": "Automated organization-flow load test. Safe to delete.",
        "access_type": "Student Login Portal",
        "access_opens": None,
        "access_closes": None,
        "timer_mode": "overall",
        "timer_value": "60",
        "questions": qs,
        "settings": DEFAULT_SETTINGS,
        # Results visible straight away so the leaderboard calls return data.
        "results_released": True,
        "results_audience": "both",
        "loadtest": True,
        "created_at": now,
    })
    quiz_id = str(quiz_res.inserted_id)

    await db.quiz_assignments.insert_one({
        "quiz_id": quiz_id,
        "target_type": "organization",
        "target_ids": [org_id],
        "assigned_at": now.isoformat(),
    })

    CONFIG_PATH.write_text(json.dumps({
        "run_id": run_id,
        "org_id": org_id,
        "org_email": org_email,
        "quiz_id": quiz_id,
        "image_url": image_url,
        "num_students": students,
        "questions": [{"id": q["id"], "correct_answer": q["correct_answer"]} for q in qs],
    }, indent=2))
    print(f"org_id={org_id}  quiz_id={quiz_id}  org_email={org_email}")
    print(f"wrote {CONFIG_PATH}")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--students", type=int, default=500)
    p.add_argument("--questions", type=int, default=25)
    p.add_argument("--password", default=os.getenv("LOADTEST_PASSWORD"),
                   help="org password; defaults to LOADTEST_PASSWORD")
    args = p.parse_args()
    if not args.password:
        p.error("provide --password or set LOADTEST_PASSWORD")
    asyncio.run(seed(args.students, args.questions, args.password))


if __name__ == "__main__":
    main()
