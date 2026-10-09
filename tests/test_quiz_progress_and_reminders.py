import asyncio
import os
from datetime import datetime, timedelta

os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DATABASE_NAME", "testdb")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret")
os.environ.setdefault("RESEND_API_KEY", "test-resend")
os.environ.setdefault("SES_FROM_EMAIL", "test@example.com")

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from app.services import quiz_progress, quiz_reminders, quiz_schedule
from app.services.quiz_schedule import utc_iso


# ── A tiny in-memory stand-in for the Motor collections these use ────────────

_MISSING = object()


def _matches(doc: dict, query: dict) -> bool:
    for key, cond in query.items():
        if key == "$or":
            if not any(_matches(doc, c) for c in cond):
                return False
            continue
        value = doc.get(key)
        values = value if isinstance(value, list) else [value]
        if isinstance(cond, dict) and any(k.startswith("$") for k in cond):
            for op, arg in cond.items():
                if op == "$in" and not any(v in arg for v in values):
                    return False
                if op == "$nin" and any(v in arg for v in values):
                    return False
                if op == "$ne" and value == arg:
                    return False
                if op == "$gt" and not (value is not None and value > arg):
                    return False
                if op == "$lte" and not (value is not None and value <= arg):
                    return False
        elif value != cond:
            return False
    return True


class _Cursor:
    def __init__(self, docs):
        self.docs = docs

    def sort(self, key, direction=1):
        self.docs.sort(key=lambda d: str(d.get(key) or ""), reverse=direction == -1)
        return self

    async def to_list(self, length=None):
        return list(self.docs)

    def __aiter__(self):
        self._it = iter(self.docs)
        return self

    async def __anext__(self):
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration


class FakeCollection:
    def __init__(self, docs=(), unique=None):
        self.docs = [dict(d) for d in docs]
        for d in self.docs:
            d.setdefault("_id", ObjectId())
        self.unique = unique

    def find(self, query=None, projection=None):
        return _Cursor([d for d in self.docs if _matches(d, query or {})])

    async def find_one(self, query=None, projection=None):
        return next((d for d in self.docs if _matches(d, query or {})), None)

    async def distinct(self, field, query=None):
        return list({d.get(field) for d in self.docs if _matches(d, query or {})})

    async def insert_one(self, doc):
        if self.unique and any(all(d.get(k) == doc.get(k) for k in self.unique) for d in self.docs):
            raise DuplicateKeyError("duplicate")
        self.docs.append({"_id": ObjectId(), **doc})

    async def delete_one(self, query):
        for i, d in enumerate(self.docs):
            if _matches(d, query):
                del self.docs[i]
                return


class FakeDB:
    def __init__(self, **collections):
        self._c = collections

    def __getattr__(self, name):
        return self._c.setdefault(name, FakeCollection())


def _use(monkeypatch, db):
    for module in (quiz_progress, quiz_reminders, quiz_schedule):
        monkeypatch.setattr(module, "db", db)


QUIZ_ID = ObjectId()
NOW = datetime.utcnow()


def _student(sid, **extra):
    return {"role": "student", "student_id": sid, "status": "active",
            "email": f"{sid}@example.com", "name": sid.upper(), **extra}


# ── Progress chart ───────────────────────────────────────────────────────────

def test_progress_buckets_each_reached_student_by_level(monkeypatch):
    quiz = {"_id": QUIZ_ID, "title": "Round 1", "level": "Novas",
            "access_opens": "2026-10-01T00:00:00Z", "access_closes": "2099-01-01T00:00:00Z"}
    qid = str(QUIZ_ID)
    db = FakeDB(
        quizzes=FakeCollection([quiz]),
        quiz_assignments=FakeCollection([
            {"quiz_id": qid, "target_type": "organization", "target_ids": ["O1", "O2"]},
            {"quiz_id": qid, "target_type": "level", "target_ids": ["Novas"],
             "session_filter": "October"},
        ]),
        users=FakeCollection([
            _student("s1", organization_id="O1", level="Novas"),   # submitted
            _student("s2", organization_id="O1", level="Novas"),   # taking it now
            _student("s3", organization_id="O1", level="Novas"),   # walked away
            _student("s4", organization_id="O1", level="Novas"),   # school scheduled
            _student("s5", organization_id="O2", level="Novas"),   # school hasn't
            _student("s9", organization_id="O1", level="Cadets"),  # wrong level
            _student("x1", organization_id="O1", level="Novas", status="suspended"),
            _student("s6", level="Novas", session="October"),      # solo, booked
            _student("s7", year_group="Grade 3 (Novas)", session="October"),  # solo, not booked
            _student("s8", level="Novas", session="April"),        # wrong session
        ]),
        submissions=FakeCollection([{"quiz_id": qid, "student_id": "s1"}]),
        quiz_attempts=FakeCollection([
            {"quiz_id": qid, "student_id": "s1", "status": "submitted"},
            {"quiz_id": qid, "student_id": "s2", "status": "in_progress",
             "started_at": NOW - timedelta(minutes=5), "last_activity_at": NOW,
             "timer_mode": "overall", "total_duration_seconds": 2400},
            {"quiz_id": qid, "student_id": "s3", "status": "in_progress",
             "started_at": NOW - timedelta(hours=3), "last_activity_at": NOW - timedelta(hours=3),
             "timer_mode": "overall", "total_duration_seconds": 2400},
        ]),
        org_quiz_schedules=FakeCollection([{"organization_id": "O1", "quiz_id": qid}]),
        student_quiz_schedules=FakeCollection([{"student_id": "s6", "quiz_id": qid}]),
    )
    _use(monkeypatch, db)

    result = asyncio.run(quiz_progress.quiz_progress(qid))

    assert result["levels"] == [{
        "level": "Novas",
        "not_scheduled": 2,   # s5, s7
        "not_started": 2,     # s4, s6
        "in_progress": 1,     # s2
        "not_finished": 1,    # s3
        "submitted": 1,       # s1
        "total": 7,
    }]
    assert result["totals"]["total"] == 7
    assert [q["id"] for q in result["quizzes"]] == [qid]


def test_progress_all_quizzes_sums_across_quizzes_and_skips_drafts(monkeypatch):
    q1, q2, draft = ObjectId(), ObjectId(), ObjectId()
    db = FakeDB(
        quizzes=FakeCollection([
            {"_id": q1, "title": "A", "access_opens": "2026-10-01T00:00:00Z"},
            {"_id": q2, "title": "B", "access_opens": "2026-10-02T00:00:00Z"},
            {"_id": draft, "title": "Draft", "access_opens": None},
        ]),
        quiz_assignments=FakeCollection([
            {"quiz_id": str(q), "target_type": "everyone", "target_ids": []}
            for q in (q1, q2, draft)
        ]),
        users=FakeCollection([
            _student("a", level="Novas"),
            _student("b", level="Cadets"),
            _student("c"),
        ]),
        student_quiz_schedules=FakeCollection([{"student_id": "a", "quiz_id": str(q1)}]),
    )
    _use(monkeypatch, db)

    result = asyncio.run(quiz_progress.quiz_progress(None))

    by_level = {r["level"]: r for r in result["levels"]}
    assert [r["level"] for r in result["levels"]] == ["Novas", "Cadets", "No level"]
    assert by_level["Novas"]["not_started"] == 1 and by_level["Novas"]["not_scheduled"] == 1
    assert by_level["Cadets"]["total"] == 2          # two quizzes, never the draft
    assert {q["title"] for q in result["quizzes"]} == {"A", "B"}


# ── 1-hour reminders ─────────────────────────────────────────────────────────

def _reminder_db(org_opens, solo_opens, solo_updated):
    qid = str(QUIZ_ID)
    long_ago = NOW - timedelta(days=2)
    return FakeDB(
        quizzes=FakeCollection([{"_id": QUIZ_ID, "title": "Round 1", "level": None}]),
        quiz_assignments=FakeCollection([
            {"quiz_id": qid, "target_type": "organization", "target_ids": ["O1"]},
            {"quiz_id": qid, "target_type": "individual", "target_ids": ["solo"]},
        ]),
        users=FakeCollection([
            _student("ready", organization_id="O1"),
            _student("started", organization_id="O1"),
            _student("noemail", organization_id="O1", email=None),
            _student("unlicensed", organization_id="O1", licensed=False),
            _student("solo", subscription_status="active"),
        ]),
        quiz_attempts=FakeCollection([
            {"quiz_id": qid, "student_id": "started", "status": "in_progress"},
        ]),
        org_quiz_schedules=FakeCollection([{
            "organization_id": "O1", "quiz_id": qid, "opens_at": utc_iso(org_opens),
            "timezone": "Asia/Karachi", "updated_at": long_ago,
        }]),
        student_quiz_schedules=FakeCollection([{
            "student_id": "solo", "quiz_id": qid, "opens_at": utc_iso(solo_opens),
            "timezone": "America/New_York", "updated_at": solo_updated,
        }]),
        quiz_reminders=FakeCollection(unique=("quiz_id", "student_id", "opens_at")),
    )


def _capture_sends(monkeypatch, ok=True):
    sent = []

    def fake_send(to_email, name, title, opens, tz_name, unsub):
        sent.append((to_email, tz_name))
        return ok

    async def always(email, category="notifications"):
        return True

    monkeypatch.setattr(quiz_reminders, "send_quiz_reminder_email", fake_send)
    monkeypatch.setattr(quiz_reminders, "should_send", always)
    monkeypatch.setattr(quiz_reminders, "unsubscribe_url", lambda e: "https://x/unsub")
    monkeypatch.setattr(quiz_reminders, "SENDS_PER_SECOND", 10_000)
    return sent


def test_reminds_due_students_once(monkeypatch):
    db = _reminder_db(NOW + timedelta(minutes=45), NOW + timedelta(minutes=30),
                      NOW - timedelta(days=1))
    _use(monkeypatch, db)
    sent = _capture_sends(monkeypatch)

    first = asyncio.run(quiz_reminders.send_due_reminders())
    second = asyncio.run(quiz_reminders.send_due_reminders())

    assert first == 2 and second == 0
    assert sorted(sent) == [("ready@example.com", "Asia/Karachi"),
                            ("solo@example.com", "America/New_York")]


def test_skips_starts_outside_the_hour_and_just_booked(monkeypatch):
    # School starts in 5 minutes (too late); solo starts in 30 but was only
    # booked 10 minutes ago.
    db = _reminder_db(NOW + timedelta(minutes=5), NOW + timedelta(minutes=30),
                      NOW - timedelta(minutes=10))
    _use(monkeypatch, db)
    sent = _capture_sends(monkeypatch)

    assert asyncio.run(quiz_reminders.send_due_reminders()) == 0
    assert sent == []


def test_failed_send_is_retried_next_tick(monkeypatch):
    db = _reminder_db(NOW + timedelta(minutes=45), NOW + timedelta(hours=5),
                      NOW - timedelta(days=1))
    _use(monkeypatch, db)
    _capture_sends(monkeypatch, ok=False)
    assert asyncio.run(quiz_reminders.send_due_reminders()) == 0
    assert db.quiz_reminders.docs == []

    sent = _capture_sends(monkeypatch, ok=True)
    assert asyncio.run(quiz_reminders.send_due_reminders()) == 1
    assert sent == [("ready@example.com", "Asia/Karachi")]
