"""
Locust load test — simulates students taking the load-test quiz end to end:

    login → GET quiz → start attempt → N autosaves → submit → view leaderboard
    → then stay in a light read loop (leaderboard / dashboard) to hold concurrency.

A minority of simulated users instead exercise real signup (POST
/auth/student/register with a freshly generated email) followed immediately
by a real login — see SignupJourney below. Tune the mix with LT_SIGNUP_WEIGHT.

Prereq:  python -m loadtest.seed_loadtest --num 6000   (writes config.json)

Run (single machine, all cores):

    locust -f loadtest/locustfile.py --host https://api.questxquiz.com \
           --users 400 --spawn-rate 40 --run-time 8m --processes -1 \
           --headless --csv loadtest/report --html loadtest/report.html

Interactive UI: drop --headless/--csv/--html and open http://localhost:8089

Tunables (env vars):
    LT_AUTOSAVES   autosave calls per attempt      (default 6)
    LT_THINK_MIN   min seconds between steps        (default 1)
    LT_THINK_MAX   max seconds between steps        (default 4)
    LT_SHAPE       "staged" → use the built-in ramp/hold/spike/drain profile
                   (ignores --users/--spawn-rate; see StagedShape below)
    LT_READ_ONLY   "1" → skip start/autosave/submit, only login + read loop
                   (a much gentler probe that writes almost nothing to prod)
    LT_SIGNUP_WEIGHT  relative weight of SignupStudent vs. Student  (default 1)
    LT_LOGIN_WEIGHT   relative weight of Student (pre-seeded login) (default 9)
                   e.g. defaults give ~10% of simulated users a real signup.
                   Each signup sends a real OTP email — coordinate with your
                   email provider before running this at full scale, or set
                   LT_SIGNUP_WEIGHT=0 to disable it entirely.

For a true "everyone submits at once" spike use a high --spawn-rate and
LT_THINK_MIN=0 LT_THINK_MAX=1, or LT_SHAPE=staged.

A concise p50/p95/p99 + RPS + failure summary is printed when the run ends.
"""

import itertools
import json
import os
import random
import time
import uuid
from pathlib import Path

from locust import HttpUser, TaskSet, LoadTestShape, between, events, task

_CONFIG_PATH = Path(__file__).parent / "config.json"
if not _CONFIG_PATH.exists():
    raise RuntimeError(
        "config.json not found — run: python -m loadtest.seed_loadtest --num 6000"
    )

CFG = json.loads(_CONFIG_PATH.read_text())
QUIZ_ID: str = CFG["quiz_id"]
NUM_STUDENTS: int = CFG["num_students"]
EMAIL_PATTERN: str = CFG["email_pattern"]
PASSWORD: str | None = os.environ.get("LOADTEST_PASSWORD") or CFG.get("password")
if not PASSWORD:
    raise RuntimeError(
        "LOADTEST_PASSWORD is not set — set the same test password used during seeding"
    )
QUESTIONS: list[dict] = CFG["questions"]

AUTOSAVES = int(os.environ.get("LT_AUTOSAVES", "6"))
THINK_MIN = float(os.environ.get("LT_THINK_MIN", "1"))
THINK_MAX = float(os.environ.get("LT_THINK_MAX", "4"))
READ_ONLY = os.environ.get("LT_READ_ONLY", "") in ("1", "true", "yes")
SIGNUP_WEIGHT = int(os.environ.get("LT_SIGNUP_WEIGHT", "1"))
LOGIN_WEIGHT = int(os.environ.get("LT_LOGIN_WEIGHT", "9"))


@events.test_start.add_listener
def _on_start(environment, **_kw):
    print(f"[loadtest] host={environment.host} quiz={QUIZ_ID} students={NUM_STUDENTS} "
          f"autosaves={AUTOSAVES} think={THINK_MIN}-{THINK_MAX}s "
          f"read_only={READ_ONLY} shape={os.environ.get('LT_SHAPE', 'none')}")


@events.test_stop.add_listener
def _on_stop(environment, **_kw):
    """Print a compact per-endpoint summary — the numbers you actually report."""
    stats = environment.stats
    rows = []
    for name, e in sorted(stats.entries.items()):
        if e.num_requests == 0 and e.num_failures == 0:
            continue
        rows.append((
            name[0] if isinstance(name, tuple) else name,
            e.num_requests, e.num_failures,
            e.get_response_time_percentile(0.50),
            e.get_response_time_percentile(0.95),
            e.get_response_time_percentile(0.99),
            e.max_response_time,
            e.total_rps,
        ))
    t = stats.total
    print("\n" + "=" * 96)
    print("LOAD TEST SUMMARY")
    print("=" * 96)
    print(f"{'endpoint':<22}{'reqs':>9}{'fails':>8}{'p50ms':>9}{'p95ms':>9}{'p99ms':>9}{'maxms':>9}{'rps':>9}")
    print("-" * 96)
    for name, n, f, p50, p95, p99, mx, rps in rows:
        print(f"{name[:22]:<22}{n:>9}{f:>8}{p50:>9.0f}{p95:>9.0f}{p99:>9.0f}{mx:>9.0f}{rps:>9.1f}")
    print("-" * 96)
    fail_pct = (t.num_failures / t.num_requests * 100) if t.num_requests else 0
    print(f"{'TOTAL':<22}{t.num_requests:>9}{t.num_failures:>8}"
          f"{t.get_response_time_percentile(0.50):>9.0f}"
          f"{t.get_response_time_percentile(0.95):>9.0f}"
          f"{t.get_response_time_percentile(0.99):>9.0f}"
          f"{t.max_response_time:>9.0f}{t.total_rps:>9.1f}")
    print(f"\nfailure rate: {fail_pct:.2f}%   avg rps: {t.total_rps:.1f}   "
          f"total requests: {t.num_requests}")
    if environment.runner is not None:
        print(f"peak users:   {getattr(environment.runner, 'user_count', 'n/a')}")
    print("=" * 96 + "\n")


# Each simulated user gets a unique account index (round-robin) instead of a
# random one — with hundreds of concurrent users drawing from a pool only
# ~20% larger, `random.randint` collides constantly (birthday paradox: ~200
# collisions at 500 users / 600 accounts). Two simulated users sharing one
# account race the same server-side attempt, and the loser's next autosave
# gets a spurious 400 "Cannot update a completed attempt". A single
# itertools.count is safe here because gevent only switches greenlets on I/O,
# never mid-statement — but it's per-process, so distributed (--worker) runs
# still need non-overlapping ranges per worker.
_student_index = itertools.count()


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
        i = next(_student_index) % NUM_STUDENTS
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
                self.phase = "idle" if READ_ONLY else "get_quiz"
            elif r.status_code == 429:
                r.failure("429 rate limited")
                self.interrupt()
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
    weight = LOGIN_WEIGHT


class SignupJourney(TaskSet):
    """
    Real signup, exercised end to end: POST /auth/student/register with a
    freshly generated (never-before-seen) email, then immediately log in with
    it — email verification is currently a no-op on first login (see
    _login_student in app/routes/auth.py), so a fresh signup can log in right
    away, same as production behavior today.

    Deliberately does NOT attempt the quiz: a freshly registered solo student
    has no active subscription (see seed_loadtest.py), so get_quiz/start would
    just hit the paywall — this task exists to load-test the registration +
    first-login path itself, not the quiz flow.
    """

    def on_start(self):
        self.done = False

    @task
    def step(self):
        if self.done:
            self._idle()
            return
        self.done = True  # one signup per simulated user, then idle
        uniq = f"{int(time.time())}-{uuid.uuid4().hex[:10]}"
        email = f"loadtest-signup+{uniq}@example.com"
        payload = {
            "first_name": "Load",
            "last_name": "Signup",
            "email": email,
            "password": PASSWORD,
            "student_type": "solo",
            "year_group": "Grade 5",
            "country": "USA",
        }
        with self.client.post(
            "/auth/student/register", json=payload,
            name="00 signup", catch_response=True,
        ) as r:
            if r.status_code != 200:
                r.failure(f"HTTP {r.status_code}")
                return
        with self.client.post(
            "/auth/student/login",
            json={"email": email, "password": PASSWORD},
            name="01b signup-login", catch_response=True,
        ) as r:
            if r.status_code == 200:
                self.token = r.json()["access_token"]
            else:
                r.failure(f"HTTP {r.status_code}")

    def _idle(self):
        self.client.get(f"/rankings/{QUIZ_ID}/global", name="06 leaderboard")


class SignupStudent(HttpUser):
    """A minority of simulated users go through real signup instead of the
    pre-seeded login — see SIGNUP_WEIGHT/LOGIN_WEIGHT above."""
    tasks = [SignupJourney]
    wait_time = between(THINK_MIN, THINK_MAX)
    weight = SIGNUP_WEIGHT


# ── Optional staged profile: ramp → hold → submit spike → drain ─────────────
# Enable with LT_SHAPE=staged. Override the knobs with LT_STAGE_* env vars.
_S = os.environ
_PEAK = int(_S.get("LT_STAGE_PEAK", "400"))
_RAMP = int(_S.get("LT_STAGE_RAMP", "90"))     # seconds to reach peak
_HOLD = int(_S.get("LT_STAGE_HOLD", "240"))    # seconds at peak
_SPIKE = int(_S.get("LT_STAGE_SPIKE", "60"))   # seconds of extra push
_DRAIN = int(_S.get("LT_STAGE_DRAIN", "30"))


if _S.get("LT_SHAPE") == "staged":
    # Locust auto-detects any LoadTestShape subclass in the file and switches
    # the whole run into shape-test mode (ignoring --users/--spawn-rate/
    # --run-time) regardless of what tick() returns — so this class must not
    # exist at all unless LT_SHAPE=staged was actually requested.
    class StagedShape(LoadTestShape):
        """Deterministic ramp/hold/spike/drain so runs are comparable over time."""

        use_common_options = False

        def tick(self):
            t = self.get_run_time()
            if t < _RAMP:
                users = int(_PEAK * t / _RAMP)
                return (max(users, 1), max(int(_PEAK / _RAMP) + 1, 10))
            if t < _RAMP + _HOLD:
                return (_PEAK, 20)
            if t < _RAMP + _HOLD + _SPIKE:
                return (int(_PEAK * 1.5), 200)   # everyone-submits-now push
            if t < _RAMP + _HOLD + _SPIKE + _DRAIN:
                return (int(_PEAK * 0.3), 50)
            return None
