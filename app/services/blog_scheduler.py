"""
Auto-publish scheduled blog posts.

A background loop flips posts from `status: "scheduled"` to `"published"` once
their `scheduled_for` time has passed. Runs in-process (no external scheduler)
and is guarded so only one worker does the work each tick.
"""


import asyncio
import logging
from datetime import datetime, timedelta, timezone

from app.core.cache import cache_delete_prefix
from app.database.mongodb import db
from app.services.ranking_scheduler import _acquire_lock  # reuse the tiny mutex

logger = logging.getLogger(__name__)

CHECK_INTERVAL_SECONDS = 60

_task: "asyncio.Task | None" = None


async def publish_due_posts() -> int:
    """Publish every scheduled post whose time has arrived. Returns the count."""
    now = datetime.now(timezone.utc)
    published = 0

    cursor = db.blogs.find({
        "status": "scheduled",
        "scheduled_for": {"$lte": now},
    })
    async for post in cursor:
        await db.blogs.update_one(
            {"_id": post["_id"], "status": "scheduled"},
            {"$set": {
                "status": "published",
                "published_at": post.get("scheduled_for") or now,
                "scheduled_for": None,
                "updated_at": now,
            }},
        )
        published += 1
        logger.info("Auto-published scheduled post: %s", post.get("slug"))

    if published:
        await cache_delete_prefix("blog:")
    return published


async def _loop() -> None:
    while True:
        try:
            await asyncio.sleep(CHECK_INTERVAL_SECONDS)
            # short TTL so exactly one worker publishes each minute
            if await _acquire_lock("blog_publish", ttl_seconds=CHECK_INTERVAL_SECONDS - 10):
                await publish_due_posts()
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("blog scheduler tick failed")


def start_blog_scheduler() -> None:
    global _task
    if _task and not _task.done():
        return
    _task = asyncio.create_task(_loop())


async def stop_blog_scheduler() -> None:
    global _task
    if _task:
        _task.cancel()
        _task = None
