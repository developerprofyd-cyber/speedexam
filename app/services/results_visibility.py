"""
Per-quiz results visibility.

Admins decide when a quiz's results (scores, percentages, ranks, leaderboards)
become visible — and to which audience. Until then those surfaces are redacted
for everyone except an authenticated admin.

A quiz's results are visible to a given audience when BOTH hold:
  1. released — results_released is True, OR results_release_at <= now
  2. audience — results_audience is "both", or matches the viewer
     ("student" / "organization")

Legacy quizzes created before this feature have no policy fields — they are
treated as visible to everyone so existing data is not retroactively hidden.
"""

from datetime import datetime, timezone

Viewer = str  # "student" | "organization" | "admin"


def _parse_iso(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    try:
        text = str(value).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
        if dt.tzinfo:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    except (ValueError, TypeError):
        return None


def _released_now(quiz: dict) -> bool:
    if quiz.get("results_released"):
        return True
    release_at = _parse_iso(quiz.get("results_release_at"))
    return release_at is not None and datetime.utcnow() >= release_at


def results_visible(quiz: dict | None, viewer: Viewer = "student") -> bool:
    """True when a quiz's results may be shown to `viewer`."""
    if viewer == "admin":
        return True
    if not quiz:
        return True
    has_policy = any(
        k in quiz for k in ("results_released", "results_release_at", "results_audience")
    )
    if not has_policy:
        return True  # legacy quiz — no policy configured
    if not _released_now(quiz):
        return False
    audience = quiz.get("results_audience") or "both"
    if audience == "both":
        return True
    return audience == viewer


def results_meta(quiz: dict | None) -> dict:
    """
    Full visibility descriptor for the admin UI.
    """
    quiz = quiz or {}
    return {
        "results_released": bool(quiz.get("results_released")),
        "results_release_at": quiz.get("results_release_at"),
        "results_audience": quiz.get("results_audience") or "both",
        "visible_to_students": results_visible(quiz, "student"),
        "visible_to_organizations": results_visible(quiz, "organization"),
    }


def redact_result(row: dict, quiz: dict | None, viewer: Viewer = "student") -> dict:
    """
    Blank out score-bearing fields on a result row when the quiz's results are
    not visible to `viewer`. Mutates and returns `row`.
    """
    if results_visible(quiz, viewer):
        row.setdefault("results_pending", False)
        return row
    for field in ("score", "percentage", "rank", "correct_answers", "wrong_answers"):
        if field in row:
            row[field] = None
    row["results_pending"] = True
    row["results_release_at"] = quiz.get("results_release_at") if quiz else None
    return row
