from pydantic import BaseModel
from typing import List, Literal, Optional
from datetime import datetime


class QuizAssignmentCreate(BaseModel):
    target_type: Literal["everyone", "organization", "year_group", "individual", "group"]
    target_ids: List[str] = []
    assigned_by: Optional[str] = None

class QuizAssignmentResponse(QuizAssignmentCreate):
    id: str
    quiz_id: str
    assigned_at: datetime
