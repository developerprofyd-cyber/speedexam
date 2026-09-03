"""
Locust load test — simulates students taking the load-test quiz end to end:

    login → GET quiz → start attempt → N autosaves → submit → view leaderboard
    → then stay in a light read loop (leaderboard / dashboard) to hold concurrency.

Prereq:  python -m loadtest.seed_loadtest --num 5000   (writes config.json)

Run (single machine, all cores):

    locust -f loadtest/locustfile.py --host https://api.questxquiz.com \
           --users 5000 --spawn-rate 200 --run-time 15m --processes -1

Headless + CSV report:

    locust -f loadtest/locustfile.py --host https://api.questxquiz.com \
           --users 5000 --spawn-rate 200 --run-time 15m --processes -1 \
           --headless --csv loadtest/report --html loadtest/report.html

Tunables (env vars):
    LT_AUTOSAVES   autosave calls per attempt      (default 6)
    LT_THINK_MIN   min seconds between steps        (default 1)
    LT_THINK_MAX   max seconds between steps        (default 4)

For a true "everyone submits at once" spike use a high --spawn-rate and
LT_THINK_MIN=0 LT_THINK_MAX=1.
"""

import json
import os
import random
from pathlib import Path

from locust import HttpUser, TaskSet, between, events, task

_CONFIG_PATH = Path(__file__).parent / "config.json"
if not _CONFIG_PATH.exists():
    raise RuntimeError(
        "config.json not found — run: python -m loadtest.seed_loadtest --num 5000"
    )

CFG = json.loads(_CONFIG_PATH.read_text())
QUIZ_ID: str = CFG["quiz_id"]
NUM_STUDENTS: int = CFG["num_students"]
EMAIL_PATTERN: str = CFG["email_pattern"]
PASSWORD: str = CFG["password"]
QUESTIONS: list[dict] = CFG["questions"]

AUTOSAVES = int(os.environ.get("LT_AUTOSAVES", "6"))
THINK_MIN = float(os.environ.get("LT_THINK_MIN", "1"))
THINK_MAX = float(os.environ.get("LT_THINK_MAX", "4"))


@events.test_start.add_listener
def _on_start(environment, **_kw):
    print(f"[loadtest] quiz={QUIZ_ID} students={NUM_STUDENTS} "
          f"autosaves={AUTOSAVES} think={THINK_MIN}-{THINK_MAX}s")


class QuizJourney(TaskSet):
    """A single student's lifecycle, driven as a small state machine."""

    def on_start(self):
        self.token: str | None = None
        self.student_id: str | None = None
        self.attempt_id: str | None = None
        self.saves = 0
        self.answered: dict[str, str] = {}
        self.phase = "login"

    # ── helpers ────────────────────────────────────────────────────────────
    def _headers(self):
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    @task
    def step(self):
        getattr(self, f"_phase_{self.phase}", self._phase_idle)()

    # ── phases ─────────────────────────────────────────────────────────────
    def _phase_login(self):
        i = random.randint(0, NUM_STUDENTS - 1)
        email = EMAIL_PATTERN.format(i=i)
        with self.client.post(
            "/auth/student/login",
            json={"email": email, "password": PASSWORD},
            name="01 login", catch_response=True,
        ) as r:
            if r.status_code == 200:
                body = r.json()
                self.token = body["access_token"]
                self.student_id = body["student"]["student_id"]
                self.phase = "get_quiz"
            else:
                r.failure(f"HTTP {r.status_code}")
                self.interrupt()

    def _phase_get_quiz(self):
        self.client.get(
            f"/quizzes/{QUIZ_ID}",
            params={"user_role": "student", "student_id": self.student_id},
            headers=self._headers(), name="02 get quiz",
        )
        self.phase = "start"

    def _phase_start(self):
        with self.client.post(
            "/quiz-attempts/start",
            json={"quiz_id": QUIZ_ID, "student_id": self.student_id},
            headers=self._headers(), name="03 start attempt", catch_response=True,
        ) as r:
            if r.status_code == 200 and r.json().get("attempt"):
                self.attempt_id = r.json()["attempt"]["_id"]
                self.phase = "autosave"
            elif r.status_code == 400:
                # already submitted (re-run without a fresh seed) — go read-only
                r.success()
                self.phase = "idle"
            else:
                r.failure(f"HTTP {r.status_code}")
                self.interrupt()

    def _phase_autosave(self):
        q = QUESTIONS[min(self.saves, len(QUESTIONS) - 1)]
        self.answered[q["id"]] = q["correct_answer"]
        answers = [{"question_id": k, "selected_option": v}
                   for k, v in self.answered.items()]
        self.client.patch(
            f"/quiz-attempts/{self.attempt_id}/progress",
            json={
                "answers": answers,
                "current_question_id": q["id"],
                "current_question_index": self.saves,
                "time_spent": self.saves * 20,
                "remaining_time": None,
                "warnings": 0,
            },
            headers=self._headers(), name="04 autosave",
        )
        self.saves += 1
        if self.saves >= AUTOSAVES:
            self.phase = "submit"

    def _phase_submit(self):
        with self.client.post(
            f"/quiz-attempts/{self.attempt_id}/submit",
            headers=self._headers(), name="05 submit", catch_response=True,
        ) as r:
            # 400 = "already submitted" — acceptable under load / retries
            if r.status_code in (200, 400):
                r.success()
            else:
                r.failure(f"HTTP {r.status_code}")
        self.phase = "leaderboard"

    def _phase_leaderboard(self):
        self.client.get(f"/rankings/{QUIZ_ID}/global",
                        headers=self._headers(), name="06 leaderboard")
        self.phase = "idle"

    def _phase_idle(self):
        """Sustained read load after finishing the quiz."""
        if random.random() < 0.6:
            self.client.get(f"/rankings/{QUIZ_ID}/global",
                            headers=self._headers(), name="06 leaderboard")
        else:
            self.client.get(f"/students/{self.student_id}/dashboard",
                            headers=self._headers(), name="07 dashboard")


class Student(HttpUser):
    tasks = [QuizJourney]
    wait_time = between(THINK_MIN, THINK_MAX)
