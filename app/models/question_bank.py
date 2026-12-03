"""
Request schemas for the admin question bank: sections, directions,
difficulty levels and questions.

Question *shape* rules (how many options, what counts as a valid answer) are
enforced per type in `app/services/question_bank.py`, not here, so one schema
can carry every type.
"""

from typing import List, Literal, Optional

from pydantic import BaseModel, Field

QuestionType = Literal[
    "mcq_radio",
    "mcq_dropdown",
    "multiple_correct",
    "fill_blank",
    "matching",
    "drag_match",
    "true_false",
    "yes_no",
    "all_correct",
    "essay",
    "audio",
    "short_answer",     # "Type the answer": one box, a number or a word
    "click_mark",       # "Click to mark": a number line, or a spot on a picture
    "tf_table",         # a table of statements, each ticked True or False
]

QuestionStatus = Literal["published", "draft"]


# ── Sections / directions / difficulty ────────────────────────────────────────

class SectionIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: Optional[str] = Field(default=None, max_length=2000)
    # Minutes; None = no section timer.
    timer_minutes: Optional[int] = Field(default=None, ge=1, le=600)


class SectionUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    description: Optional[str] = Field(default=None, max_length=2000)
    timer_minutes: Optional[int] = Field(default=None, ge=1, le=600)


class DirectionIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    # Shared passage / instruction. HTML is sanitised before it is stored.
    text: Optional[str] = Field(default=None, max_length=50000)
    image_url: Optional[str] = None


class DirectionUpdate(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=300)
    text: Optional[str] = Field(default=None, max_length=50000)
    image_url: Optional[str] = None


class DifficultyIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    weight: int = Field(default=1, ge=0, le=1000)


class DifficultyUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=100)
    weight: Optional[int] = Field(default=None, ge=0, le=1000)


# ── Questions ─────────────────────────────────────────────────────────────────

class MatchPair(BaseModel):
    left: str = Field(min_length=1, max_length=500)
    right: str = Field(min_length=1, max_length=500)


class Statement(BaseModel):
    text: str = Field(min_length=1, max_length=1000)
    correct: bool


class Hotspot(BaseModel):
    """A correct region on a picture, as percentages of the picture's width/height."""
    x: float = Field(ge=0, le=100)
    y: float = Field(ge=0, le=100)
    radius: float = Field(default=6, gt=0, le=100)


class QuestionIn(BaseModel):
    type: QuestionType
    text: str = Field(min_length=1, max_length=20000)

    section_id: Optional[str] = None
    direction_id: Optional[str] = None
    difficulty: Optional[str] = None        # a difficulty level's name
    status: QuestionStatus = "draft"
    marks: float = Field(default=1, ge=0, le=1000)
    negative_marks: float = Field(default=0, ge=0, le=1000)

    image_url: Optional[str] = None
    explanation: Optional[str] = Field(default=None, max_length=20000)
    tags: List[str] = Field(default_factory=list, max_length=30)

    # Choice types (mcq_radio, mcq_dropdown, multiple_correct, all_correct):
    # the option texts, and the 0-based indexes of the correct ones.
    options: List[str] = Field(default_factory=list, max_length=12)
    correct_options: List[int] = Field(default_factory=list)

    # true_false / yes_no: the correct side.
    correct_bool: Optional[bool] = None

    # fill_blank: accepted answers for each blank, in order of appearance.
    blanks: List[List[str]] = Field(default_factory=list, max_length=20)
    case_sensitive: bool = False

    # matching / drag_match
    pairs: List[MatchPair] = Field(default_factory=list, max_length=20)

    # Presentation, any type: "Listen to the question" (the speaker button reads the
    # text aloud, or plays `audio_url`), and "Picture with answers beside it".
    read_aloud: bool = False
    audio_url: Optional[str] = None
    layout: Literal["stack", "side"] = "stack"

    # click_mark: a number line, or a spot on `image_url`.
    mark_mode: Optional[Literal["number_line", "image"]] = None
    line_min: float = 0
    line_max: float = 10
    line_step: float = Field(default=1, gt=0)
    correct_value: Optional[float] = None
    tolerance: float = Field(default=0, ge=0)
    hotspots: List[Hotspot] = Field(default_factory=list, max_length=5)

    # tf_table: each statement and whether it is true.
    statements: List[Statement] = Field(default_factory=list, max_length=20)

    # essay / audio limits (optional)
    max_words: Optional[int] = Field(default=None, ge=1, le=20000)
    max_seconds: Optional[int] = Field(default=None, ge=1, le=3600)


class QuestionUpdate(QuestionIn):
    """Full replacement — same fields as create; the type can change."""


class BulkQuestionAction(BaseModel):
    ids: List[str] = Field(min_length=1, max_length=500)
    action: Literal["publish", "draft", "delete", "move"]
    # Only for "move": destination section (None = no section).
    section_id: Optional[str] = None
