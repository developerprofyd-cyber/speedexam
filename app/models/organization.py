from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator
from typing import List, Optional

from app.core.schooling import normalize_country, normalize_school_level, extract_level
from app.models.user import validate_new_password


class OrgStudentCreate(BaseModel):
    """
    A single student added manually from the organization portal.
    Name, email, password, country and year_group are required — a student
    without a year_group can't be placed in a level, so it can never auto-
    receive a level-targeted quiz. Everything else (state, city, phone) stays
    optional.
    """
    first_name: str
    last_name: str
    email: EmailStr
    password: str
    country: str
    year_group: str
    state: Optional[str] = None
    city: Optional[str] = None
    phone: Optional[str] = None
    phone_number: Optional[str] = None
    level: Optional[str] = None

    _validate_password = field_validator("password")(validate_new_password)

    @model_validator(mode="after")
    def _normalize(self):
        self.country = normalize_country(self.country)
        self.year_group = normalize_school_level(self.country, self.year_group)
        self.level = extract_level(self.year_group)
        return self

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()


class AdminSoloStudentCreate(OrgStudentCreate):
    """Admin adds a solo student manually — same fields as an organization
    student, plus the registration session (an intake like 'October 2026')."""
    session: Optional[str] = None


class OrgStudentUpdate(BaseModel):
    """Edit a student from the organization portal. All fields optional."""
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    email: Optional[EmailStr] = None
    password: Optional[str] = None          # only changes if provided
    year_group: Optional[str] = None
    country: Optional[str] = None
    state: Optional[str] = None
    city: Optional[str] = None
    phone: Optional[str] = None
    phone_number: Optional[str] = None
    status: Optional[str] = None            # "active" | "suspended"
    level: Optional[str] = None

    @model_validator(mode="after")
    def _normalize(self):
        if self.country is not None:
            self.country = normalize_country(self.country)
        if self.year_group is not None and self.country is not None:
            self.year_group = normalize_school_level(self.country, self.year_group)
        if self.year_group is not None:
            self.level = extract_level(self.year_group)
        return self


class OrgQuizSchedule(BaseModel):
    """An organization's access window for a quiz, applied to its own students."""
    quiz_id: str
    opens_at: str                           # UTC ISO datetime "2026-09-10T09:00:00Z"
    timezone: Optional[str] = None          # org's IANA zone, for the email
    notify: bool = True                     # email affected students


class LicenceChange(BaseModel):
    """Grant or revoke licences for a batch of the organization's students."""
    student_ids: List[str] = Field(..., min_length=1, max_length=1000)


class OrganizationRegister(BaseModel):
    name: str
    contact_email: EmailStr
    school_email: EmailStr
    school_phone: str
    coordinator_name: str
    coordinator_email: EmailStr
    coordinator_phone: str
    # Optional — some older/partner sign-up flows don't collect it. When
    # present it's used to default the country on the org's own student
    # roster (CSV bulk-import, manual add) so coordinators aren't asked for
    # it twice.
    country: Optional[str] = None
    city: str
    state: str
    address: str
    password: str

    _validate_password = field_validator("password")(validate_new_password)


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
