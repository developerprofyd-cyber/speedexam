"""
Organization-flow load test — N students taking one quiz at the same time.

    test start   org login → org schedules the quiz (opens now, no emails)
    each user    org adds the student to its roster ("signup", no email)
                 → org assigns them a licence → student login
                 → wait until every student is logged in (barrier)
                 → GET quiz → GET question image (CDN) → start attempt
                 → one autosave per question (25 by default) → submit
                 → global leaderboard → school leaderboard → dashboard
    test stop    org rankings + results, then a summary printed and written to
                 loadtest/org_flow_results.json

Prereq:  python -m loadtest.seed_org_flow --students 500 --questions 25
Clean:   python -m loadtest.cleanup_org_flow --yes

Run (single process — enough for 500 users, and the only mode on Windows):

    locust -f loadtest/locustfile_org_flow.py --host https://api.questxquiz.com \
           --users 500 --spawn-rate 50 --run-time 15m --headless \
           --csv loadtest/org_flow_report --html loadtest/org_flow_report.html

The run stops itself once every student has finished.

Env vars:
    LOADTEST_PASSWORD  org password used when seeding (required)
    LT_THINK_MIN/MAX   seconds a student spends per question (default 1 / 3)
    LT_BARRIER_TIMEOUT max seconds to wait for all students to log in (default 300)
"""

import json
import os
import random
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import gevent
import requests
from gevent.event import Event
from locust import HttpUser, between, events, task

HERE = Path(__file__).parent
CFG = json.loads((HERE / "org_flow_config.json").read_text())
ORG_ID: str = CFG["org_id"]
ORG_EMAIL: str = CFG["org_email"]
QUIZ_ID: str = CFG["quiz_id"]
IMAGE_URL: str = CFG["image_url"]
QUESTIONS: list[dict] = CFG["questions"]
TARGET: int = CFG["num_students"]
ORG_PASSWORD = os.environ.get("LOADTEST_PASSWORD")
if not ORG_PASSWORD:
    raise RuntimeError("LOADTEST_PASSWORD is not set — use the password given to seed_org_flow")

THINK_MIN = float(os.environ.get("LT_THINK_MIN", "1"))
THINK_MAX = float(os.environ.get("LT_THINK_MAX", "3"))
BARRIER_TIMEOUT = float(os.environ.get("LT_BARRIER_TIMEOUT", "300"))
RESULTS_PATH = HERE / "org_flow_results.json"

state = {
    "org_token": None,
    "logged_in": 0,
    "finished": 0,
    "signup_ok": 0, "licence_ok": 0, "login_ok": 0, "start_ok": 0, "submit_ok": 0,
    "students": [],          # {student_id, username} — also used by cleanup as a cross-check
    "barrier_released_at": None,
    "first_submit_at": None, "last_submit_at": None,
}
all_logged_in = Event()


def _fire(env, name, method, url, **kw):
    """Plain requests call (outside a User) that still shows up in Locust stats."""
    start = time.perf_counter()
    exc, resp = None, None
    try:
        resp = requests.request(method, url, timeout=60, **kw)
        if resp.status_code >= 400:
            exc = Exception(f"HTTP {resp.status_code}: {resp.text[:200]}")
    except Exception as e:  # noqa: BLE001
        exc = e
    env.events.request.fire(
        request_type=method, name=name,
        response_time=(time.perf_counter() - start) * 1000,
        response_length=len(resp.content) if resp is not None else 0,
        exception=exc, context={},
    )
    return resp if exc is None else None


@events.test_start.add_listener
def _on_start(environment, **_kw):
    host = environment.host.rstrip("/")
    r = _fire(environment, "A org login", "POST", f"{host}/auth/organization/login",
              json={"contact_email": ORG_EMAIL, "password": ORG_PASSWORD})
    if r is None:
        raise RuntimeError("org login failed — check LOADTEST_PASSWORD / seed")
    state["org_token"] = r.json()["access_token"]

    opens = (datetime.now(timezone.utc) - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    r = _fire(environment, "B org schedule quiz", "POST", f"{host}/organization/quiz-schedules",
              json={"quiz_id": QUIZ_ID, "opens_at": opens, "notify": False},
              headers={"Authorization": f"Bearer {state['org_token']}"})
    if r is None:
        raise RuntimeError("org could not schedule the quiz")
    print(f"[org-flow] org scheduled quiz {QUIZ_ID} from {opens}; target students={TARGET}")

    def _barrier_timeout():
        gevent.sleep(BARRIER_TIMEOUT)
        if not all_logged_in.is_set():
            print(f"[org-flow] barrier timeout — starting with {state['logged_in']} logged in")
            state["barrier_released_at"] = time.time()
            all_logged_in.set()
    gevent.spawn(_barrier_timeout)


class OrgStudent(HttpUser):
    wait_time = between(THINK_MIN, THINK_MAX)

    def on_start(self):
        self.done = False

    def _org_headers(self):
        return {"Authorization": f"Bearer {state['org_token']}"}

    def _headers(self):
        return {"Authorization": f"Bearer {self.token}"}

    def _finish(self):
        self.done = True
        state["finished"] += 1
        if state["finished"] >= TARGET and self.environment.runner:
            print("[org-flow] every student finished — checking rankings, then stopping")
            env = self.environment

            def _wrap_up():
                # Network calls must finish before quit(): yielding inside
                # test_stop races Locust's CSV writer shutdown.
                _final_org_checks(env)
                env.runner.quit()
            gevent.spawn(_wrap_up)

    @task
    def journey(self):
        if self.done:
            gevent.sleep(5)
            return
        try:
            self._journey()
        finally:
            if not self.done:
                self._finish()

    def _journey(self):
        # 1. Signup — the organization adds the student to its roster (no email,
        #    so the API generates a username + password and sends nothing).
        first = "Load"
        last = "Tester " + "".join(random.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(6))
        with self.client.post(
            "/organization/students",
            json={"first_name": first, "last_name": last, "country": "USA", "year_group": "Grade 5"},
            headers=self._org_headers(), name="00 signup (org roster add)", catch_response=True,
        ) as r:
            if r.status_code != 201:
                r.failure(f"HTTP {r.status_code}: {r.text[:150]}")
                return
            body = r.json()
        self.student_id, username, password = body["student_id"], body["username"], body["password"]
        state["students"].append({"student_id": self.student_id, "username": username})
        state["signup_ok"] += 1

        # 2. Licence — only a licensed org student can open a quiz.
        with self.client.post(
            "/organization/licences/grant", json={"student_ids": [self.student_id]},
            headers=self._org_headers(), name="00b org grant licence", catch_response=True,
        ) as r:
            if r.status_code != 200:
                r.failure(f"HTTP {r.status_code}: {r.text[:150]}")
                return
        state["licence_ok"] += 1

        # 3. Student login with the generated username.
        with self.client.post(
            "/auth/student/login", json={"email": username, "password": password},
            name="01 student login", catch_response=True,
        ) as r:
            if r.status_code != 200:
                r.failure(f"HTTP {r.status_code}: {r.text[:150]}")
                return
            self.token = r.json()["access_token"]
        state["login_ok"] += 1

        # 4. Everyone starts the quiz together.
        state["logged_in"] += 1
        if state["logged_in"] >= TARGET and not all_logged_in.is_set():
            print(f"[org-flow] all {TARGET} students logged in — quiz starts now")
            state["barrier_released_at"] = time.time()
            all_logged_in.set()
        all_logged_in.wait()

        self.client.get(f"/quizzes/{QUIZ_ID}",
                        params={"user_role": "student", "student_id": self.student_id},
                        headers=self._headers(), name="02 get quiz")
        # The browser loads the question image from the CDN (once — cached after).
        self.client.get(IMAGE_URL, name="02b question image (CDN)")

        with self.client.post(
            "/quiz-attempts/start", json={"quiz_id": QUIZ_ID, "student_id": self.student_id},
            headers=self._headers(), name="03 start attempt", catch_response=True,
        ) as r:
            if r.status_code != 200 or not r.json().get("attempt"):
                r.failure(f"HTTP {r.status_code}: {r.text[:150]}")
                return
            attempt_id = r.json()["attempt"]["_id"]
        state["start_ok"] += 1

        # 5. Answer every question, autosaving after each one. Skill varies per
        #    student so the leaderboard has a real spread of scores.
        skill = random.uniform(0.35, 0.95)
        answered: dict[str, str] = {}
        started = time.time()
        for i, q in enumerate(QUESTIONS):
            gevent.sleep(random.uniform(THINK_MIN, THINK_MAX))
            correct = q["correct_answer"]
            answered[q["id"]] = correct if random.random() < skill else str((int(correct) + 1) % 4)
            self.client.patch(
                f"/quiz-attempts/{attempt_id}/progress",
                json={
                    "answers": [{"question_id": k, "selected_option": v} for k, v in answered.items()],
                    "current_question_id": q["id"],
                    "current_question_index": i,
                    "time_spent": int(time.time() - started),
                    "remaining_time": None,
                    "warnings": 0,
                },
                headers=self._headers(), name="04 autosave answer",
            )

        # 6. Submit.
        with self.client.post(
            f"/quiz-attempts/{attempt_id}/submit",
            headers=self._headers(), name="05 submit", catch_response=True,
        ) as r:
            if r.status_code != 200:
                r.failure(f"HTTP {r.status_code}: {r.text[:150]}")
                return
        now = time.time()
        state["submit_ok"] += 1
        state["first_submit_at"] = state["first_submit_at"] or now
        state["last_submit_at"] = now

        # 7. Results / ranking pages.
        gevent.sleep(random.uniform(THINK_MIN, THINK_MAX))
        self.client.get(f"/rankings/{QUIZ_ID}/global", params={"limit": 50},
                        headers=self._headers(), name="06 leaderboard global")
        self.client.get(f"/rankings/{QUIZ_ID}/school/{ORG_ID}", params={"limit": 50},
                        headers=self._headers(), name="06b leaderboard school")
        self.client.get(f"/students/{self.student_id}/dashboard",
                        headers=self._headers(), name="07 student dashboard")
        self._finish()


def _final_org_checks(environment):
    host = environment.host.rstrip("/")
    hdr = {"Authorization": f"Bearer {state['org_token']}"} if state["org_token"] else {}

    # Rankings are rebuilt in the background after submits — give them a moment.
    ranking = []
    for _ in range(12):
        r = _fire(environment, "C org rankings", "GET", f"{host}/rankings/{QUIZ_ID}/school/{ORG_ID}",
                  headers=hdr)
        ranking = r.json() if r is not None else []
        if len(ranking) >= state["submit_ok"]:
            break
        gevent.sleep(5)
    _fire(environment, "D org results", "GET", f"{host}/organization/results", headers=hdr)
    state["ranking"] = ranking


@events.test_stop.add_listener
def _on_stop(environment, **_kw):
    # Filled by _final_org_checks; empty if the run hit --run-time first.
    ranking = state.get("ranking") or []
    stats = environment.stats
    rows = []
    for (name, method), e in sorted(stats.entries.items()):
        if e.num_requests:
            rows.append({
                "name": name, "requests": e.num_requests, "failures": e.num_failures,
                "p50_ms": e.get_response_time_percentile(0.50),
                "p95_ms": e.get_response_time_percentile(0.95),
                "p99_ms": e.get_response_time_percentile(0.99),
                "max_ms": round(e.max_response_time),
                "rps": round(e.total_rps, 1),
            })
    t = stats.total
    scores = [r.get("score", r.get("percentage")) for r in ranking]
    summary = {
        "host": environment.host,
        "org_id": ORG_ID, "quiz_id": QUIZ_ID, "questions": len(QUESTIONS),
        "target_students": TARGET,
        "funnel": {k: state[k] for k in ("signup_ok", "licence_ok", "login_ok", "start_ok", "submit_ok")},
        "submit_window_s": (round(state["last_submit_at"] - state["first_submit_at"], 1)
                            if state["first_submit_at"] else None),
        "ranking_entries": len(ranking),
        "top5": [{k: r.get(k) for k in ("rank", "student_name", "score", "percentage")} for r in ranking[:5]],
        "score_min_max": [min(scores), max(scores)] if scores and None not in scores else None,
        "total": {"requests": t.num_requests, "failures": t.num_failures,
                  "failure_pct": round(t.num_failures / t.num_requests * 100, 2) if t.num_requests else 0,
                  "p50_ms": t.get_response_time_percentile(0.50),
                  "p95_ms": t.get_response_time_percentile(0.95),
                  "p99_ms": t.get_response_time_percentile(0.99),
                  "rps": round(t.total_rps, 1)},
        "endpoints": rows,
        "errors": [{"name": e.name, "error": str(e.error)[:200], "count": e.occurrences}
                   for e in stats.errors.values()],
        "students": state["students"],
    }
    RESULTS_PATH.write_text(json.dumps(summary, indent=2, default=str))

    print("\n" + "=" * 100)
    print("ORG-FLOW LOAD TEST SUMMARY")
    print("=" * 100)
    print("funnel:", " → ".join(f"{k} {v}" for k, v in summary["funnel"].items()), f"(target {TARGET})")
    print(f"ranking entries: {len(ranking)}   submit window: {summary['submit_window_s']}s")
    print(f"{'endpoint':<30}{'reqs':>8}{'fails':>7}{'p50':>8}{'p95':>8}{'p99':>8}{'max':>8}{'rps':>7}")
    for r in rows:
        print(f"{r['name'][:30]:<30}{r['requests']:>8}{r['failures']:>7}{r['p50_ms']:>8.0f}"
              f"{r['p95_ms']:>8.0f}{r['p99_ms']:>8.0f}{r['max_ms']:>8}{r['rps']:>7}")
    tt = summary["total"]
    print(f"TOTAL {tt['requests']} requests, {tt['failures']} failures ({tt['failure_pct']}%), "
          f"p95 {tt['p95_ms']:.0f} ms, {tt['rps']} rps")
    for e in summary["errors"][:10]:
        print(f"  ERR x{e['count']}: {e['name']} — {e['error']}")
    print(f"wrote {RESULTS_PATH}")
    print("=" * 100 + "\n")
