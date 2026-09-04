from pydantic import BaseModel
from typing import List, Literal, Optional
from datetime import datetime


class QuizAssignmentCreate(BaseModel):
    target_type: Literal[
        "everyone", "organization", "year_group", "individual", "group",
        # level: country-agnostic level name (e.g. "Novas") — matches every
        #   student at that level, solo or organization, regardless of country.
        # session: admin-managed registration intake (e.g. "October") — solo
        #   students only, matched by what they picked at registration.
        "level", "session",
    ]
    target_ids: List[str] = []
    assigned_by: Optional[str] = None

class QuizAssignmentResponse(QuizAssignmentCreate):
    id: str
    quiz_id: str
    assigned_at: datetime
