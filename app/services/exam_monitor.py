"""
Exam monitor helpers (admin "Exam Monitor" screen).

An attempt is shown to the admin with one of four live statuses, derived from
the `quiz_attempts` document rather than stored, so it can never go stale:

  taking      in_progress and active within DROPPED_AFTER
  finished    submitted
  dropped     in_progress but silent for longer than DROPPED_AFTER
              (closed the tab / lost connection without submitting)
  terminated  ended by an admin (status == "terminated")

Besides the attempt itself the monitor needs two things the attempt flow did
not record before: where the student is connecting from (IP, platform,
browser — captured at start/resume) and a log of tab-leave / tab-return
events (`attempt_activity` collection, written by the student's browser).
"""

import re
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import Request

# No autosave for this long while in_progress → the student has dropped.
DROPPED_AFTER = timedelta(minutes=5)

ACTIVITY_EVENTS = ("left", "returned")

STATUS_TAKING = "taking"
STATUS_FINISHED = "finished"
STATUS_DROPPED = "dropped"
STATUS_TERMINATED = "terminated"
ALL_STATUSES = (STATUS_TAKING, STATUS_FINISHED, STATUS_DROPPED, STATUS_TERMINATED)


# ── Time ──────────────────────────────────────────────────────────────────────

def now_utc() -> datetime:
    """Naive UTC, matching how quiz_attempts stores its datetimes."""
    return datetime.utcnow()


def iso(value) -> Optional[str]:
    """Naive-UTC datetime → ISO string with a trailing Z (None passes through)."""
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value.isoformat() + "Z"
    return value


def range_start(range_key: str) -> Optional[datetime]:
    """The Today / Last 7 days / Last 30 days filter → earliest started_at."""
    now = now_utc()
    if range_key == "today":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if range_key == "7d":
        return now - timedelta(days=7)
    if range_key == "30d":
        return now - timedelta(days=30)
    return None  # "all"


# ── Client info ───────────────────────────────────────────────────────────────

def client_ip(request: Request) -> Optional[str]:
    """Real client IP: first X-Forwarded-For hop (nginx), else the socket peer."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        first = forwarded.split(",")[0].strip()
        if first:
            return first
    real = request.headers.get("x-real-ip")
    if real:
        return real.strip()
    return request.client.host if request.client else None


_BROWSERS = (
    ("Edge", re.compile(r"Edg(?:e|A|iOS)?/([\d.]+)")),
    ("Opera", re.compile(r"OPR/([\d.]+)")),
    ("Chrome", re.compile(r"(?:Chrome|CriOS)/([\d.]+)")),
    ("Firefox", re.compile(r"(?:Firefox|FxiOS)/([\d.]+)")),
    ("Safari", re.compile(r"Version/([\d.]+).*Safari/")),
)


def parse_user_agent(ua: Optional[str]) -> dict:
    """Tiny UA parser → {"platform": "Windows NT 10.0", "browser": "Chrome", "browser_version": "156.0.0.0"}."""
    ua = ua or ""
    platform = None
    match = re.search(r"\(([^)]*)\)", ua)
    if match:
        platform = match.group(1).split(";")[0].strip() or None
        if platform in ("Linux", "X11") and "Android" in match.group(1):
            platform = "Android"
        if platform in ("iPhone", "iPad"):
            platform = "iOS"
    browser = version = None
    for name, pattern in _BROWSERS:
        found = pattern.search(ua)
        if found:
            browser, version = name, found.group(1)
            break
    return {"platform": platform, "browser": browser, "browser_version": version}


def capture_client_info(request: Request) -> dict:
    """What gets stored on the attempt (and shown on the monitor card)."""
    ua = request.headers.get("user-agent", "")
    info = parse_user_agent(ua)
    info["ip_address"] = client_ip(request)
    info["user_agent"] = ua[:500]
    return info


def client_label(attempt: dict) -> Optional[str]:
    """'Chrome (151.0.0.0) on Android' — the line under 'Exam Started'."""
    browser = attempt.get("browser")
    if not browser and not attempt.get("platform"):
        return None
    text = browser or ""
    if browser and attempt.get("browser_version"):
        text += f" ({attempt['browser_version']})"
    if attempt.get("platform"):
        text += f" on {attempt['platform']}" if text else attempt["platform"]
    return text


# ── Status ────────────────────────────────────────────────────────────────────

def attempt_status(attempt: dict, now: Optional[datetime] = None) -> str:
    raw = attempt.get("status")
    if raw == "submitted":
        return STATUS_FINISHED
    if raw == "terminated":
        return STATUS_TERMINATED
    last = attempt.get("last_activity_at") or attempt.get("started_at")
    if isinstance(last, datetime) and (now or now_utc()) - last > DROPPED_AFTER:
        return STATUS_DROPPED
    return STATUS_TAKING


def count_answered(attempt: dict) -> int:
    seen = set()
    for a in attempt.get("answers") or []:
        if a.get("selected_option") not in (None, ""):
            seen.add(a.get("question_id"))
    return len(seen)
