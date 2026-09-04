from datetime import datetime
from typing import Optional
from pydantic import BaseModel, Field


class RegistrationSessionCreate(BaseModel):
    """Admin-managed registration intake label shown to solo students at signup."""
    label: str = Field(..., min_length=1, max_length=60)
    is_active: bool = True


class RegistrationSessionUpdate(BaseModel):
    label: Optional[str] = Field(None, min_length=1, max_length=60)
    is_active: Optional[bool] = None


class RegistrationSessionOut(BaseModel):
    id: str
    label: str
    is_active: bool
    created_at: Optional[datetime] = None
