from datetime import date as DateType, time as TimeType, datetime as DateTimeType
import re
import unicodedata

from pydantic import ConfigDict, BaseModel, EmailStr, Field, field_validator, model_validator
from typing import Optional
from app.core.schooling import normalize_country, normalize_school_level, extract_level



# ── Name validation ──────────────────────────────────────────────────────────
# Signup bots put their advert in the name fields, because the OTP email
# quotes the name back to whatever address they gave — turning the form into
# a spam relay. Names are letters and ordinary name punctuation, nothing else.

_LINK_LIKE = re.compile(
    r"(https?://|www\.|t\.me|[a-z0-9-]+\.(com|net|org|ru|tr|xyz|top|info|io|link|shop|club))",
    re.I,
)
_NAME_PUNCT = " '\u2019.-"


def validate_person_name(value: str, field: str = "Name") -> str:
    """A person's name: letters in any alphabet, spaces, hyphens, apostrophes.

    Rejects digits, slashes, @, links and every other symbol.
    """
    v = " ".join((value or "").strip().split())
    if not v:
        raise ValueError(f"{field} is required.")
    if len(v) > 40:
        raise ValueError(f"{field} must be 40 characters or fewer.")
    if "@" in v or _LINK_LIKE.search(v):
        raise ValueError(f"{field} can't contain a link or an email address.")
    for ch in v:
        if ch in _NAME_PUNCT:
            continue
        # L* = a letter in any alphabet; Mn/Mc = accents and combining marks.
        if unicodedata.category(ch)[0] == "L" or unicodedata.category(ch) in ("Mn", "Mc"):
            continue
        raise ValueError(
            f"{field} can only contain letters, spaces, hyphens and apostrophes."
        )
    return v


def validate_org_name(value: str, field: str = "Name", limit: int = 120) -> str:
    """An institution name — digits and '&' are fine, links and slashes aren't."""
    v = " ".join((value or "").strip().split())
    if not v:
        raise ValueError(f"{field} is required.")
    if len(v) > limit:
        raise ValueError(f"{field} must be {limit} characters or fewer.")
    if "/" in v or "\\" in v or _LINK_LIKE.search(v):
        raise ValueError(f"{field} can't contain a link or slashes.")
    if any(unicodedata.category(ch)[0] == "C" for ch in v):
        raise ValueError(f"{field} contains invalid characters.")
    return v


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

    @field_validator("first_name")
    @classmethod
    def _check_first_name(cls, v: str) -> str:
        return validate_person_name(v, "First name")

    @field_validator("last_name")
    @classmethod
    def _check_last_name(cls, v: str) -> str:
        return validate_person_name(v, "Last name")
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
    # Optional SMS opt-in checkbox on the sign-up form (unticked by default).
    sms_consent: bool = False

    _validate_password = field_validator("password")(validate_new_password)

    @model_validator(mode="after")
    def validate_schooling(self):
        raw_country = self.country
        self.country = normalize_country(raw_country)
        if raw_country and raw_country.strip() and not self.country:
            raise ValueError("Unknown country — please pick it from the list")
        self.year_group = normalize_school_level(self.country, self.year_group)
        self.level = extract_level(self.year_group)
        return self


class UserLogin(BaseModel):
    # An email, or the username of an organization student who has no email
    # (see `generate_username`) — hence `str` rather than `EmailStr`.
    email: str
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

    _validate_password = field_validator("new_password")(validate_new_password)
class AdminLogin(BaseModel):
    email: EmailStr
    password: str
class BulkStudentEntry(BaseModel):
    first_name: str
    last_name: str

    @field_validator("first_name")
    @classmethod
    def _check_first_name(cls, v: str) -> str:
        return validate_person_name(v, "First name")

    @field_validator("last_name")
    @classmethod
    def _check_last_name(cls, v: str) -> str:
        return validate_person_name(v, "Last name")
    # Both are left out when the school holds no email for its pupils — the
    # import then generates a username and password for each row instead.
    email: Optional[EmailStr] = None
    password: Optional[str] = None
    phone_number: Optional[str] = None
    year_group: str
    country: Optional[str] = None
    state: Optional[str] = None
    # Optional per-student fields (can come from CSV columns)
    phone: Optional[str] = None
    level: Optional[str] = None

    @model_validator(mode="after")
    def _check_password(self):
        if self.password is not None:
            validate_new_password(self.password)
        return self

    @model_validator(mode="after")
    def normalize_row_country(self):
        if self.country:
            self.country = normalize_country(self.country)
            if not self.country:
                raise ValueError("Unknown country — use the country's name or 2-letter code")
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
    def _name_ok(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        return validate_person_name(v, "Name")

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
    # The student's device timezone ("America/New_York"), sent automatically.
    # Quiz windows are local times everywhere, so this is the clock the
    # window is read on.
    timezone: Optional[str] = None


class SignupStart(BaseModel):
    """Step 1 of registration — the address to send a code to, nothing else."""
    email: EmailStr

    # Older clients post the whole form here; only the address is read.
    model_config = ConfigDict(extra="ignore")


class SignupComplete(BaseModel):
    """Step 2 — the code, the token from step 1, and the form the browser held."""
    verification_token: str
    otp: str
    profile: UserCreate
    # From a friend's link (/register?ref=CODE). Unknown codes are ignored.
    referral_code: Optional[str] = Field(None, max_length=40)
    # Coupon brought to sign-up (QR code). Recorded as pending until they pay.
    coupon_code: Optional[str] = Field(None, max_length=40)


class OTPVerify(BaseModel):
    email: EmailStr
    otp: str


class OTPResend(BaseModel):
    email: EmailStr
