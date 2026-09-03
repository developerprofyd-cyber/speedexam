from datetime import date as DateType, time as TimeType
from pydantic import BaseModel, EmailStr, model_validator
from typing import Optional
from app.core.schooling import normalize_country, normalize_school_level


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

    @model_validator(mode="after")
    def validate_schooling(self):
        self.country = normalize_country(self.country)
        self.year_group = normalize_school_level(self.country, self.year_group)
        return self


class UserLogin(BaseModel):
    email: EmailStr
    password: str
class AdminRegister(BaseModel):
    name: str
    email: EmailStr
    password: str

class ForgotPasswordRequest(BaseModel):
    email: EmailStr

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

    @model_validator(mode="after")
    def normalize_row_country(self):
        if self.country:
            self.country = normalize_country(self.country)
            if not self.country:
                raise ValueError(
                    "Country must be one of: USA, UK, Ireland, Australia, "
                    "Canada, New Zealand"
                )
        return self

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()


class OTPVerify(BaseModel):
    email: EmailStr
    otp: str


class OTPResend(BaseModel):
    email: EmailStr
