from pydantic import BaseModel, EmailStr
from typing import Optional


class UserCreate(BaseModel):
    name: str
    email: EmailStr
    password: str

    # solo | organization
    student_type: str
    
    status: str = "active"
    year_group: str
    country: Optional[str] = None
    organization_id: Optional[str] = None
    organization_name: Optional[str] = None


class UserLogin(BaseModel):
    email: EmailStr
    password: str
class AdminRegister(BaseModel):
    name: str
    email: EmailStr
    password: str


class AdminLogin(BaseModel):
    email: EmailStr
    password: str
class BulkStudentEntry(BaseModel):
    name: str
    email: EmailStr
    password: str
    year_group: str


class OTPVerify(BaseModel):
    email: EmailStr
    otp: str


class OTPResend(BaseModel):
    email: EmailStr