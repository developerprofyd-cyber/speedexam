from datetime import date as DateType, time as TimeType, datetime as DateTimeType
from pydantic import BaseModel, EmailStr, field_validator, model_validator
from typing import Optional
from app.core.schooling import normalize_country, normalize_school_level, extract_level


def validate_new_password(value: str) -> str:
    """Require a reasonable password for newly created accounts."""
    if len(value) < 8:
        raise ValueError("Password must be at least 8 characters.")
    if not any(char.islower() for char in value):
        raise ValueError("Password must include a lowercase letter.")
    if not any(char.isupper() for char in value):
        raise ValueError("Password must include an uppercase letter.")
    if not any(char.isdigit() for char in value):
        raise ValueError("Password must include a number.")
    return value


class UserCreate(BaseModel):
    first_name: str
    last_name: str
    email: EmailStr
    password: str
    phone_number: Optional[str] = None
    date: Optional[DateType] = None
    time: Optional[TimeType] = None

    # solo | organization
    student_type: str

    status: str = "active"
    year_group: str
    country: Optional[str] = None
    state: Optional[str] = None
    city: Optional[str] = None
    organization_id: Optional[str] = None
    organization_name: Optional[str] = None
    # Country-agnostic level derived from year_group, e.g. "Novas" — set
    # automatically, not accepted from the client.
    level: Optional[str] = None
    # Solo-only: the admin-managed registration intake (e.g. "October").
    session: Optional[str] = None

    _validate_password = field_validator("password")(validate_new_password)

    @model_validator(mode="after")
    def validate_schooling(self):
        self.country = normalize_country(self.country)
        self.year_group = normalize_school_level(self.country, self.year_group)
        self.level = extract_level(self.year_group)
        return self


class UserLogin(BaseModel):
    email: EmailStr
    password: str
class AdminRegister(BaseModel):
    name: str
    email: EmailStr
    password: str

    _validate_password = field_validator("password")(validate_new_password)

class ForgotPasswordRequest(BaseModel):
    email: EmailStr

class ResetOTPVerify(BaseModel):
    email: EmailStr
    otp: str

class ResetPasswordRequest(BaseModel):
    email: EmailStr
    otp: str
    new_password: str
class AdminLogin(BaseModel):
    email: EmailStr
    password: str
class BulkStudentEntry(BaseModel):
    first_name: str
    last_name: str
    email: EmailStr
    password: str
    phone_number: Optional[str] = None
    year_group: str
    country: Optional[str] = None
    state: Optional[str] = None
    # Optional per-student fields (can come from CSV columns)
    phone: Optional[str] = None
    level: Optional[str] = None

    _validate_password = field_validator("password")(validate_new_password)

    @model_validator(mode="after")
    def normalize_row_country(self):
        if self.country:
            self.country = normalize_country(self.country)
            if not self.country:
                raise ValueError(
                    "Country must be one of: USA, UK, Ireland, Australia, "
                    "Canada, New Zealand"
                )
        self.level = extract_level(self.year_group)
        return self

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()


class StudentProfileUpdate(BaseModel):
    """Fields a student may change about their own profile from the portal."""
    name: Optional[str] = None
    phone: Optional[str] = None
    country: Optional[str] = None
    state: Optional[str] = None
    city: Optional[str] = None
    year_group: Optional[str] = None
    # Profile picture: a data: URI (client resizes it small) or a hosted URL.
    # An empty string clears the picture.
    image: Optional[str] = None

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not v.strip():
            raise ValueError("Name cannot be blank.")
        return v.strip() if v else v

    @field_validator("image")
    @classmethod
    def _image_ok(cls, v: Optional[str]) -> Optional[str]:
        if v is None or v == "":
            return v
        if not (v.startswith("data:image/") or v.startswith("http://") or v.startswith("https://")):
            raise ValueError("Image must be an uploaded picture or a valid URL.")
        if len(v) > 600_000:
            raise ValueError("Image is too large — please choose a smaller picture.")
        return v


class StudentQuizScheduleCreate(BaseModel):
    """A solo student booking their own start time for an assigned quiz."""
    quiz_id: str
    scheduled_start: DateTimeType


class OTPVerify(BaseModel):
    email: EmailStr
    otp: str


class OTPResend(BaseModel):
    email: EmailStr
