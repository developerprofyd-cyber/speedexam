"""
Admin-managed competition dates — the cohorts announced on the main page.

The home page countdown shows one tab per cohort, and the hero's
"REGISTER FOR <MONTH YEAR>" button follows the featured cohort. Stored as a
single document in `site_settings` since the list is small and always
edited as a whole.
"""

from datetime import datetime, timezone
from typing import List

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator

from app.core.security import get_current_admin
from app.database.mongodb import db

router = APIRouter(prefix="/competition-dates", tags=["Competition Dates"])

_DOC_ID = "competition_schedule"

# What the main page showed before the dates became editable — used until an
# admin saves their own list.
DEFAULT_COHORTS = [
    {"label": "COHORT 1 — OCT 2026", "date": "2026-10-12T00:00:00Z", "featured": True},
    {"label": "COHORT 2 — APR 2027", "date": "2027-04-01T00:00:00Z", "featured": False},
]


class Cohort(BaseModel):
    label: str = Field(..., min_length=1, max_length=60)
    # When the competition starts; the countdown runs to this instant.
    date: datetime
    # Drives the hero's "REGISTER FOR <MONTH YEAR>" button. Exactly one.
    featured: bool = False

    @field_validator("label")
    @classmethod
    def _strip_label(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Label is required")
        return v

    @field_validator("date")
    @classmethod
    def _as_utc(cls, v: datetime) -> datetime:
        # A naive value is taken to already be UTC.
        return v.replace(tzinfo=timezone.utc) if v.tzinfo is None else v.astimezone(timezone.utc)


class CompetitionSchedule(BaseModel):
    cohorts: List[Cohort] = Field(..., min_length=1, max_length=6)


def _iso(value) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value)


def _serialize(cohorts: list[dict], updated_at=None) -> dict:
    return {
        "cohorts": [
            {"label": c["label"], "date": _iso(c["date"]), "featured": bool(c.get("featured"))}
            for c in cohorts
        ],
        "updated_at": _iso(updated_at) if updated_at else None,
    }


@router.get("/")
async def get_competition_dates():
    """Public — read by the main page."""
    doc = await db.site_settings.find_one({"_id": _DOC_ID})
    if not doc or not doc.get("cohorts"):
        return _serialize(DEFAULT_COHORTS)
    return _serialize(doc["cohorts"], doc.get("updated_at"))


@router.put("/")
async def save_competition_dates(
    payload: CompetitionSchedule,
    admin: dict = Depends(get_current_admin),
):
    """Replace the whole list. Cohorts are kept in date order."""
    cohorts = sorted(payload.cohorts, key=lambda c: c.date)

    labels = [c.label.lower() for c in cohorts]
    if len(set(labels)) != len(labels):
        raise HTTPException(status_code=400, detail="Each cohort needs a different label")

    featured = [c for c in cohorts if c.featured]
    if len(featured) > 1:
        raise HTTPException(status_code=400, detail="Only one cohort can be featured")
    if not featured:
        # Default to the next one still to come, else the last.
        now = datetime.now(timezone.utc)
        upcoming = next((c for c in cohorts if c.date >= now), cohorts[-1])
        upcoming.featured = True

    docs = [c.model_dump() for c in cohorts]
    updated_at = datetime.now(timezone.utc)
    await db.site_settings.update_one(
        {"_id": _DOC_ID},
        {"$set": {"cohorts": docs, "updated_at": updated_at}},
        upsert=True,
    )
    return _serialize(docs, updated_at)
