import secrets

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
import logging

from .core.config import settings
from .core.cache import init_cache, redis_ping
from .database.indexes import ensure_indexes
from .services.ranking_scheduler import (
    run_sweep_if_leader,
    shutdown_ranking_scheduler,
    start_ranking_sweep,
)
from .services.blog_scheduler import publish_due_posts, start_blog_scheduler, stop_blog_scheduler
from .services.quiz_reminders import start_quiz_reminder_scheduler, stop_quiz_reminder_scheduler
from .routes.auth import router as auth_router
from .routes.quizzes import router as quiz_router
from .routes.submissions import router as submission_router
from .routes.rankings import router as ranking_router
from .routes.student import router as student_router
from .routes.quiz_attempts import router as quiz_attempt_router
from .routes.organization import router as organization_router
from .routes.payments import router as payments_router
from .routes.blogs import router as blogs_router
from .routes.groups import router as groups_router
from .routes.admin import router as admin_router
from .routes.exam_monitor import router as exam_monitor_router
from .routes.exam_preview import router as exam_preview_router
from .routes.sessions import router as sessions_router
from .routes.competition_dates import router as competition_dates_router
from .routes.email_prefs import router as email_prefs_router
from .routes.chapter_videos import router as chapter_videos_router
from .routes.promotions import router as promotions_router, admin_router as promotions_admin_router
from .routes.question_bank import router as question_bank_router
from .routes.admin_setup import router as admin_setup_router
from .routes.admin_candidates import router as admin_candidates_router
from .routes.admin_exams import router as admin_exams_router, public_router as public_exams_router
from .routes.admin_reports import router as admin_reports_router
from .routes.admin_settings import router as admin_settings_router, public_router as public_branding_router
from .routes.notifications import admin_router as notifications_admin_router, router as notifications_router
from .routes.papers import admin_router as papers_admin_router, public_router as papers_public_router
from .routes.admin_paper_sheets import router as paper_sheets_admin_router

# ── Logging ────────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger(__name__)

# ── CORS Origins ───────────────────────────────────────────────────────────────
# In development: ALLOWED_ORIGINS is empty → fallback to FRONTEND_URL only.
# In production: set ALLOWED_ORIGINS=https://questxquiz.com,https://app.questxquiz.com
def _get_allowed_origins() -> list[str]:
    if settings.ALLOWED_ORIGINS.strip():
        return [o.strip() for o in settings.ALLOWED_ORIGINS.split(",") if o.strip()]
    # safe fallback: only the configured frontend URL
    return [settings.FRONTEND_URL]

ALLOWED_ORIGINS = _get_allowed_origins()
logger.info("CORS allowed origins: %s", ALLOWED_ORIGINS)

# ── Rate Limiter ───────────────────────────────────────────────────────────────
# Key function: use the real client IP (respects X-Forwarded-For behind proxies).
# Use Redis as the shared store across workers *only if it actually answers* —
# otherwise fall back to per-process in-memory counters so dev without Redis
# still works.
def _redis_reachable(url: str) -> bool:
    import socket
    from urllib.parse import urlparse
    try:
        p = urlparse(url)
        with socket.create_connection((p.hostname or "127.0.0.1", p.port or 6379), timeout=1):
            return True
    except Exception:
        return False


_limiter_kwargs = dict(
    key_func=get_remote_address,
    default_limits=[settings.RATE_LIMIT],
)
if settings.REDIS_URL and _redis_reachable(settings.REDIS_URL):
    _limiter_kwargs["storage_uri"] = settings.REDIS_URL
    logger.info("Rate limiter: using Redis store")
else:
    logger.info("Rate limiter: using in-memory store (no Redis)")
limiter = Limiter(**_limiter_kwargs)

# ── App ────────────────────────────────────────────────────────────────────────
app = FastAPI(
    title="QuestX API",
    version="1.0.0",
    description="Backend API for the QuestX quiz platform.",
    # Built-in docs/openapi routes are always disabled; /docs, /redoc and
    # /openapi.json are re-registered manually below, gated by _require_docs_auth
    # so production access needs HTTP Basic Auth instead of being wide open.
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

_docs_auth = HTTPBasic()


def _require_docs_auth(credentials: HTTPBasicCredentials = Depends(_docs_auth)) -> None:
    """No-op in development. In production, requires HTTP Basic Auth matching
    DOCS_USERNAME/DOCS_PASSWORD. If DOCS_PASSWORD isn't set, docs 404 instead
    of silently becoming public."""
    if settings.ENVIRONMENT != "production":
        return
    if not settings.DOCS_PASSWORD:
        raise HTTPException(status_code=404)
    valid_username = secrets.compare_digest(credentials.username, settings.DOCS_USERNAME)
    valid_password = secrets.compare_digest(credentials.password, settings.DOCS_PASSWORD)
    if not (valid_username and valid_password):
        raise HTTPException(
            status_code=401,
            detail="Unauthorized",
            headers={"WWW-Authenticate": "Basic"},
        )


@app.get("/openapi.json", include_in_schema=False)
async def _openapi_json(_: None = Depends(_require_docs_auth)):
    return get_openapi(title=app.title, version=app.version, description=app.description, routes=app.routes)


@app.get("/docs", include_in_schema=False)
async def _swagger_docs(_: None = Depends(_require_docs_auth)):
    return get_swagger_ui_html(openapi_url="/openapi.json", title=f"{app.title} - Docs")


@app.get("/redoc", include_in_schema=False)
async def _redoc_docs(_: None = Depends(_require_docs_auth)):
    return get_redoc_html(openapi_url="/openapi.json", title=f"{app.title} - ReDoc")

# Attach rate limiter state and its built-in 429 handler
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# ── Middleware ────────────────────────────────────────────────────────────────
# Starlette applies `add_middleware` calls so the LAST one registered is the
# OUTERMOST wrapper. CORS is registered last (see bottom of this section) so it
# wraps every other middleware — including the body-size guard below. Without
# that, a 413 returned by an inner middleware would reach the browser with no
# Access-Control-Allow-Origin header and surface as an opaque CORS / "Failed to
# fetch" error instead of a readable "payload too large".

# Rate limiting
app.add_middleware(SlowAPIMiddleware)

# Response compression is handled by nginx (see deploy/nginx.conf.example),
# NOT here. GZipMiddleware compresses synchronously, inline, on the same
# event loop thread gunicorn's worker-timeout heartbeat depends on — under
# high concurrency (thousands of leaderboard/dashboard reads per second) that
# was stalling the whole worker, not just the request being compressed, and
# showed up as gunicorn CRITICAL WORKER TIMEOUT / SIGABRT under load testing.
# nginx's gzip module is C-based and doesn't touch the app's event loop.


# Security headers — injected on every response
@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    # Only sent over HTTPS — safe to include; browsers ignore it on HTTP
    response.headers["Strict-Transport-Security"] = (
        "max-age=63072000; includeSubDomains; preload"
    )
    return response


# Request body size limit — reject payloads larger than MAX_UPLOAD_SIZE_MB
@app.middleware("http")
async def limit_upload_size(request: Request, call_next):
    max_bytes = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
    if max_bytes > 0:
        content_length = request.headers.get("content-length")
        try:
            declared = int(content_length) if content_length else 0
        except ValueError:
            # A malformed header used to crash this middleware with a 500.
            return JSONResponse(status_code=400, content={"detail": "Invalid Content-Length header"})
        if declared > max_bytes:
            return JSONResponse(
                status_code=413,
                content={
                    "error": "Payload Too Large",
                    "detail": (
                        f"Request body must not exceed "
                        f"{settings.MAX_UPLOAD_SIZE_MB} MB. "
                        f"Upload images with the image button rather than pasting them."
                    ),
                },
            )
    return await call_next(request)


# CORS — registered LAST so it is the OUTERMOST middleware and every response
# (including 413s from limit_upload_size and 5xx/429s) carries CORS headers.
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    # Development only: the frontend is often opened through a VS Code / Dev Tunnel address.
    allow_origin_regex=r"https://[a-z0-9.-]+\.devtunnels\.ms" if settings.ENVIRONMENT != "production" else None,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Request-ID", "ngrok-skip-browser-warning"],
)


# ── Routers ────────────────────────────────────────────────────────────────────
app.include_router(auth_router)
app.include_router(admin_setup_router)
app.include_router(admin_candidates_router)
app.include_router(admin_exams_router)
app.include_router(public_exams_router)
app.include_router(admin_reports_router)
app.include_router(admin_settings_router)
app.include_router(public_branding_router)
app.include_router(quiz_router)
app.include_router(submission_router)
app.include_router(ranking_router)
app.include_router(student_router)
app.include_router(quiz_attempt_router)
app.include_router(organization_router)
app.include_router(payments_router)
app.include_router(blogs_router)
app.include_router(groups_router)
app.include_router(admin_router)
app.include_router(exam_monitor_router)
app.include_router(exam_preview_router)
app.include_router(sessions_router)
app.include_router(competition_dates_router)
app.include_router(email_prefs_router)
app.include_router(chapter_videos_router)
app.include_router(promotions_router)
app.include_router(promotions_admin_router)
app.include_router(question_bank_router)
app.include_router(notifications_admin_router)
app.include_router(notifications_router)
app.include_router(papers_admin_router)
app.include_router(papers_public_router)
app.include_router(paper_sheets_admin_router)


# ── Startup / Shutdown ────────────────────────────────────────────────────────
@app.on_event("startup")
async def _init_cache() -> None:
    """Ping Redis once; if it's not reachable the cache disables itself so no
    request ever waits on a dead connection. Fully non-fatal."""
    try:
        await init_cache()
    except Exception:  # pragma: no cover
        logger.exception("init_cache() failed; continuing without Redis")


@app.on_event("startup")
async def _ensure_database_indexes() -> None:
    """Create missing DB indexes. Idempotent and non-fatal."""
    try:
        await ensure_indexes()
    except Exception:  # pragma: no cover - never block startup on this
        logger.exception("ensure_indexes() failed; continuing without it")


@app.on_event("startup")
async def _start_ranking_scheduler() -> None:
    """
    Catch up any rankings that fell behind while the process was down, then
    start the periodic safety-net sweep. Non-fatal.
    """
    try:
        await run_sweep_if_leader()
        start_ranking_sweep()
    except Exception:  # pragma: no cover - never block startup on this
        logger.exception("ranking scheduler startup failed; continuing")


@app.on_event("startup")
async def _start_blog_scheduler() -> None:
    """Publish any scheduled posts that are already due, then run the loop."""
    try:
        await publish_due_posts()
        start_blog_scheduler()
    except Exception:  # pragma: no cover
        logger.exception("blog scheduler startup failed; continuing")


@app.on_event("startup")
async def _start_quiz_reminder_scheduler() -> None:
    """Email students about an hour before their quiz starts."""
    try:
        start_quiz_reminder_scheduler()
    except Exception:  # pragma: no cover
        logger.exception("quiz reminder scheduler startup failed; continuing")


@app.on_event("shutdown")
async def _stop_schedulers() -> None:
    """Graceful shutdown for the background schedulers."""
    try:
        await shutdown_ranking_scheduler()
    except Exception:  # pragma: no cover
        logger.exception("ranking scheduler shutdown failed")
    try:
        await stop_blog_scheduler()
    except Exception:  # pragma: no cover
        logger.exception("blog scheduler shutdown failed")
    try:
        await stop_quiz_reminder_scheduler()
    except Exception:  # pragma: no cover
        logger.exception("quiz reminder scheduler shutdown failed")


# ── Health / Root ──────────────────────────────────────────────────────────────
@app.get("/", tags=["Health"])
async def root():
    return {
        "status": "online",
        "service": "QuestX Backend",
        "environment": settings.ENVIRONMENT,
    }


@app.get("/health", tags=["Health"])
async def health_check():
    """Lightweight liveness probe for load balancers and uptime monitors."""
    return {"status": "healthy", "redis": await redis_ping()}
