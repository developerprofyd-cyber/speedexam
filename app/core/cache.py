"""
Thin async Redis cache with graceful degradation.

Behaviour:
  * REDIS_URL blank            -> disabled, no client is ever created.
  * REDIS_URL set + reachable  -> caching, shared rate-limit store, shared lock.
  * REDIS_URL set + unreachable-> disabled for a cooldown window (circuit
    breaker), so requests never hang waiting on a dead Redis, then retried —
    a transient blip during a traffic spike (e.g. a load test) must not
    disable caching for the rest of that worker process's life. `init_cache()`
    at startup does an initial check up front.

Every helper is safe to call regardless of state — reads miss, writes/deletes
are no-ops.
"""

import asyncio
import json
import logging
import os
import time
from typing import Any, Optional

from app.core.config import settings

logger = logging.getLogger(__name__)

try:  # redis is a normal dependency, but never let a missing/broken import crash the app
    from redis import asyncio as aioredis
except Exception:  # pragma: no cover
    aioredis = None  # type: ignore

_client: "Optional[Any]" = None
_disabled_until: float = 0.0
_DISABLE_COOLDOWN_S = float(os.getenv("REDIS_DISABLE_COOLDOWN_S", "20"))
# Hard backstop, independent of the redis client's own socket_connect_timeout/
# socket_timeout — observed in production that a silently-dropped-packet style
# failure (vs. an active refusal) can make the client hang far longer than its
# configured socket timeouts (28s+ seen against a 2s setting). Every call site
# below is wrapped in this so one bad request can never stall a whole worker.
_OP_TIMEOUT_S = float(os.getenv("REDIS_OP_TIMEOUT_S", "2.5"))


async def _with_timeout(coro):
    return await asyncio.wait_for(coro, timeout=_OP_TIMEOUT_S)


def disable_cache(reason: str = "") -> None:
    global _client, _disabled_until
    _disabled_until = time.monotonic() + _DISABLE_COOLDOWN_S
    _client = None  # drop the pool too — a saturated pool doesn't heal itself
    logger.warning(
        "Redis cache disabled for %ss%s", _DISABLE_COOLDOWN_S, f": {reason}" if reason else ""
    )


def get_redis():
    """Return a shared async Redis client, or None if unavailable/disabled."""
    global _client
    if _disabled_until and time.monotonic() < _disabled_until:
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
            max_connections=int(os.getenv("REDIS_MAX_CONNECTIONS", "100")),
        )
        return _client
    except Exception as exc:  # pragma: no cover
        disable_cache(f"client init failed ({exc})")
        return None


def _on_error(exc: Exception) -> None:
    # Connection-level problems (including our own hard timeout) take Redis
    # out of rotation for a cooldown.
    name = type(exc).__name__
    if isinstance(exc, asyncio.TimeoutError) or "Connection" in name or "Timeout" in name:
        disable_cache(f"{name}")
    else:
        logger.debug("redis op error: %s", exc)


async def init_cache() -> bool:
    """Ping Redis once at startup; disable the cache for the process if it fails."""
    r = get_redis()
    if r is None:
        return False
    try:
        await _with_timeout(r.ping())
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
        raw = await _with_timeout(r.get(key))
        return json.loads(raw) if raw is not None else None
    except Exception as exc:
        _on_error(exc)
        return None


async def cache_set_json(key: str, value: Any, ttl: int = 300) -> None:
    r = get_redis()
    if r is None:
        return
    try:
        await _with_timeout(r.set(key, json.dumps(value, default=str), ex=ttl))
    except Exception as exc:
        _on_error(exc)


async def cache_delete(*keys: str) -> None:
    r = get_redis()
    if r is None or not keys:
        return
    try:
        await _with_timeout(r.delete(*keys))
    except Exception as exc:
        _on_error(exc)


async def cache_delete_prefix(prefix: str) -> None:
    """Delete every key starting with `prefix` (non-blocking SCAN)."""
    r = get_redis()
    if r is None:
        return
    try:
        async def _sweep():
            async for key in r.scan_iter(match=f"{prefix}*", count=500):
                await r.delete(key)
        await _with_timeout(_sweep())
    except Exception as exc:
        _on_error(exc)


async def redis_ping() -> bool:
    r = get_redis()
    if r is None:
        return False
    try:
        return bool(await _with_timeout(r.ping()))
    except Exception as exc:
        _on_error(exc)
        return False
