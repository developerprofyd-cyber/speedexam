"""
Request schemas for the admin "Create New Exam" form.

An exam is stored as a `quizzes` document (so the student side, scoring, rankings
and the exam monitor keep working unchanged); these models describe what the admin
form sends and `services/exam_builder.py` turns that into the stored document.

Every field has a default that reproduces the previous behaviour, so an exam
created without touching Advance Options behaves like the exams made before.
"""

import re
from typing import List, Literal, Optional
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, field_validator, model_validator

from app.models.quiz import QuizSettings

_HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


# ── Step 1 pieces ─────────────────────────────────────────────────────────────

class NegativeMarks(BaseModel):
    """none = "Do not apply"; question_bank = each question's own negative marks;
    percent = "Apply N% negative marks for this exam" (of each question's marks)."""
    mode: Literal["none", "question_bank", "percent"] = "none"
    percent: Optional[float] = Field(default=None, ge=0, le=100)

    @model_validator(mode="after")
    def _percent_needed(self):
        if self.mode == "percent" and self.percent is None:
            raise ValueError("Enter the negative marks percentage")
        return self


class DailySlot(BaseModel):
    """"Available during fixed time slot each day". May run past midnight (22:00 → 02:00)."""
    enabled: bool = False
    start: str = "09:00"
    end: str = "17:00"
    timezone: str = "UTC"

    @field_validator("start", "end")
    @classmethod
    def _time(cls, v: str) -> str:
        if not _HHMM.match(v or ""):
            raise ValueError("Use a time like 09:30")
        h, m = v.split(":")
        return f"{int(h):02d}:{m}"

    @field_validator("timezone")
    @classmethod
    def _zone(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except Exception:
            raise ValueError("Unknown time zone")
        return v

    @model_validator(mode="after")
    def _different(self):
        if self.enabled and self.start == self.end:
            raise ValueError("The daily slot must start and end at different times")
        return self


class PickRule(BaseModel):
    """"N questions from this section" in the Auto Pick modes."""
    section_id: str
    count: int = Field(ge=1, le=500)


class Price(BaseModel):
    type: Literal["free", "paid", "package"] = "free"
    amount: Optional[float] = Field(default=None, ge=0, le=100000)
    currency: str = Field(default="USD", max_length=3)

    @model_validator(mode="after")
    def _amount(self):
        if self.type == "paid" and self.amount is None:
            raise ValueError("Enter the price for this exam")
        return self


class Retake(BaseModel):
    mode: Literal["none", "always", "below_percent"] = "none"
    # None = unlimited times
    max_times: Optional[int] = Field(default=2, ge=1, le=100)
    below_percent: Optional[float] = Field(default=None, ge=0, le=100)

    @model_validator(mode="after")
    def _threshold(self):
        if self.mode == "below_percent" and self.below_percent is None:
            raise ValueError("Enter the percentage below which a re-take is allowed")
        return self


# ── Advance options (three tabs in the form) ──────────────────────────────────

class ExamSettings(BaseModel):
    # Grading & Accessibility
    partial_marks: bool = False
    result_format: Literal["percentage", "points", "points_percentage", "points_grading"] = "percentage"
    mode: Literal["test", "tutor"] = "test"
    allow_back_question: bool = False         # "Allow going back" between questions
    allow_back_section: bool = True
    section_change_minutes: Optional[int] = Field(default=None, ge=1, le=600)
    disability_allowance: bool = False
    certificate_id: Optional[str] = None
    retake: Retake = Field(default_factory=Retake)

    # Display & Order
    display_results: Literal["none", "score", "detailed"] = "score"
    results_after_availability: bool = False
    allow_review: bool = True
    question_order: Literal["shuffle_questions", "shuffle_all", "none", "shuffle_across_sections"] = "none"
    text_highlighter: bool = False
    question_display: Literal["one", "all"] = "one"
    screen_type: Literal["default", "banking", "medical", "nursing", "abacus", "standard_cbt"] = "default"
    watermark: Optional[str] = Field(default=None, max_length=200)
    language: str = Field(default="en", max_length=10)
    mandatory_all: bool = False
    notify_admin: bool = False
    result_email: Literal["no", "taker", "recipients", "both"] = "no"
    result_sms: bool = False
    allow_pause_resume: bool = False
    allow_download_paper: bool = False
    compatibility_check: bool = False
    allow_feedback: bool = True
    show_ranking: bool = False
    show_hint: bool = False
    show_question_id: bool = False
    special_instructions: Optional[str] = Field(default=None, max_length=5000)

    # Exam Security
    proctoring: bool = False
    terminate_on_unusual: bool = False
    live_chat: bool = False
    fullscreen: bool = True
    block_copy_paste: bool = True
    tab_switch_limit: int = Field(default=3, ge=0, le=100)   # 0 = never terminate


# ── The form ──────────────────────────────────────────────────────────────────

class ExamCreate(BaseModel):
    # Step 1: exam information
    name: str = Field(min_length=1, max_length=100)
    description: Optional[str] = Field(default=None, max_length=5000)
    # "HH:MM" | "untimed" | "section" (section wise timer) | "question" (question wise timer)
    duration: str = "00:30"
    question_seconds: Optional[int] = Field(default=None, ge=5, le=3600)   # for "question"
    negative_marks: NegativeMarks = Field(default_factory=NegativeMarks)
    question_picking: Literal["auto_random", "auto_same", "manual"] = "manual"
    allow_early_submit: bool = True
    availability: Literal["always", "specific"] = "always"
    access_opens: Optional[str] = None       # ISO date-time with a time zone
    access_closes: Optional[str] = None
    daily_slot: DailySlot = Field(default_factory=DailySlot)
    show_countdown: bool = True
    assign_to: Literal["groups", "links", "series"] = "groups"

    # Step 2: who can take it
    group_ids: List[str] = Field(default_factory=list, max_length=100)
    candidate_ids: List[str] = Field(default_factory=list, max_length=2000)   # student_ids
    series_id: Optional[str] = None
    # Optional level targeting (the platform's existing auto-assignment).
    level: Optional[str] = None
    session: Optional[str] = None

    # Step 3: questions, from the question bank
    question_ids: List[str] = Field(default_factory=list, max_length=1000)   # manual pick, in order
    pick_rules: List[PickRule] = Field(default_factory=list, max_length=50)  # auto pick
    section_attempt_limit: bool = False

    price: Price = Field(default_factory=Price)
    settings: ExamSettings = Field(default_factory=ExamSettings)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = " ".join(v.split())
        if not v:
            raise ValueError("Enter the exam name")
        return v

    @field_validator("duration")
    @classmethod
    def _duration(cls, v: str) -> str:
        d = (v or "").strip().lower()
        if d.startswith("untimed"):
            return "untimed"
        if d.startswith("section"):
            return "section"
        if d.startswith("question"):
            return "question"
        m = _HHMM.match(d)
        if not m or (int(m.group(1)) == 0 and int(m.group(2)) == 0):
            raise ValueError("Duration must be HH:MM, Untimed, Section wise timer or Question wise timer")
        return f"{int(m.group(1)):02d}:{m.group(2)}"

    @field_validator("access_opens", "access_closes")
    @classmethod
    def _tz_aware(cls, v: Optional[str]) -> Optional[str]:
        # Same rule as quizzes: a time without a time zone is read differently by the
        # server (UTC) and the admin's browser (local), so it must say which.
        if v is None or not v.strip():
            return None
        from datetime import datetime

        try:
            parsed = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("Use an ISO date-time, e.g. 2026-10-11T19:00:00Z")
        if parsed.tzinfo is None:
            raise ValueError("The time must include a timezone, e.g. 2026-10-11T19:00:00Z")
        return v.strip()

    @model_validator(mode="after")
    def _consistency(self):
        from datetime import datetime

        if self.availability == "specific":
            if not self.access_opens or not self.access_closes:
                raise ValueError("Choose the start and end date & time")
            o = datetime.fromisoformat(self.access_opens.replace("Z", "+00:00"))
            c = datetime.fromisoformat(self.access_closes.replace("Z", "+00:00"))
            if c <= o:
                raise ValueError("The exam must close after it opens")
        if self.question_picking == "manual" and not self.question_ids:
            raise ValueError("Pick at least one question")
        if self.question_picking != "manual" and not self.pick_rules:
            raise ValueError("Add at least one section with a number of questions")
        if self.assign_to == "series" and not self.series_id:
            raise ValueError("Choose the exam series")
        if self.assign_to != "groups" and (self.group_ids or self.candidate_ids):
            # Links and series don't take group/candidate lists; drop them rather than store dead data.
            self.group_ids, self.candidate_ids = [], []
        return self

    def to_quiz_settings(self) -> dict:
        """The `settings` object stored on the quiz: the fields the student side already
        reads (allowBack, fullscreenEnforce, ...) plus every Advance Options value."""
        s = self.settings
        legacy = QuizSettings(
            allowBack=s.allow_back_question,
            allowSkip=not s.mandatory_all,
            allowEarlySubmit=self.allow_early_submit,
            showProgressBar=True,
            shuffleQuestions=s.question_order in ("shuffle_questions", "shuffle_all", "shuffle_across_sections"),
            shuffleOptions=s.question_order == "shuffle_all",
            fullscreenEnforce=s.fullscreen,
            disableRightClick=s.block_copy_paste,
            disableCopyPaste=s.block_copy_paste,
            tabSwitchWarning=s.tab_switch_limit > 0,
            violation_limit=max(1, s.tab_switch_limit),
        ).model_dump()
        legacy.update(s.model_dump())
        legacy["show_countdown"] = self.show_countdown
        return legacy
