from pydantic import BaseModel
from typing import Optional


class StudentProfile(BaseModel):
    name: str
    email: str

    student_type: str

    organization_id: Optional[str] = None
    organization_name: Optional[str] = None

    year_group: str
    country: str

    status: str = "active"
