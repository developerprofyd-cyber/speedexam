from pydantic import BaseModel, model_validator
from typing import List, Optional


class Answer(BaseModel):
    question_id: str
    selected_option: Optional[str] = None
    answer: Optional[str] = None
    answer_text: Optional[str] = None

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


class SubmissionCreate(BaseModel):
    quiz_id: str
    student_id: str
    student_user_id: Optional[str] = None

    answers: List[Answer]

    time_taken: int
    
    assignment_id: Optional[str] = None

    warnings: int = 0

    @model_validator(mode="before")
    @classmethod
    def normalize_student_id(cls, data):
        if isinstance(data, dict) and data.get("student_id") is None:
            data = data.copy()
            data["student_id"] = data.get("student_user_id")
        return data
