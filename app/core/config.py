from typing import List, Optional

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    APP_NAME: str = "QuestX API"

    # ── Environment ────────────────────────────────────────────────────────────
    # Set to "production" in prod to tighten security (CORS, docs, etc.)
    ENVIRONMENT: str = "development"

    MONGO_URL: str
    DATABASE_NAME: str

    JWT_SECRET_KEY: str
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 43200  # 30 days

    # ── Security ───────────────────────────────────────────────────────────────
    # Comma-separated list of allowed origins, e.g.
    #   ALLOWED_ORIGINS=https://questxquiz.com,https://app.questxquiz.com
    # Falls back to FRONTEND_URL when not set. Both localhost and 127.0.0.1 are
    # listed so browser→API calls work whichever host `next dev` is opened on.
    ALLOWED_ORIGINS: str = (
        "https://questxquiz.com,"
        "http://localhost:3000,http://127.0.0.1:3000,"
        "http://localhost:3001,http://127.0.0.1:3001,"   # candidate portal (candidate/)
        "https://gsgvwzkj-3000.inc1.devtunnels.ms"        # Dev Tunnel for the admin frontend
    )

    # Maximum allowed request body size in megabytes (0 = disabled).
    # Quiz/blog images are uploaded via multipart endpoints (and downscaled in the
    # browser first), so bodies stay small — this is headroom for raw fallbacks.
    MAX_UPLOAD_SIZE_MB: int = 25

    # Rate limit applied globally: "<count> per <period>"
    # e.g. "60/minute", "200/hour"
    RATE_LIMIT: str = "120/minute"

    # Redis — response caching + shared rate-limit store + cross-worker lock.
    #
    # BLANK BY DEFAULT so a fresh deploy never depends on Redis: caching is a
    # no-op, the rate limiter uses an in-memory store, the schedulers use a
    # Mongo lock. Nothing crashes, nothing hangs.
    #
    # To turn it on, add to .env (after `apt install redis-server`):
    #   REDIS_URL=redis://127.0.0.1:6379/0
    # If it's set but Redis is down, the app pings once at startup and disables
    # the cache for that process — still no crash, still no per-request hang.
    REDIS_URL: str = ""

    # Number of web workers (read by gunicorn.conf.py). Also settable via the
    # standard WEB_CONCURRENCY env var.
    WEB_CONCURRENCY: int = 3

    RESEND_API_KEY: str
    RESEND_FROM_EMAIL: str = "onboarding@resend.dev"

    # Airwallex credentials are server-side secrets. AIRWALLEX_ENV is "prod"
    # for live payments; anything else uses the Airwallex demo environment.
    AIRWALLEX_CLIENT_ID: Optional[str] = None
    AIRWALLEX_API_KEY: Optional[str] = None
    AIRWALLEX_ENV: str = "demo"
    AIRWALLEX_WEBHOOK_SECRET: Optional[str] = None
    AWS_ACCESS_KEY_ID: Optional[str] = None
    AWS_SECRET_ACCESS_KEY: Optional[str] = None
    AWS_REGION: str = "ap-south-1"
    SES_FROM_EMAIL: str
    S3_BUCKET_NAME: Optional[str] = None
    S3_ENDPOINT_URL: Optional[str] = None
    S3_PUBLIC_BASE_URL: Optional[str] = None
    S3_OBJECT_ACL: Optional[str] = "public-read"
    DO_API_TOKEN: Optional[str] = None
    DO_REGION: Optional[str] = None
    DO_BUCKET_NAME: Optional[str] = None
    SPACES_ACCESS_KEY: Optional[str] = None
    SPACES_SECRET_KEY: Optional[str] = None

    # Uploaded paper PDFs (routes/papers.py): <id>.pdf and <id>.preview.pdf.
    PAPERS_DIR: str = "storage/papers"

    FRONTEND_URL: str = "http://localhost:3000"
    # Where candidates sign in: the same address as the admin site, which serves /candidate/...
    # Sign-in emails to candidates link here.
    CANDIDATE_URL: str = "http://localhost:3000"

    # ── API docs auth (production only) ──────────────────────────────────────────
    # /docs, /redoc and /openapi.json are open in development. In production they
    # require HTTP Basic Auth using these credentials. If DOCS_PASSWORD is unset
    # in production, the routes 404 instead of falling back to no auth.
    DOCS_USERNAME: str = "admin"
    DOCS_PASSWORD: Optional[str] = None

    # ── Invoicing ────────────────────────────────────────────────────────────
    # The seller block printed on every invoice. Set these in .env to the
    # business's registered details before invoicing real customers — they
    # are what makes the document usable as a record for the buyer.
    COMPANY_LEGAL_NAME: str = "Quest X"
    COMPANY_ADDRESS_LINE1: Optional[str] = None
    COMPANY_ADDRESS_LINE2: Optional[str] = None
    COMPANY_CITY: Optional[str] = None
    COMPANY_STATE: Optional[str] = None
    COMPANY_POSTAL_CODE: Optional[str] = None
    COMPANY_COUNTRY: str = "United States"
    # Employer Identification Number, printed as "Tax ID (EIN)".
    COMPANY_TAX_ID: Optional[str] = None
    COMPANY_EMAIL: Optional[str] = None
    COMPANY_PHONE: Optional[str] = None
    COMPANY_WEBSITE: str = "questxquiz.com"
    # Where replies and unsubscribe-by-email requests go. Falls back to
    # COMPANY_EMAIL when blank.
    SUPPORT_REPLY_TO: Optional[str] = None

    # Absolute path to the logo printed on invoices. Blank uses the one
    # bundled at app/assets/invoice-logo.png.
    COMPANY_LOGO_PATH: Optional[str] = None

    INVOICE_NUMBER_PREFIX: str = "QX"
    # US sales tax is state-level and depends on nexus and on whether the
    # state taxes digital/educational services — an accountant's call, not a
    # default we can guess. 0 prints an explicit "not collected" note.
    INVOICE_TAX_PERCENT: float = 0.0
    INVOICE_TAX_LABEL: str = "Sales tax"
    # Printed on every invoice so a customer with a billing problem knows
    # where to go.
    INVOICE_REFUND_POLICY_URL: str = "https://questxquiz.com/refund-policy"
    INVOICE_FOOTER_NOTE: Optional[str] = None

    class Config:
        env_file = ".env"
        # Allow Resend_API_KEY from .env to map to RESEND_API_KEY
        env_file_encoding = "utf-8"
        case_sensitive = False
        # A leftover key in .env (e.g. the old STRIPE_* ones) must never stop
        # the API from starting.
        extra = "ignore"


settings = Settings()