from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
import logging

from .core.config import settings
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
# Key function: use the real client IP (respects X-Forwarded-For behind proxies)
limiter = Limiter(
    key_func=get_remote_address,
    default_limits=[settings.RATE_LIMIT],
)

# ── App ────────────────────────────────────────────────────────────────────────
app = FastAPI(
    title="QuestX API",
    version="1.0.0",
    description="Backend API for the QuestX quiz platform.",
    # Disable interactive docs in production to reduce attack surface
    docs_url=None if settings.ENVIRONMENT == "production" else "/docs",
    redoc_url=None if settings.ENVIRONMENT == "production" else "/redoc",
)

# Attach rate limiter state and its built-in 429 handler
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# ── Middleware (applied in reverse order — bottom runs first) ──────────────────

# 1. CORS — only the allowed origins, not wildcard "*"
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
)

# 2. Rate limiting (SlowAPI must come after CORS so preflight OPTIONS pass first)
# app.add_middleware(SlowAPIMiddleware)

# 3. GZip compression for large responses (threshold: 1 KB)
app.add_middleware(GZipMiddleware, minimum_size=1024)


# 4. Security headers — injected on every response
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


# 5. Request body size limit — reject payloads larger than MAX_UPLOAD_SIZE_MB
@app.middleware("http")
async def limit_upload_size(request: Request, call_next):
    max_bytes = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
    if max_bytes > 0:
        content_length = request.headers.get("content-length")
        if content_length and int(content_length) > max_bytes:
            return JSONResponse(
                status_code=413,
                content={
                    "error": "Payload Too Large",
                    "detail": (
                        f"Request body must not exceed "
                        f"{settings.MAX_UPLOAD_SIZE_MB} MB."
                    ),
                },
            )
    return await call_next(request)


# ── Routers ────────────────────────────────────────────────────────────────────
app.include_router(auth_router)
app.include_router(quiz_router)
app.include_router(submission_router)
app.include_router(ranking_router)
app.include_router(student_router)
app.include_router(quiz_attempt_router)
app.include_router(organization_router)
app.include_router(payments_router)
app.include_router(blogs_router)
app.include_router(groups_router)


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
    return {"status": "healthy"}
