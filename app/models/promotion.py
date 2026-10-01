# app/models/promotion.py
"""
Request bodies for the promotions module — coupons, referral settings and
manual wallet adjustments.

Money is entered by the admin in dollars (e.g. 3.50) and stored in cents.
"""

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

DiscountType = Literal["percent", "fixed", "bonus_seats"]
AppliesTo = Literal["student", "organization", "both"]
CouponStatus = Literal["draft", "active", "paused"]

CODE_PATTERN = r"^[A-Z0-9][A-Z0-9_-]{2,31}$"


class CouponBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    description: Optional[str] = Field(None, max_length=300)
    discount_type: DiscountType
    # percent → 1–100, fixed → dollars, bonus_seats → whole seats
    value: float = Field(..., gt=0)
    applies_to: AppliesTo = "both"
    max_uses: Optional[int] = Field(None, ge=1)
    max_uses_per_account: int = Field(1, ge=1)
    min_seats: Optional[int] = Field(None, ge=1)
    organization_id: Optional[str] = None
    starts_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None

    @model_validator(mode="after")
    def _check(self):
        if self.discount_type == "percent" and self.value > 100:
            raise ValueError("A percent discount can't be more than 100.")
        if self.discount_type == "bonus_seats":
            if self.value != int(self.value):
                raise ValueError("Bonus seats must be a whole number.")
            if self.applies_to != "organization":
                raise ValueError("Bonus seats only work for organizations.")
        if self.organization_id and self.applies_to == "student":
            raise ValueError("A coupon locked to an organization can't be for students only.")
        if self.min_seats and self.applies_to == "student":
            raise ValueError("Minimum seats only applies to organizations.")
        # An organization only gets a coupon's benefit after buying a set
        # number of licences first — e.g. "buy 50, get 5 free".
        if self.applies_to != "student" and not self.min_seats:
            raise ValueError(
                "Set how many licences an organization must buy before this coupon works."
            )
        if self.starts_at and self.ends_at and self.ends_at <= self.starts_at:
            raise ValueError("The end date must be after the start date.")
        return self


class CouponCreate(CouponBase):
    code: str = Field(..., description="What customers type at checkout")
    status: CouponStatus = "draft"

    @field_validator("code")
    @classmethod
    def _code(cls, v: str) -> str:
        import re
        v = (v or "").strip().upper()
        if not re.match(CODE_PATTERN, v):
            raise ValueError(
                "Code must be 3–32 characters: letters, numbers, dashes or underscores."
            )
        return v


class CouponUpdate(CouponBase):
    """Everything except the code, which stays fixed once people may have it."""


class CouponStatusUpdate(BaseModel):
    status: CouponStatus


class ReferralSettingsUpdate(BaseModel):
    enabled: bool = True
    discount_percent: int = Field(30, ge=0, le=100)
    referrals_required: int = Field(5, ge=1, le=100)
    # How many times one student can earn their fee back.
    max_refunds_per_student: int = Field(1, ge=1, le=100)


class OrgReferralSettingsUpdate(BaseModel):
    enabled: bool = True
    # Free licences for the new school, added to its first purchase.
    referred_bonus_seats: int = Field(5, ge=0, le=10000)
    # Optional % off the new school's first licence purchase.
    discount_percent: int = Field(0, ge=0, le=100)
    # Paid schools needed for each reward, and the free licences it gives.
    referrals_required: int = Field(1, ge=1, le=100)
    reward_seats: int = Field(5, ge=0, le=10000)


class WalletAdjust(BaseModel):
    amount: float = Field(..., description="Dollars; negative to deduct")
    note: str = Field(..., min_length=1, max_length=200)

    @field_validator("amount")
    @classmethod
    def _nonzero(cls, v: float) -> float:
        if round(v * 100) == 0:
            raise ValueError("Amount can't be zero.")
        return v


class QuoteRequest(BaseModel):
    code: Optional[str] = None
    quantity: Optional[int] = Field(None, ge=1, le=100000)
