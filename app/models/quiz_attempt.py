from pydantic import BaseModel, Field, model_validator
from pydantic.functional_validators import BeforeValidator
from typing import Annotated, List, Literal, Optional, Any


def coerce_to_str(v: Any) -> Optional[str]:
    if v is None:
        return None
    return str(v)


CoercedStr = Annotated[Optional[str], BeforeValidator(coerce_to_str)]


class AttemptAnswer(BaseModel):
    question_id: str
    selected_option: CoercedStr = None
    answer: CoercedStr = None
    answer_text: CoercedStr = None

    @model_validator(mode="before")
    @classmethod
    def normalize_answer_value(cls, data):
        if isinstance(data, dict) and data.get("selected_option") is None:
            data = data.copy()
            data["selected_option"] = (
                data.get("answer")
                if data.get("answer") is not None
                else data.get("answer_text")
            )
        return data

    @model_validator(mode="after")
    def require_answer_value(self):
        if self.selected_option is None:
            raise ValueError("selected_option, answer, or answer_text is required")
        return self

    def normalized(self):
        return {
            "question_id": self.question_id,
            "selected_option": self.selected_option
        }


class StartAttempt(BaseModel):
    quiz_id: str
    student_id: str
    student_user_id: Optional[str] = None
    public_token: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def normalize_student_id(cls, data):
        if isinstance(data, dict) and data.get("student_id") is None:
            data = data.copy()
            data["student_id"] = data.get("student_user_id")
        return data


class ActivityEvent(BaseModel):
    event: Literal["left", "returned"]


class ChatMessage(BaseModel):
    text: str


class FeedbackIn(BaseModel):
    rating: int = Field(ge=1, le=5)
    comment: Optional[str] = Field(default=None, max_length=2000)


class ProgressUpdate(BaseModel):
    answers: List[AttemptAnswer] = []
    current_question_id: Optional[str] = None
    current_question_index: int = 0
    time_spent: int = 0
    remaining_time: Optional[int] = None
    warnings: int = 0
    # Per-question mode: frontend tells backend when it moved to a new question
    question_started_at: Optional[str] = None   # ISO datetime string, sent by frontend
