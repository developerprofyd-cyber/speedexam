from pydantic import BaseModel, EmailStr
from typing import Optional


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
