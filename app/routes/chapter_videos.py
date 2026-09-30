"""
The chapter-video manifest: which MP4 plays before a quiz, per level.

Served from the database rather than baked into the frontend bundle, so
re-running `scripts/upload_chapter_videos.py` — when the CDN is switched on,
say — changes what students see without rebuilding or redeploying the site.

Keys are chapter numbers as strings, matching the eight levels in order:
1 Novas, 2 Cadets, 3 Voyagers, 4 Quasars, 5 Titans, 6 Guardians,
7 Sentinels, 8 Legends.
"""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.core.security import get_current_admin
from app.database.mongodb import db

router = APIRouter(prefix="/chapter-videos", tags=["Chapter videos"])

MANIFEST_ID = "chapter-videos"
CHAPTERS = [str(n) for n in range(1, 9)]


class ChapterVideoManifest(BaseModel):
    videos: dict[str, str] = Field(default_factory=dict)


@router.get("", summary="Chapter video URLs, keyed by chapter number")
@router.get("/", include_in_schema=False)
async def get_chapter_videos():
    doc = await db.app_settings.find_one({"_id": MANIFEST_ID})
    videos = (doc or {}).get("videos") or {}
    return {
        "videos": {k: v for k, v in videos.items() if isinstance(v, str) and v},
        "updated_at": (doc or {}).get("updated_at"),
    }


@router.put("", summary="Replace the manifest (admin, or the upload script)")
@router.put("/", include_in_schema=False)
async def put_chapter_videos(
    payload: ChapterVideoManifest,
    admin: dict = Depends(get_current_admin),
):
    videos = {
        str(k): v.strip()
        for k, v in (payload.videos or {}).items()
        if isinstance(v, str) and v.strip()
    }
    unknown = sorted(set(videos) - set(CHAPTERS))
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"Chapters must be 1-8; got {', '.join(unknown)}",
        )

    await db.app_settings.update_one(
        {"_id": MANIFEST_ID},
        {"$set": {"videos": videos, "updated_at": datetime.utcnow()}},
        upsert=True,
    )
    return {"message": f"{len(videos)} chapter videos saved", "videos": videos}
