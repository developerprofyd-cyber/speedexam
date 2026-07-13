# schemas/quiz.py

from pydantic import BaseModel, Field, model_validator
from typing import List, Literal, Optional


# ─── Timer ─────────────────────────────────────────────────────────────────────

TimerMode = Literal["overall", "per-question", "none"]


# ─── Question ──────────────────────────────────────────────────────────────────

class QuestionCreate(BaseModel):
    id: Optional[str] = None
    question_type: Literal["mcq", "fill_blank"] = "mcq"
    text: str                                    # question body
    options: Optional[List[str]] = None          # required for mcq, empty for fill_blank
    correct_answer: str                          # mcq index ("0"-"3") or fill_blank text
    acceptable_answers: Optional[List[str]] = None
    case_sensitive: bool = False
    image_url: Optional[str] = None             # e.g. "question-1.jpg" or null
    marks: int = 1

    @model_validator(mode="after")
    def validate_question_type(self):
        if self.question_type == "mcq":
            if not self.options or len(self.options) != 4:
                raise ValueError("MCQ questions must have exactly 4 options")

            if self.correct_answer not in {"0", "1", "2", "3"}:
                raise ValueError("MCQ correct_answer must be one of: 0, 1, 2, 3")

        if self.question_type == "fill_blank":
            self.options = []
            if not self.correct_answer.strip():
                raise ValueError("Fill blank correct_answer is required")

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

    # Access control
    year_group: Optional[str] = None            # e.g. "Year 5–6", "All Levels"
    access_type: str = "Student Login Portal"   # "Student Login Portal" | "Direct Link" | "Both"
    access_opens: Optional[str] = None          # ISO datetime string e.g. "2025-06-01T09:00"
    access_closes: Optional[str] = None         # ISO datetime string

    # Timer
    timer_mode: TimerMode = "overall"
    timer_value: Optional[str] = None           # minutes (overall) or seconds (per-question), as string

    # Questions
    questions: List[QuestionCreate]

    # All settings in one nested object
    settings: QuizSettings


# ─── Response ──────────────────────────────────────────────────────────────────

class CreateQuizResponse(BaseModel):
    message: str
    quiz_id: str

class BulkStudentEntry(BaseModel):
    student_id: str
    name: str
    email: EmailStr
    password: str
    year_group: str
