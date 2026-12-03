import asyncio
from types import SimpleNamespace

import pytest
from bson import ObjectId
from fastapi import HTTPException

from app.services import exam_access, exam_builder, quiz_schedule


class NoSchedule:
    async def find_one(self, _query):
        return None


def test_link_exam_uses_public_audience_without_assignments(monkeypatch):
    class Assignments:
        def __init__(self):
            self.inserted = None

        async def delete_many(self, _query):
            return None

        async def insert_many(self, docs):
            self.inserted = docs

    assignments = Assignments()
    monkeypatch.setattr(exam_builder, "db", SimpleNamespace(quiz_assignments=assignments))

    asyncio.run(
        exam_builder.sync_assignments(
            "exam-1", ["group-1"], ["candidate-1"], "Grade 3", "Session 1", "links"
        )
    )

    assert assignments.inserted is None


def test_public_link_replaces_assignment_and_solo_schedule(monkeypatch):
    async def denied_assignment(_quiz, _student):
        return "denied"

    monkeypatch.setattr(quiz_schedule, "org_assignment_access", denied_assignment)
    monkeypatch.setattr(quiz_schedule, "db", SimpleNamespace(student_quiz_schedules=NoSchedule()))
    monkeypatch.setattr(exam_access, "ensure_in_daily_slot", lambda _quiz: None)
    quiz = {"_id": ObjectId(), "assign_to": "links"}
    student = {"student_id": "candidate-1", "status": "active", "subscription_status": "active"}

    with pytest.raises(HTTPException) as denied:
        asyncio.run(quiz_schedule.enforce_quiz_access(quiz, student))
    assert denied.value.status_code == 403

    asyncio.run(quiz_schedule.enforce_quiz_access(quiz, student, public_link_access=True))


def test_public_link_does_not_bypass_solo_subscription(monkeypatch):
    async def denied_assignment(_quiz, _student):
        return "denied"

    monkeypatch.setattr(quiz_schedule, "org_assignment_access", denied_assignment)
    monkeypatch.setattr(exam_access, "ensure_in_daily_slot", lambda _quiz: None)
    with pytest.raises(HTTPException) as denied:
        asyncio.run(
            quiz_schedule.enforce_quiz_access(
                {"_id": ObjectId(), "assign_to": "links"},
                {"student_id": "candidate-1", "status": "active", "subscription_status": "inactive"},
                public_link_access=True,
            )
        )
    assert denied.value.status_code == 403


def test_public_link_still_rejects_suspended_accounts(monkeypatch):
    async def denied_assignment(_quiz, _student):
        return "denied"

    monkeypatch.setattr(quiz_schedule, "org_assignment_access", denied_assignment)
    monkeypatch.setattr(exam_access, "ensure_in_daily_slot", lambda _quiz: None)

    with pytest.raises(HTTPException) as denied:
        asyncio.run(
            quiz_schedule.enforce_quiz_access(
                {"_id": ObjectId(), "assign_to": "links"},
                {"student_id": "candidate-1", "status": "suspended"},
                public_link_access=True,
            )
        )
    assert denied.value.status_code == 403
