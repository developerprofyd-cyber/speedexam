"""
Organization quiz scheduling overlay.

An organization can set its own access window for a quiz the admin assigned to
its students (stored in `org_quiz_schedules`). For that org's students, this
window replaces the quiz's own `access_opens` / `access_closes`.
"""

from app.database.mongodb import db


async def org_windows_for_org(organization_id: str) -> dict[str, dict]:
    """{ quiz_id: {"access_opens": ..., "access_closes": ...} } for one org."""
    out: dict[str, dict] = {}
    async for s in db.org_quiz_schedules.find({"organization_id": organization_id}):
        out[s["quiz_id"]] = {
            "access_opens": s.get("opens_at"),
            "access_closes": s.get("closes_at"),
        }
    return out


async def org_window(quiz_id, organization_id: str | None) -> dict | None:
    if not organization_id:
        return None
    s = await db.org_quiz_schedules.find_one(
        {"organization_id": organization_id, "quiz_id": str(quiz_id)}
    )
    if not s:
        return None
    return {"access_opens": s.get("opens_at"), "access_closes": s.get("closes_at")}


def overlay_window(quiz: dict, window: dict | None) -> dict:
    """Return a copy of `quiz` with the org window applied (no-op if window is None)."""
    if not window:
        return quiz
    q = {**quiz}
    q["access_opens"] = window.get("access_opens")
    q["access_closes"] = window.get("access_closes")
    q["org_scheduled"] = True
    return q


# ── Solo student self-scheduling ─────────────────────────────────────────────
# A solo student can choose their own start time for a quiz that's been assigned
# to them (stored in `student_quiz_schedules`). For that student only, the chosen
# window replaces the quiz's own `access_opens` / `access_closes`.


async def student_windows_for_student(student_id: str) -> dict[str, dict]:
    """{ quiz_id: {"access_opens": ..., "access_closes": ...} } for one solo student."""
    out: dict[str, dict] = {}
    async for s in db.student_quiz_schedules.find({"student_id": student_id}):
        out[s["quiz_id"]] = {
            "access_opens": s.get("opens_at"),
            "access_closes": s.get("closes_at"),
        }
    return out


async def student_window(quiz_id, student_id: str | None) -> dict | None:
    if not student_id:
        return None
    s = await db.student_quiz_schedules.find_one(
        {"student_id": student_id, "quiz_id": str(quiz_id)}
    )
    if not s:
        return None
    return {"access_opens": s.get("opens_at"), "access_closes": s.get("closes_at")}


def overlay_student_window(quiz: dict, window: dict | None) -> dict:
    """Return a copy of `quiz` with the solo student's chosen window applied."""
    if not window:
        return quiz
    q = {**quiz}
    q["access_opens"] = window.get("access_opens")
    q["access_closes"] = window.get("access_closes")
    q["student_scheduled"] = True
    return q
