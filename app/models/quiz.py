# schemas/quiz.py

from datetime import datetime

from pydantic import BaseModel, Field, field_validator, model_validator, EmailStr
from typing import List, Literal, Optional


# ─── Timer ─────────────────────────────────────────────────────────────────────

TimerMode = Literal["overall", "per-question", "none"]


# ─── Question ──────────────────────────────────────────────────────────────────

class QuestionCreate(BaseModel):
    id: Optional[str] = None
    question_type: Literal["mcq"] = "mcq"
    text: Optional[str] = None                   # question body
    options: List[str]                            # exactly 4 options
    correct_answer: str                           # option index ("0"-"3")
    image_url: Optional[str] = None             # e.g. "question-1.jpg" or null
    marks: int = 1

    @model_validator(mode="after")
    def validate_question_type(self):
        if len(self.options) != 4:
            raise ValueError("MCQ questions must have exactly 4 options")

        if self.correct_answer not in {"0", "1", "2", "3"}:
            raise ValueError("MCQ correct_answer must be one of: 0, 1, 2, 3")

        return self


# ─── Settings ───────────────────────────────────────────────────────────────

class QuizSettings(BaseModel):
    # Navigation
    allowBack: bool = False
    allowSkip: bool = True
    allowEdit: bool = True
    allowEarlySubmit: bool = True

    # UI
    showCalculator: bool = False
    showQuestionPanel: bool = True
    showProgressBar: bool = True

    # Question delivery — same quiz, per-student randomised order
    shuffleQuestions: bool = False
    shuffleOptions: bool = False

    # Timer behaviour
    autoSubmitOnTime: bool = True

    # Proctoring / anti-cheat
    fullscreenEnforce: bool = True
    disableRightClick: bool = True
    disableCopyPaste: bool = True
    tabSwitchWarning: bool = True

    # Sound
    playBackgroundMusic: bool = True
    playCorrectSound: bool = True
    playWrongSound: bool = True
    playCountdownAlert: bool = False

    # Violation limit
    violation_limit: int = Field(default=5, ge=1)


# ─── Quiz Create ───────────────────────────────────────────────────────────────
class QuizCreate(BaseModel):
    # Core info
    title: str
    description: Optional[str] = None

    # Country-agnostic level (e.g. "Novas") this quiz targets. When provided,
    # the quiz is automatically assigned to every student at that level
    # immediately after creation.
    level: Optional[str] = None

    # Solo-only: narrows a level-targeted quiz to students who registered
    # under this admin-managed session (e.g. "October"). Leave unset to reach
    # every student at the level regardless of which session they registered
    # under.
    session: Optional[str] = None

    # Legacy year_group auto-assignment — superseded by `level`, kept for any
    # caller that still sends it.
    year_group: Optional[str] = None

    # Access control
    access_type: str = "Student Login Portal"   # "Student Login Portal" | "Direct Link" | "Both"
    access_opens: Optional[str] = None          # ISO datetime string e.g. "2025-06-01T09:00"
    access_closes: Optional[str] = None         # ISO datetime string

    # Timer
    timer_mode: TimerMode = "overall"
    timer_value: Optional[str] = None           

    # Questions
    questions: List[QuestionCreate]

    # All settings in one nested object
    settings: QuizSettings

    @field_validator("access_opens", "access_closes")
    @classmethod
    def _require_timezone(cls, v: Optional[str]) -> Optional[str]:
        """Times must say which timezone they're in ("...Z" or "+05:00").

        A bare "2026-10-12T00:00:00" is read as UTC by the server but as local
        time by the admin's browser — three competition quizzes saved that way
        were set to open 5 hours later than the editor showed.
        """
        if v is None or not v.strip():
            return None
        text = v.strip()
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("Use an ISO date-time, e.g. 2026-10-11T19:00:00Z")
        if parsed.tzinfo is None:
            raise ValueError("The time must include a timezone, e.g. 2026-10-11T19:00:00Z")
        return text

    @model_validator(mode="after")
    def _window_order(self):
        if self.access_opens and self.access_closes:
            opens = datetime.fromisoformat(self.access_opens.replace("Z", "+00:00"))
            closes = datetime.fromisoformat(self.access_closes.replace("Z", "+00:00"))
            if closes <= opens:
                raise ValueError("The quiz must close after it opens.")
        return self


# ─── Response ──────────────────────────────────────────────────────────────────

class CreateQuizResponse(BaseModel):
    message: str
    quiz_id: str


# ─── Results visibility ────────────────────────────────────────────────────────

ResultsAudience = Literal["both", "student", "organization"]


class ResultsVisibilityUpdate(BaseModel):
    """
    Admin control over when a quiz's results become visible, and to whom.
      hidden    → nobody but admin sees scores / ranks
      released  → visible now
      scheduled → visible automatically once release_at passes

    audience selects who the release reaches:
      both | student | organization
    """
    mode: Literal["hidden", "released", "scheduled"]
    release_at: Optional[str] = None   # ISO datetime, required when mode == "scheduled"
    audience: ResultsAudience = "both"

    @model_validator(mode="after")
    def _check_release_at(self):
        if self.mode == "scheduled" and not self.release_at:
            raise ValueError("release_at is required when mode is 'scheduled'")
        return self


class ResultsVisibilityBulkUpdate(ResultsVisibilityUpdate):
    """Apply one visibility policy to many quizzes (or all when quiz_ids is null)."""
    quiz_ids: Optional[List[str]] = None

class BulkStudentEntry(BaseModel):
    student_id: str
    name: str
    email: EmailStr
    password: str
    year_group: str
