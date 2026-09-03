from typing import List, Optional

from pydantic import BaseModel, Field


class GroupCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    student_ids: List[str] = Field(default_factory=list)


class GroupUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=120)
    student_ids: Optional[List[str]] = None


class GroupStudentRef(BaseModel):
    student_id: str
    name: Optional[str] = None
    email: Optional[str] = None
    year_group: Optional[str] = None


class GroupOut(BaseModel):
    id: str
    name: str
    student_ids: List[str]
    student_count: int
    students: List[GroupStudentRef] = Field(default_factory=list)
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
