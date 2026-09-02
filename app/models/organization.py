from pydantic import BaseModel, EmailStr, model_validator
from typing import Optional

from app.core.schooling import normalize_country, normalize_school_level


class OrgStudentCreate(BaseModel):
    """A single student added manually from the organization portal."""
    first_name: str
    last_name: str
    email: EmailStr
    password: str
    year_group: str
    country: Optional[str] = None
    state: Optional[str] = None
    phone: Optional[str] = None

    @model_validator(mode="after")
    def _normalize(self):
        self.country = normalize_country(self.country)
        self.year_group = normalize_school_level(self.country, self.year_group)
        return self

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()


class OrganizationRegister(BaseModel):
    name: str
    contact_email: EmailStr
    school_email: EmailStr
    school_phone: str
    coordinator_name: str
    coordinator_email: EmailStr
    coordinator_phone: str
    city: str
    state: str
    address: str
    password: str


class OrganizationLogin(BaseModel):
    contact_email: EmailStr
    password: str
class OrganizationForgotPasswordRequest(BaseModel):
    contact_email: EmailStr

class OrganizationResetPasswordRequest(BaseModel):
    contact_email: EmailStr
    otp: str
    new_password: str

class OrganizationOTPVerify(BaseModel):
    contact_email: EmailStr
    otp: str


class OrganizationOTPResend(BaseModel):
    contact_email: EmailStr
