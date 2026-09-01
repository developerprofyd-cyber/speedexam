"""
Debounced, off-request-path scheduling for ranking regeneration.

The ranking *logic* lives in ``app.services.ranking.generate_rankings`` and is
unchanged. This module only controls **when** and **how often** it runs:

* Submissions call ``schedule_ranking_regen(quiz_id)`` instead of awaiting the
  regen inline, so the student's "submitted" response returns immediately.
* Repeated calls for the same quiz within ``DEBOUNCE_SECONDS`` collapse into a
  single run — a burst of N submissions triggers ~1 regen, not N.
* ``resync_stale_rankings`` is a safety net for regens dropped by a process
  restart while a debounce timer was pending.

Everything here runs in-process on the app's event loop (no Redis / no separate
worker). With multiple uvicorn workers each worker debounces independently, so
a burst may cause up to `worker_count` regens instead of one — still far fewer
than one-per-submission, and ``generate_rankings`` is idempotent.
"""

import asyncio
import logging
from datetime import datetime, timedelta
from uuid import uuid4

from pymongo import ReturnDocument
from pymongo.errors import PyMongoError

from app.database.mongodb import db
from app.services.ranking import generate_rankings

logger = logging.getLogger(__name__)

# Wait this long after the most recent submission for a quiz before regenerating.
DEBOUNCE_SECONDS = 5.0

# How often the safety sweep looks for quizzes whose rankings fell behind.
SWEEP_INTERVAL_SECONDS = 600

# quiz_id -> pending debounce task
_pending: dict[str, asyncio.Task] = {}
# quiz_ids with a regen currently running
_running: set[str] = set()
# quiz_ids that received a new request while their regen was running
_rerun: set[str] = set()

_sweep_task: "asyncio.Task | None" = None


async def _run_now(quiz_id: str) -> None:
    if quiz_id in _running:
        # Inputs changed while a regen is in flight — run once more after it.
        _rerun.add(quiz_id)
        return

    _running.add(quiz_id)
    try:
        await generate_rankings(quiz_id)
    except Exception:
        logger.exception("ranking regen failed for quiz %s", quiz_id)
    finally:
        _running.discard(quiz_id)

    if quiz_id in _rerun:
        _rerun.discard(quiz_id)
        await _run_now(quiz_id)


async def _debounced(quiz_id: str) -> None:
    try:
        await asyncio.sleep(DEBOUNCE_SECONDS)
    except asyncio.CancelledError:
        return
    _pending.pop(quiz_id, None)
    await _run_now(quiz_id)


def schedule_ranking_regen(quiz_id: str) -> None:
    """
    Non-blocking. Queue a rankings regeneration for ``quiz_id``, collapsing
    repeated calls within ``DEBOUNCE_SECONDS`` into a single run.
    """
    if not quiz_id:
        return

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # Called outside an event loop (e.g. a sync script) — best effort.
        asyncio.run(generate_rankings(quiz_id))
        return

    existing = _pending.get(quiz_id)
    if existing and not existing.done():
        existing.cancel()
    _pending[quiz_id] = loop.create_task(_debounced(quiz_id))


async def _acquire_lock(name: str, ttl_seconds: int) -> bool:
    """
    Best-effort cross-process mutex. Returns True if this process now holds
    `name` for ~`ttl_seconds`. Prefers Redis (`SET NX EX`); falls back to a
    single Mongo doc when Redis is not configured.
    """
    from app.core.cache import get_redis

    redis = get_redis()
    if redis is not None:
        try:
            got = await redis.set(f"lock:{name}", uuid4().hex, nx=True, ex=ttl_seconds)
            return bool(got)
        except Exception:  # pragma: no cover - fall through to Mongo
            pass

    now = datetime.utcnow()
    cutoff = now - timedelta(seconds=ttl_seconds)
    token = uuid4().hex
    try:
        doc = await db.system_locks.find_one_and_update(
            {"_id": name, "locked_at": {"$lt": cutoff}},
            {"$set": {"locked_at": now, "owner": token}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return bool(doc) and doc.get("owner") == token
    except PyMongoError:
        return False


async def resync_stale_rankings() -> int:
    """
    Regenerate rankings for any quiz whose newest submission is newer than its
    newest ranking snapshot (or which has submissions but no rankings).

    Runs sequentially and off the request path. Safe to call on startup and on
    a timer.
    """
    regenerated = 0
    quiz_ids = await db.submissions.distinct("quiz_id")

    for quiz_id in quiz_ids:
        latest_sub = await db.submissions.find_one(
            {"quiz_id": quiz_id},
            sort=[("submitted_at", -1)],
            projection={"submitted_at": 1},
        )
        if not latest_sub:
            continue

        latest_rank = await db.rankings.find_one(
            {"quiz_id": quiz_id},
            sort=[("snapshot_at", -1)],
            projection={"snapshot_at": 1},
        )

        sub_at = latest_sub.get("submitted_at")
        rank_at = latest_rank.get("snapshot_at") if latest_rank else None

        if rank_at is None or (sub_at is not None and sub_at > rank_at):
            try:
                await generate_rankings(quiz_id)
                regenerated += 1
            except Exception:
                logger.exception("resync regen failed for quiz %s", quiz_id)

    if regenerated:
        logger.info("resync_stale_rankings regenerated %d quiz(zes)", regenerated)
    return regenerated


async def run_sweep_if_leader() -> int:
    """
    Run ``resync_stale_rankings`` only if this process wins the sweep lock.
    Lets several uvicorn workers each call this without doing duplicate work.
    """
    # TTL shorter than the sweep interval so exactly one worker runs each cycle.
    if not await _acquire_lock("ranking_sweep", ttl_seconds=SWEEP_INTERVAL_SECONDS // 2):
        return 0
    return await resync_stale_rankings()


async def _sweep_loop() -> None:
    while True:
        try:
            await asyncio.sleep(SWEEP_INTERVAL_SECONDS)
            await run_sweep_if_leader()
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("ranking sweep iteration failed")


def start_ranking_sweep() -> None:
    """Start the periodic safety-net sweep (idempotent)."""
    global _sweep_task
    if _sweep_task and not _sweep_task.done():
        return
    _sweep_task = asyncio.create_task(_sweep_loop())


async def shutdown_ranking_scheduler() -> None:
    """
    On graceful shutdown: stop the sweep and flush any quiz that still had a
    debounced regen pending, so a deploy doesn't drop it.
    """
    global _sweep_task
    if _sweep_task:
        _sweep_task.cancel()
        _sweep_task = None

    pending_quiz_ids = list(_pending.keys())
    for task in _pending.values():
        task.cancel()
    _pending.clear()

    for quiz_id in pending_quiz_ids:
        try:
            await generate_rankings(quiz_id)
        except Exception:
            logger.exception("shutdown flush regen failed for quiz %s", quiz_id)
