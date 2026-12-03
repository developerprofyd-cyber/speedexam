# QuestX API — backend for questxquiz.com

FastAPI + MongoDB (Motor, async) backend for a kids' quiz competition platform. Frontend is a separate Next.js app (localhost:3000).

## Run / test / deploy
- Dev: `python run.py` → uvicorn `app.main:app` on port **8002** with reload. Prod: gunicorn (`gunicorn.conf.py`) under pm2 (`questx-backend`) behind nginx.
- Tests: `pytest` (`tests/`, deps in `requirements-dev.txt`).
- Config: `app/core/config.py` (pydantic-settings, reads `.env`, extra keys ignored). Required: `MONGO_URL`, `DATABASE_NAME`, `JWT_SECRET_KEY`, `RESEND_API_KEY`, `SES_FROM_EMAIL`.
- **Pushing to `main` deploys to production straight away** (`.github/workflows/deploy.yml`: SSH, `git reset --hard`, pip install, `scripts.create_indexes`, `scripts.migrate_blogs_html --apply`, pm2 reload).
- Redis is optional (`REDIS_URL` blank = cache no-op, in-memory rate limit, Mongo lock for schedulers).

## Layout
- `app/main.py`: app setup, middleware (security headers, body-size limit, CORS outermost, slowapi rate limit), router registration, startup schedulers (rankings, blog publish, quiz reminders), `/health`. `/docs` sits behind HTTP Basic auth in production.
- `app/routes/`: one router per area (prefix → file):
  - `/auth` auth.py: login/register/OTP/forgot-reset for student, organization, admin
  - `/students` student.py (largest): roster, dashboard, available quizzes, results, certificates, exports, schedules, profile, manual payment/receipt
  - `/organization` organization.py: org portal (dashboard, students CRUD, licences grant/revoke, quiz-schedules, results, rankings, certificates, reports export, profile)
  - `/quizzes` quizzes.py: create/update/assign/delete, image upload, results-visibility
  - `/quiz-attempts` quiz_attempts.py: start / progress / resume / submit (live attempt flow)
  - `/submissions` submissions.py, `/rankings` rankings.py
  - `/payments` payments.py: Airwallex checkout/verify/webhook, pricing, licence, history, invoices PDF, unpaid reminders
  - `/promotions` + `/admin/promotions` promotions.py: coupons, referrals, wallets, org referrals, audit
  - `/admin` admin.py (stats, orgs, quiz-progress), `/groups` groups.py (admin-only)
  - `/blogs`, `/sessions` (registration intakes), `/competition-dates`, `/email` (unsubscribe), `/chapter-videos`
- `app/services/`: business logic (route files call into these):
  - `quiz_schedule.py`: access windows. An org's window (`org_quiz_schedules`) or a solo student's booking (`student_quiz_schedules`) replaces the quiz's `access_opens/closes`; `enforce_quiz_access`, `org_assignment_access`. Times are stored as UTC ISO strings.
  - `scoring.py` (answer = option text, falls back to index), `ranking.py` + `ranking_scheduler.py` (debounced regen; ties broken by score desc, time_taken asc, submitted_at asc)
  - `results_visibility.py`: per-quiz release (hidden/released/scheduled) and audience (student/organization/both); admins always see results
  - `airwallex_service.py` (fixed $10 USD annual fee, school volume discounts; keeps cents internally), `promotions.py` (`build_quote`: base → volume discount → one promo → wallet), `referrals.py`, `org_referrals.py`, `invoices.py` (PDF via reportlab), `certificates.py`
  - `student_accounts.py` (create pending student, OTP, username/password generation, credentials xlsx), `student_credentials.py` (generated logins for students with no email, kept in `student_credentials` for the org roster)
  - `quiz_reminders.py` (email about 1h before start), `quiz_progress.py` (admin progress chart buckets), `blog_scheduler.py`, `email_prefs.py`, `sms_consent.py`
- `app/models/`: Pydantic request schemas (user, organization, quiz, quiz_attempt, payment, promotion, blog, ...). Name and password validators live in `models/user.py`.
- `app/core/`: `security.py` (JWT, bcrypt, dependencies), `schooling.py` (countries and levels), `email.py` (Resend), `storage.py` (S3/DO Spaces), `cache.py` (Redis with circuit breaker), `otp.py`, `html_sanitize.py` (nh3), `downloads.py`, `countries.py`
- `app/database/mongodb.py`: shared `db` (import `from app.database.mongodb import db`). `indexes.py`: `ensure_indexes()` runs at startup.
- `scripts/`: one-off admin/migration scripts (`python -m scripts.<name>`). `loadtest/`: locust. `deploy/`: nginx, systemd, VPS setup.

## Key conventions
- Auth: one JWT with a `role` claim (`student` | `organization` | `admin`). Dependencies in `app/core/security.py`: `get_current_student`, `get_current_org`, `get_current_admin`, `get_current_user`, `get_token_from_header_or_query` (for download links via `?token=`), `viewer_is_admin` (non-enforcing). Tokens with a `purpose` claim (signup/unsubscribe) are never accepted as logins.
- Students are stored in `users` with `student_type` = `solo` | `organization` (`organization_id`). Orgs live in `organizations`.
- Levels: `year_group` is stored like `"Grade 3 (Novas)"`; `extract_level` → `level` (Novas, Cadets, Voyagers, Quasars, Titans, Guardians, Sentinels, Legends). Quizzes target a `level` and are auto-assigned to students at that level. Keep `LEVEL_NAMES` in sync with the frontend.
- Supported schooling countries: USA/Canada (Grade 1–12), UK/Ireland/NZ (Year 1–13), Australia (Year 1–12); other world countries are allowed too.
- Main collections: users, quizzes, submissions, organizations, quiz_assignments, quiz_attempts, rankings, payments, invoices, coupons, coupon_redemptions, referrals, org_referrals, wallet_transactions, org_quiz_schedules, student_quiz_schedules, registration_sessions, student_credentials, groups, blogs, app_settings, quiz_reminders.
- Code style: async Motor calls, section dividers like `# ── Name ───`, long explanatory docstrings at the top of modules. Every startup task is wrapped so a failure is logged and never stops the app from booting.
