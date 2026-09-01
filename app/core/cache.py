"""
Thin async Redis cache with graceful degradation.

Behaviour:
  * REDIS_URL blank            -> disabled, no client is ever created.
  * REDIS_URL set + reachable  -> caching, shared rate-limit store, shared lock.
  * REDIS_URL set + unreachable-> disabled after the first failure (circuit
    breaker), so requests never hang waiting on a dead Redis. `init_cache()`
    at startup does this check up front.

Every helper is safe to call regardless of state — reads miss, writes/deletes
are no-ops.
"""

import json
import logging
from typing import Any, Optional

from app.core.config import settings

logger = logging.getLogger(__name__)

try:  # redis is a normal dependency, but never let a missing/broken import crash the app
    from redis import asyncio as aioredis
except Exception:  # pragma: no cover
    aioredis = None  # type: ignore

_client: "Optional[Any]" = None
_disabled = False


def disable_cache(reason: str = "") -> None:
    global _disabled
    if not _disabled:
        _disabled = True
        logger.warning("Redis cache disabled%s", f": {reason}" if reason else "")


def get_redis():
    """Return a shared async Redis client, or None if unavailable/disabled."""
    global _client
    if _disabled:
        return None
    if _client is not None:
        return _client

    url = (getattr(settings, "REDIS_URL", "") or "").strip()
    if not url or aioredis is None:
        disable_cache("REDIS_URL not set" if aioredis else "redis package not importable")
        return None

    try:
        _client = aioredis.from_url(
            url,
            encoding="utf-8",
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=2,
            retry_on_timeout=False,
            health_check_interval=30,
        )
        return _client
    except Exception as exc:  # pragma: no cover
        disable_cache(f"client init failed ({exc})")
        return None


def _on_error(exc: Exception) -> None:
    # Connection-level problems take Redis out of rotation for good.
    name = type(exc).__name__
    if "Connection" in name or "Timeout" in name:
        disable_cache(f"{name}")
    else:
        logger.debug("redis op error: %s", exc)


async def init_cache() -> bool:
    """Ping Redis once at startup; disable the cache for the process if it fails."""
    r = get_redis()
    if r is None:
        return False
    try:
        await r.ping()
        logger.info("Redis cache: connected (%s)", settings.REDIS_URL)
        return True
    except Exception as exc:
        disable_cache(f"startup ping failed ({exc})")
        return False


async def cache_get_json(key: str) -> Optional[Any]:
    r = get_redis()
    if r is None:
        return None
    try:
        raw = await r.get(key)
        return json.loads(raw) if raw is not None else None
    except Exception as exc:
        _on_error(exc)
        return None


async def cache_set_json(key: str, value: Any, ttl: int = 300) -> None:
    r = get_redis()
    if r is None:
        return
    try:
        await r.set(key, json.dumps(value, default=str), ex=ttl)
    except Exception as exc:
        _on_error(exc)


async def cache_delete(*keys: str) -> None:
    r = get_redis()
    if r is None or not keys:
        return
    try:
        await r.delete(*keys)
    except Exception as exc:
        _on_error(exc)


async def cache_delete_prefix(prefix: str) -> None:
    """Delete every key starting with `prefix` (non-blocking SCAN)."""
    r = get_redis()
    if r is None:
        return
    try:
        async for key in r.scan_iter(match=f"{prefix}*", count=500):
            await r.delete(key)
    except Exception as exc:
        _on_error(exc)


async def redis_ping() -> bool:
    r = get_redis()
    if r is None:
        return False
    try:
        return bool(await r.ping())
    except Exception as exc:
        _on_error(exc)
        return False
