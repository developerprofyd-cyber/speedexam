import asyncio
import os
from datetime import datetime, timedelta

os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DATABASE_NAME", "testdb")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret")
os.environ.setdefault("RESEND_API_KEY", "test-resend")
os.environ.setdefault("STRIPE_SECRET_KEY", "test-stripe")
os.environ.setdefault("STRIPE_WEBHOOK_SECRET", "whsec_test")
os.environ.setdefault("SES_FROM_EMAIL", "test@example.com")

import pytest
from fastapi import HTTPException

from app.core import otp
from app.core.downloads import content_disposition, pdf_text, strip_sensitive
from app.core.security import create_access_token, decode_session_token
from app.routes.quiz_attempts import serialize_quiz
from app.services import scoring


# ── scoring ──────────────────────────────────────────────────────────────────

NUMERIC_Q = {"id": "q1", "options": ["3", "1", "0", "2"], "correct_answer": "2", "marks": 1}


def test_numeric_option_text_is_not_mistaken_for_the_index():
    # "2" is the text of option 3 (wrong); the answer is option 2, text "0".
    assert scoring.is_correct_answer({"selected_option": "2"}, NUMERIC_Q) is False
    assert scoring.is_correct_answer({"selected_option": "0"}, NUMERIC_Q) is True


def test_legacy_index_answers_still_score():
    q = {"options": ["a", "b", "c", "d"], "correct_answer": "1"}
    assert scoring.is_correct_answer({"selected_option": "1"}, q) is True
    assert scoring.is_correct_answer({"selected_option": "b"}, q) is True
    assert scoring.is_correct_answer({"selected_option": "2"}, q) is False


def test_every_option_for_every_question_does_not_score(monkeypatch):
    quiz = {"questions": [NUMERIC_Q, {**NUMERIC_Q, "id": "q2"}]}

    class FakeQuizzes:
        async def find_one(self, *a, **k):
            return quiz

    monkeypatch.setattr(scoring, "db", type("DB", (), {"quizzes": FakeQuizzes()})())
    spray = [
        {"question_id": qid, "selected_option": opt}
        for qid in ("q1", "q2") for opt in NUMERIC_Q["options"]
    ]
    repeated = [{"question_id": "q1", "selected_option": "0"}] * 10

    spray_result = asyncio.run(scoring.calculate_score("65f000000000000000000001", spray))
    repeat_result = asyncio.run(scoring.calculate_score("65f000000000000000000001", repeated))

    assert spray_result["percentage"] == 0          # last answer per question ("2") is wrong
    assert repeat_result == {"score": 1, "percentage": 50.0}


def test_zero_mark_quiz_does_not_divide_by_zero(monkeypatch):
    class FakeQuizzes:
        async def find_one(self, *a, **k):
            return {"questions": []}

    monkeypatch.setattr(scoring, "db", type("DB", (), {"quizzes": FakeQuizzes()})())
    assert asyncio.run(scoring.calculate_score("65f000000000000000000001", [])) == {"score": 0, "percentage": 0}


# ── answer key ───────────────────────────────────────────────────────────────

def test_attempt_payload_never_contains_the_answer_key():
    quiz = {"_id": "x", "questions": [{"id": "q", "options": ["a"], "correct_answer": "0"}]}
    assert "correct_answer" not in serialize_quiz(quiz)["questions"][0]


# ── tokens ───────────────────────────────────────────────────────────────────

def test_purpose_tokens_are_not_accepted_as_logins():
    signup = create_access_token({"purpose": "signup_email_verify", "email": "a@b.c"}, timedelta(minutes=5))
    login = create_access_token({"user_id": "1", "role": "student"})
    assert decode_session_token(signup) is None
    assert decode_session_token(login)["role"] == "student"
    assert decode_session_token("not-a-token") is None


# ── one-time codes ───────────────────────────────────────────────────────────

class FakeCodes:
    def __init__(self, doc):
        self.doc = doc

    async def find_one_and_update(self, query, update, return_document=None):
        if self.doc.get("reset_otp") != query.get("reset_otp"):
            return None
        for k, v in update["$inc"].items():
            self.doc[k] = self.doc.get(k, 0) + v
        return dict(self.doc)

    async def update_one(self, query, update):
        for k in update.get("$unset", {}):
            self.doc.pop(k, None)


def test_codes_are_six_digits():
    code = otp.new_code()
    assert len(code) == 6 and code.isdigit()


def test_code_locks_after_max_attempts():
    doc = {"_id": 1, **otp.issue_fields("reset_otp", "123456", timedelta(minutes=10))}
    col = FakeCodes(doc)

    for _ in range(otp.MAX_ATTEMPTS):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(otp.check_code(col, dict(col.doc), "reset_otp", "000000"))
        assert exc.value.status_code == 400

    # Even the right code is refused once the attempts are spent.
    with pytest.raises(HTTPException) as exc:
        asyncio.run(otp.check_code(col, dict(col.doc), "reset_otp", "123456"))
    assert exc.value.status_code == 429
    assert "reset_otp" not in col.doc


def test_correct_code_passes_and_expired_code_fails():
    doc = {"_id": 1, **otp.issue_fields("reset_otp", "123456", timedelta(minutes=10))}
    asyncio.run(otp.check_code(FakeCodes(doc), dict(doc), "reset_otp", "123456"))

    doc["reset_otp_expiry"] = datetime.utcnow() - timedelta(seconds=1)
    with pytest.raises(HTTPException):
        asyncio.run(otp.check_code(FakeCodes(doc), dict(doc), "reset_otp", "123456"))


def test_resend_cooldown():
    doc = otp.issue_fields("otp", "123456", timedelta(minutes=10))
    assert otp.recently_sent(doc, "otp") is True
    doc["otp_sent_at"] = datetime.utcnow() - timedelta(minutes=2)
    assert otp.recently_sent(doc, "otp") is False


# ── download helpers ─────────────────────────────────────────────────────────

def test_content_disposition_is_latin1_safe():
    header = content_disposition('Quiz "رياضيات"; 1.pdf')
    header.encode("latin-1")  # must not raise
    assert "filename*=UTF-8''" in header


def test_pdf_text_escapes_markup_and_sensitive_fields_are_stripped():
    assert pdf_text("St Mary & <John>") == "St Mary &amp; &lt;John&gt;"
    doc = strip_sensitive({"name": "A", "password": "h", "reset_otp": "1", "otp_attempts": 2})
    assert doc == {"name": "A"}
