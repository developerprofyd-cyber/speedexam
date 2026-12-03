"""
Admin "Statistics" and "Export Data" screens.

Every report is built once by `build()` as {title, columns, rows, note} and then either
returned as JSON (Statistics screens) or rendered as an Excel / CSV download (Export Data).

  GET /admin/reports/overview                  average % overall and per exam
  GET /admin/reports/exports                   the export list (and which exports need an exam)
  GET /admin/reports/statistics/{report}       items | candidate | exam | merit | overall | history
  GET /admin/reports/export?type=&format=      a file; see EXPORTS

Definitions used in the numbers:
  * Percentage / score are the ones stored on each submission when it was made.
  * Pass rate counts submissions at or above PASS_PERCENT.
  * CQ (Challenge Quotient) of a question = the share of candidates who were given it and did
    NOT answer it correctly (wrong or skipped), from 0 (everyone got it) to 1 (nobody did).
"""

import csv
import io
import re
from datetime import datetime, timedelta
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from openpyxl import Workbook

from app.core.downloads import content_disposition
from app.core.security import get_current_admin
from app.database.mongodb import db
from app.services.exam_builder import candidate_questions
from app.services.scoring import _one_answer_per_question, _was_answered, is_correct_answer

router = APIRouter(prefix="/admin/reports", tags=["Admin Reports"], dependencies=[Depends(get_current_admin)])

PASS_PERCENT = 50
MAX_ROWS = 20000

# key → (label, needs an exam, available)
EXPORTS: dict[str, tuple[str, bool, Optional[str]]] = {
    "groups": ("Export all the groups", False, None),
    "candidates": ("Export the candidates", False, None),
    "sections": ("Export all the sections", False, None),
    "directions": ("Export all the directions", False, None),
    "questions": ("Export the questions", False, None),
    "history": ("Export the exam history (Results)", False, None),
    "history_by_date": ("Export the exam history (Date wise Results)", False, None),
    "merit": ("Export the exam meritlist", True, None),
    "candidate_stats": ("Export candidate wise average score (Candidate Statistics)", False, None),
    "section_performance": ("Export candidate wise section performance report for an exam", True, None),
    "question_performance": ("Export candidate wise question performance report for an exam", True, None),
    "cq": ("Export question wise CQ (Challenge Quotient) for an exam", True, None),
    "due": ("Export due candidates list for an exam", True, None),
    "essay": ("Export essay type question", False, "Essay questions can't be used in exams yet."),
    "question_feedback": ("Export question feedback", False, "Candidates can't send question feedback yet."),
    "security": ("Export exam security issues", False, None),
    "ratings": ("Export exam ratings & feedback", False, "Exam ratings are not collected yet."),
}

STATS = {"items": "cq", "candidate": "candidate_stats", "exam": "exam_stats", "merit": "merit", "overall": "overall", "history": "history"}


# ── Small helpers ─────────────────────────────────────────────────────────────

def _bad(msg: str, code: int = 400):
    return HTTPException(status_code=code, detail=msg)


def plain(html: Optional[str], limit: int = 200) -> str:
    text = re.sub(r"<[^>]*>", " ", html or "")
    text = re.sub(r"&nbsp;", " ", text)
    text = re.sub(r"&amp;", "&", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit] + ("…" if len(text) > limit else "")


def _day(value: Optional[str], end: bool = False) -> Optional[datetime]:
    if not value:
        return None
    try:
        d = datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        raise _bad("Use dates like 2026-11-30")
    return d + timedelta(days=1) if end else d


def _fmt_dt(value) -> str:
    return value.strftime("%Y-%m-%d %H:%M") if isinstance(value, datetime) else (str(value or ""))


def _secs(s) -> str:
    if s is None:
        return ""
    return f"{int(s) // 3600:02d}:{(int(s) % 3600) // 60:02d}:{int(s) % 60:02d}"


def _avg(values: list) -> Optional[float]:
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values), 2) if values else None


async def _quiz(exam_id: Optional[str]) -> dict:
    if not exam_id or not ObjectId.is_valid(exam_id):
        raise _bad("Choose an exam for this report")
    quiz = await db.quizzes.find_one({"_id": ObjectId(exam_id)})
    if not quiz:
        raise _bad("Exam not found", 404)
    return quiz


async def _group_names() -> dict[str, list[str]]:
    """student_id → group names."""
    out: dict[str, list[str]] = {}
    async for g in db.groups.find({}, {"name": 1, "student_ids": 1}):
        for sid in g.get("student_ids", []):
            out.setdefault(sid, []).append(g.get("name", ""))
    return out


async def _group_members(group_id: Optional[str]) -> Optional[set[str]]:
    if not group_id:
        return None
    if not ObjectId.is_valid(group_id):
        raise _bad("Unknown group")
    g = await db.groups.find_one({"_id": ObjectId(group_id)}, {"student_ids": 1})
    if not g:
        raise _bad("Unknown group")
    return set(g.get("student_ids", []))


async def _submissions(exam_id: Optional[str], date_from: Optional[str], date_to: Optional[str], group_id: Optional[str] = None) -> list[dict]:
    q: dict = {}
    if exam_id:
        q["quiz_id"] = exam_id
    start, end = _day(date_from), _day(date_to, end=True)
    if start or end:
        q["submitted_at"] = {**({"$gte": start} if start else {}), **({"$lt": end} if end else {})}
    members = await _group_members(group_id)
    if members is not None:
        q["student_id"] = {"$in": list(members)}
    return await db.submissions.find(q).sort("submitted_at", -1).to_list(MAX_ROWS)


def _total_marks(quiz: dict, student_id: str) -> float:
    return sum((x.get("marks", 1) or 0) for x in candidate_questions(quiz, student_id))


def _report(title: str, columns: list[str], rows: list[list], note: Optional[str] = None) -> dict:
    return {"title": title, "columns": columns, "rows": rows, "note": note}


# ── Question analysis (Item statistics, CQ, performance) ──────────────────────

def _analyse(quiz: dict, subs: list[dict]) -> list[dict]:
    """Per question of one exam: how many were given it, got it right / wrong / skipped."""
    stats: dict[str, dict] = {}
    for q in quiz.get("questions") or []:
        stats[q["id"]] = {"q": q, "attempts": 0, "correct": 0, "wrong": 0, "skipped": 0}
    for s in subs:
        by_q = _one_answer_per_question(s.get("answers") or [])
        for q in candidate_questions(quiz, s["student_id"]):
            row = stats.get(q["id"])
            if row is None:
                continue
            row["attempts"] += 1
            answer = by_q.get(q["id"])
            if not _was_answered(answer):
                row["skipped"] += 1
            elif is_correct_answer(answer, q):
                row["correct"] += 1
            else:
                row["wrong"] += 1
    return list(stats.values())


async def _items(exam_id: Optional[str], section_id: Optional[str], date_from, date_to) -> dict:
    quizzes = [await _quiz(exam_id)] if exam_id else await db.quizzes.find({}).to_list(500)
    section_name: Optional[str] = None
    if section_id:
        if not ObjectId.is_valid(section_id):
            raise _bad("Unknown section")
        sec = await db.bank_sections.find_one({"_id": ObjectId(section_id)}, {"name": 1})
        if not sec:
            raise _bad("Unknown section")
        section_name = sec.get("name")
    rows: list[list] = []
    for quiz in quizzes:
        subs = await _submissions(str(quiz["_id"]), date_from, date_to)
        for st in _analyse(quiz, subs):
            q = st["q"]
            if section_id and q.get("bank_section_id") != section_id:
                continue
            n = st["attempts"]
            cq = round((st["wrong"] + st["skipped"]) / n, 2) if n else None
            rows.append([
                q["id"][-6:], plain(q.get("text"), 120) or "(image question)", q.get("section") or "", quiz.get("title"),
                n, st["correct"], st["wrong"], st["skipped"], cq if cq is not None else "",
            ])
    note = "CQ = share of candidates given the question who did not answer it correctly (0 = everyone right, 1 = nobody)."
    return _report("Item Statistics" + (f" · {section_name}" if section_name else ""), ["QID", "Question", "Section", "Exam", "Attempts", "Correct", "Wrong", "Skipped", "CQ"], rows, note)


# ── Individual reports ────────────────────────────────────────────────────────

async def _history(exam_id, date_from, date_to, group_id=None) -> dict:
    quiz = await _quiz(exam_id)
    groups = await _group_names()
    subs = await _submissions(exam_id, date_from, date_to, group_id)
    rows = [[
        s.get("student_name") or "", ", ".join(groups.get(s["student_id"], [])), _fmt_dt(s.get("submitted_at")),
        s.get("score"), _total_marks(quiz, s["student_id"]), s.get("percentage"), _secs(s.get("time_taken")), s.get("warnings", 0) or 0,
    ] for s in subs]
    return _report(f"Exam History · {quiz.get('title')}", ["Candidate", "Groups", "Submitted", "Score", "Total marks", "Percentage", "Time taken", "Warnings"], rows)


async def _history_by_date(exam_id, date_from, date_to, group_id=None) -> dict:
    groups = await _group_names()
    subs = await _submissions(exam_id, date_from, date_to, group_id)
    rows = [[
        _fmt_dt(s.get("submitted_at"))[:10], s.get("quiz_title") or "", s.get("student_name") or "",
        ", ".join(groups.get(s["student_id"], [])), s.get("score"), s.get("percentage"), _secs(s.get("time_taken")),
    ] for s in subs]
    return _report("Exam History (Date wise)", ["Date", "Exam", "Candidate", "Groups", "Score", "Percentage", "Time taken"], rows)


async def _merit(exam_id, date_from, date_to, group_id=None) -> dict:
    quiz = await _quiz(exam_id)
    groups = await _group_names()
    subs = await _submissions(exam_id, date_from, date_to, group_id)
    subs.sort(key=lambda s: (-(s.get("score") or 0), s.get("time_taken") if s.get("time_taken") is not None else 10**9, s.get("submitted_at") or datetime.min))
    rows = [[
        i, s.get("student_name") or "", ", ".join(groups.get(s["student_id"], [])), s.get("score"),
        _total_marks(quiz, s["student_id"]), s.get("percentage"), _secs(s.get("time_taken")),
    ] for i, s in enumerate(subs, start=1)]
    return _report(f"Merit List · {quiz.get('title')}", ["Rank", "Candidate", "Groups", "Score", "Total marks", "Percentage", "Time taken"], rows, "Ranked by score, then time taken, then earlier submission.")


async def _candidate_stats(group_id, date_from, date_to) -> dict:
    members = await _group_members(group_id)
    groups = await _group_names()
    subs = await _submissions(None, date_from, date_to, group_id)
    per: dict[str, list[float]] = {}
    for s in subs:
        per.setdefault(s["student_id"], []).append(s.get("percentage") or 0)
    q: dict = {"role": "student"}
    if members is not None:
        q["student_id"] = {"$in": list(members)}
    rows = []
    async for u in db.users.find(q, {"name": 1, "email": 1, "username": 1, "student_id": 1, "level": 1}).limit(MAX_ROWS):
        p = per.get(u.get("student_id"), [])
        rows.append([u.get("name") or "", u.get("email") or u.get("username") or "", ", ".join(groups.get(u.get("student_id"), [])) or (u.get("level") or ""), len(p), _avg(p) if p else ""])
    rows.sort(key=lambda r: (-(r[3]), r[0].lower()))
    return _report("Candidate Statistics", ["Candidate", "Email / username", "Group / level", "Exams taken", "Average score %"], rows)


async def _exam_stats(exam_id, date_from, date_to) -> dict:
    quiz = await _quiz(exam_id)
    subs = await _submissions(exam_id, date_from, date_to)
    if not subs:
        return _report(f"Exam Statistics · {quiz.get('title')}", ["Metric", "Value"], [["Candidates attempted", 0]], "No one has submitted this exam yet.")
    pct = [s.get("percentage") or 0 for s in subs]
    scores = [s.get("score") or 0 for s in subs]
    answered = [sum(1 for a in (s.get("answers") or []) if _was_answered(a)) for s in subs]
    totals = [_total_marks(quiz, s["student_id"]) for s in subs]
    terminated = await db.quiz_attempts.count_documents({"quiz_id": exam_id, "status": "terminated"})
    rows = [
        ["Candidates attempted", len(subs)],
        ["Average marks", f"{_avg(scores)} / {_avg(totals)}"],
        ["Highest marks", max(scores)],
        ["Lowest marks", min(scores)],
        ["Average percentage", f"{_avg(pct)}%"],
        ["Pass rate (≥ %d%%)" % PASS_PERCENT, f"{round(100 * sum(1 for p in pct if p >= PASS_PERCENT) / len(pct), 1)}%"],
        ["Average time", _secs(_avg([s.get("time_taken") for s in subs]))],
        ["Average questions answered", _avg(answered)],
        ["Terminated attempts", terminated],
    ]
    return _report(f"Exam Statistics · {quiz.get('title')}", ["Metric", "Value"], rows)


async def _overall(date_from, date_to) -> dict:
    rows = []
    async for quiz in db.quizzes.find({}, {"title": 1}).sort("_id", -1).limit(500):
        subs = await _submissions(str(quiz["_id"]), date_from, date_to)
        pct = [s.get("percentage") or 0 for s in subs]
        rows.append([
            quiz.get("title"), len(subs), _avg(pct) if pct else "", max(pct) if pct else "", min(pct) if pct else "",
            round(100 * sum(1 for p in pct if p >= PASS_PERCENT) / len(pct), 1) if pct else "",
        ])
    return _report("Overall Performance Report", ["Exam", "Attempts", "Average %", "Highest %", "Lowest %", f"Pass rate % (≥ {PASS_PERCENT}%)"], rows)


async def _section_performance(exam_id, date_from, date_to, group_id=None) -> dict:
    quiz = await _quiz(exam_id)
    subs = await _submissions(exam_id, date_from, date_to, group_id)
    sections = sorted({q.get("section") or "No section" for q in quiz.get("questions") or []})
    rows = []
    for s in subs:
        by_q = _one_answer_per_question(s.get("answers") or [])
        tally = {name: [0, 0] for name in sections}
        for q in candidate_questions(quiz, s["student_id"]):
            t = tally[q.get("section") or "No section"]
            t[1] += 1
            if _was_answered(by_q.get(q["id"])) and is_correct_answer(by_q[q["id"]], q):
                t[0] += 1
        rows.append([s.get("student_name") or ""] + [f"{c}/{n}" if n else "" for c, n in (tally[x] for x in sections)] + [s.get("percentage")])
    return _report(f"Section Performance · {quiz.get('title')}", ["Candidate"] + sections + ["Overall %"], rows, "Each section shows correct / questions given.")


async def _question_performance(exam_id, date_from, date_to, group_id=None) -> dict:
    quiz = await _quiz(exam_id)
    subs = await _submissions(exam_id, date_from, date_to, group_id)
    qs = quiz.get("questions") or []
    rows = []
    for s in subs:
        by_q = _one_answer_per_question(s.get("answers") or [])
        given = {q["id"] for q in candidate_questions(quiz, s["student_id"])}
        cells = []
        for q in qs:
            if q["id"] not in given:
                cells.append("")
            elif not _was_answered(by_q.get(q["id"])):
                cells.append("skipped")
            else:
                cells.append("correct" if is_correct_answer(by_q[q["id"]], q) else "wrong")
        rows.append([s.get("student_name") or ""] + cells)
    return _report(f"Question Performance · {quiz.get('title')}", ["Candidate"] + [f"Q{i + 1}" for i in range(len(qs))], rows, "Blank = the candidate was not given that question.")


async def _due(exam_id) -> dict:
    quiz = await _quiz(exam_id)
    ids: set[str] = set()
    levels: list[str] = []
    async for a in db.quiz_assignments.find({"quiz_id": exam_id}):
        t, targets = a.get("target_type"), a.get("target_ids") or []
        if t == "individual":
            ids.update(targets)
        elif t == "group":
            async for g in db.groups.find({"_id": {"$in": [ObjectId(x) for x in targets if ObjectId.is_valid(x)]}}, {"student_ids": 1}):
                ids.update(g.get("student_ids", []))
        elif t == "level":
            levels.extend(targets)
    q: dict = {"role": "student", "$or": [{"student_id": {"$in": list(ids)}}] + ([{"level": {"$in": levels}}] if levels else [])}
    done = set(await db.submissions.distinct("student_id", {"quiz_id": exam_id}))
    groups = await _group_names()
    rows = []
    async for u in db.users.find(q, {"name": 1, "email": 1, "username": 1, "student_id": 1, "level": 1}).limit(MAX_ROWS):
        if u.get("student_id") in done:
            continue
        rows.append([u.get("name") or "", u.get("email") or "", u.get("username") or "", ", ".join(groups.get(u.get("student_id"), [])) or (u.get("level") or "")])
    return _report(f"Due Candidates · {quiz.get('title')}", ["Candidate", "Email", "Username", "Group / level"], rows, "Assigned candidates who have not submitted this exam.")


async def _security(exam_id, date_from, date_to) -> dict:
    q: dict = {"$or": [{"status": "terminated"}, {"warnings": {"$gt": 0}}]}
    if exam_id:
        q["quiz_id"] = exam_id
    start, end = _day(date_from), _day(date_to, end=True)
    if start or end:
        q["started_at"] = {**({"$gte": start} if start else {}), **({"$lt": end} if end else {})}
    titles = {str(z["_id"]): z.get("title") async for z in db.quizzes.find({}, {"title": 1})}
    names = {u["student_id"]: u.get("name") async for u in db.users.find({"role": "student"}, {"student_id": 1, "name": 1})}
    rows = []
    async for a in db.quiz_attempts.find(q).sort("started_at", -1).limit(MAX_ROWS):
        left = await db.attempt_activity.count_documents({"attempt_id": str(a["_id"]), "event": "left"})
        rows.append([
            titles.get(a.get("quiz_id"), ""), names.get(a.get("student_id"), ""), a.get("status"), a.get("warnings", 0) or 0, left,
            a.get("ip_address") or "", " ".join(x for x in [a.get("browser"), a.get("platform")] if x), _fmt_dt(a.get("started_at")), a.get("terminated_reason") or "",
        ])
    return _report("Exam Security Issues", ["Exam", "Candidate", "Attempt status", "Warnings", "Times left exam", "IP address", "Browser", "Started", "Terminated because"], rows)


# ── Setup data exports ────────────────────────────────────────────────────────

async def _groups_export() -> dict:
    rows = [[g.get("name"), len(g.get("student_ids", []))] async for g in db.groups.find({}).sort("name", 1)]
    return _report("Groups", ["Group", "Candidates"], rows)


async def _candidates_export() -> dict:
    groups = await _group_names()
    # Accounts only keep a password hash. The one readable copy the platform holds is the login it
    # generated for username-only candidates (student_credentials); it is cleared once they change it.
    saved = {
        c["student_id"]: ("Changed by candidate" if c.get("password_changed") else c.get("password") or "")
        async for c in db.student_credentials.find({}, {"student_id": 1, "password": 1, "password_changed": 1})
    }
    rows = []
    async for u in db.users.find({"role": "student"}).sort("name", 1).limit(MAX_ROWS):
        rows.append([
            u.get("name") or "", u.get("email") or "", u.get("username") or "", saved.get(u.get("student_id")) or "Not stored (candidate's own password)",
            u.get("phone") or u.get("phone_number") or "",
            ", ".join(groups.get(u.get("student_id"), [])), u.get("level") or "", u.get("year_group") or "", u.get("country") or "",
            u.get("school") or u.get("organization_name") or "", "inactive" if u.get("status") == "suspended" else "active",
        ])
    return _report(
        "Candidates", ["Name", "Email", "Username", "Password", "Phone", "Groups", "Level", "Year group", "Country", "School", "Status"], rows,
        "Passwords are stored as one-way hashes and can't be read back. The Password column shows a password only where the system generated and kept one; otherwise use Send sign in details to give the candidate a new one.",
    )


async def _counts(field: str) -> dict[str, int]:
    return {r["_id"]: r["n"] async for r in db.bank_questions.aggregate([{"$group": {"_id": f"${field}", "n": {"$sum": 1}}}])}


async def _sections_export() -> dict:
    counts = await _counts("section_id")
    rows = [[s.get("name"), s.get("description") or "", s.get("timer_minutes") or "", counts.get(str(s["_id"]), 0)] async for s in db.bank_sections.find({}).sort("name", 1)]
    return _report("Sections", ["Section", "Description", "Timer (minutes)", "Questions"], rows)


async def _directions_export() -> dict:
    counts = await _counts("direction_id")
    rows = [[d.get("title"), plain(d.get("text"), 500), counts.get(str(d["_id"]), 0)] async for d in db.bank_directions.find({}).sort("title", 1)]
    return _report("Directions", ["Title", "Text", "Questions"], rows)


async def _questions_export() -> dict:
    sections = {str(s["_id"]): s.get("name") async for s in db.bank_sections.find({}, {"name": 1})}
    rows = []
    async for q in db.bank_questions.find({}).sort("_id", 1).limit(MAX_ROWS):
        opts = q.get("options") or []
        correct = " | ".join(str(opts[i]) for i in q.get("correct_options") or [] if isinstance(i, int) and i < len(opts))
        rows.append([
            str(q["_id"]), q.get("type"), plain(q.get("text"), 1000) or "(image question)", " | ".join(map(str, opts)), correct,
            q.get("marks", 1), q.get("negative_marks", 0), q.get("difficulty") or "", sections.get(q.get("section_id"), ""), q.get("status"),
        ])
    return _report("Questions", ["ID", "Type", "Question", "Options", "Correct answer", "Marks", "Negative marks", "Difficulty", "Section", "Status"], rows)


# ── Dispatcher ────────────────────────────────────────────────────────────────

async def build(kind: str, *, exam_id=None, section_id=None, group_id=None, date_from=None, date_to=None) -> dict:
    if kind == "groups":
        return await _groups_export()
    if kind == "candidates":
        return await _candidates_export()
    if kind == "sections":
        return await _sections_export()
    if kind == "directions":
        return await _directions_export()
    if kind == "questions":
        return await _questions_export()
    if kind == "history":
        return await _history(exam_id, date_from, date_to, group_id) if exam_id else await _history_by_date(None, date_from, date_to, group_id)
    if kind == "history_by_date":
        return await _history_by_date(exam_id, date_from, date_to, group_id)
    if kind == "merit":
        return await _merit(exam_id, date_from, date_to, group_id)
    if kind == "candidate_stats":
        return await _candidate_stats(group_id, date_from, date_to)
    if kind == "exam_stats":
        return await _exam_stats(exam_id, date_from, date_to)
    if kind == "overall":
        return await _overall(date_from, date_to)
    if kind == "section_performance":
        return await _section_performance(exam_id, date_from, date_to, group_id)
    if kind == "question_performance":
        return await _question_performance(exam_id, date_from, date_to, group_id)
    if kind == "cq":
        return await _items(exam_id, section_id, date_from, date_to)
    if kind == "due":
        return await _due(exam_id)
    if kind == "security":
        return await _security(exam_id, date_from, date_to)
    raise _bad("Unknown report")


# ── Routes ────────────────────────────────────────────────────────────────────

@router.get("/exports")
async def export_list():
    return [{"key": k, "label": label, "needs_exam": needs, "available": note is None, "note": note} for k, (label, needs, note) in EXPORTS.items()]


@router.get("/candidate-activity")
async def candidate_activity(limit: int = Query(100, ge=1, le=500)):
    """Latest exam activity: started, finished, left / returned to the exam window."""
    titles = {str(z["_id"]): z.get("title") async for z in db.quizzes.find({}, {"title": 1})}
    names = {u["student_id"]: u.get("name") async for u in db.users.find({"role": "student"}, {"student_id": 1, "name": 1})}
    events: list[dict] = []
    async for a in db.quiz_attempts.find({}).sort("started_at", -1).limit(limit):
        device = " ".join(x for x in [a.get("platform"), a.get("browser")] if x)
        events.append({"who": names.get(a.get("student_id"), ""), "what": "Exam started", "exam": titles.get(a.get("quiz_id"), ""), "at": a.get("started_at"), "ip": a.get("ip_address") or "", "device": device})
        if a.get("status") == "terminated":
            events.append({"who": names.get(a.get("student_id"), ""), "what": "Exam terminated", "exam": titles.get(a.get("quiz_id"), ""), "at": a.get("terminated_at"), "ip": a.get("ip_address") or "", "device": device})
    async for s in db.submissions.find({}).sort("submitted_at", -1).limit(limit):
        events.append({"who": s.get("student_name") or "", "what": "Exam finished", "exam": s.get("quiz_title") or "", "at": s.get("submitted_at"), "ip": "", "device": ""})
    async for e in db.attempt_activity.find({}).sort("at", -1).limit(limit):
        events.append({"who": e.get("student_name") or "", "what": "Left the exam window" if e.get("event") == "left" else "Returned to the exam", "exam": titles.get(e.get("quiz_id"), ""), "at": e.get("at"), "ip": "", "device": ""})
    events = [e for e in events if isinstance(e["at"], datetime)]
    events.sort(key=lambda e: e["at"], reverse=True)
    return [{**e, "at": e["at"].isoformat() + "Z"} for e in events[:limit]]


def _as_dt(value) -> Optional[datetime]:
    """A stored date as a naive UTC datetime (some collections keep datetimes, others ISO strings)."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value
        from datetime import timezone

        return value.astimezone(timezone.utc).replace(tzinfo=None)
    if isinstance(value, str) and value:
        try:
            d = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if d.tzinfo is not None:
            from datetime import timezone

            d = d.astimezone(timezone.utc).replace(tzinfo=None)
        return d
    return None


@router.get("/dashboard")
async def dashboard():
    """Everything the admin Dashboard shows, in one call."""
    from app.services.announcements import state_of

    now = datetime.utcnow()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    since_30d = now - timedelta(days=30)

    # Counts
    notices = [d async for d in db.announcements.find({}, {"status": 1, "visible_from": 1, "visible_until": 1}).limit(2000)]
    counts = {
        "exams": await db.quizzes.count_documents({}),
        "notifications": sum(1 for d in notices if state_of(d) == "live"),
        "groups": await db.groups.count_documents({}),
        "candidates": await db.users.count_documents({"role": "student"}),
        "sections": await db.bank_sections.count_documents({}),
        "questions": await db.bank_questions.count_documents({}),
    }

    latest = await db.quizzes.find({}, {"title": 1, "created_at": 1}).sort("_id", -1).limit(1).to_list(1)
    latest_exam = {"name": latest[0].get("title"), "created_at": (_as_dt(latest[0].get("created_at")) or now).isoformat() + "Z"} if latest else None

    # Exams taken: attempts started per hour (24) and per day (30)
    hours, days = [0] * 24, [0] * 30
    hour_now = now.replace(minute=0, second=0, microsecond=0)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    async for a in db.quiz_attempts.find({"started_at": {"$gte": since_30d}}, {"started_at": 1}).limit(MAX_ROWS):
        t = _as_dt(a.get("started_at"))
        if not t:
            continue
        d = 29 - (today - t.replace(hour=0, minute=0, second=0, microsecond=0)).days
        if 0 <= d < 30:
            days[d] += 1
        h = 23 - int((hour_now - t.replace(minute=0, second=0, microsecond=0)).total_seconds() // 3600)
        if 0 <= h < 24:
            hours[h] += 1

    # Indicators next to the title
    from app.services.quiz_schedule import parse_utc

    upcoming = 0
    async for z in db.quizzes.find({"access_opens": {"$nin": [None, ""]}}, {"access_opens": 1}).limit(5000):
        opens = parse_utc(z.get("access_opens"))
        if opens and opens > now:
            upcoming += 1
    indicators = {
        "upcoming_exams": upcoming,
        "feedback": await db.exam_feedback.count_documents({"at": {"$gte": since_30d}}),
        "security_warnings": await db.quiz_attempts.count_documents({"started_at": {"$gte": since_30d}, "warnings": {"$gt": 0}}),
        "terminated": await db.quiz_attempts.count_documents({"status": "terminated", "started_at": {"$gte": since_30d}}),
    }
    taking = await db.quiz_attempts.count_documents({"status": "in_progress", "last_activity_at": {"$gte": now - timedelta(minutes=5)}})

    # Sales: paid payments per month for the last 6 months
    months: list[dict] = []
    for i in range(5, -1, -1):
        y, m = now.year, now.month - i
        while m <= 0:
            m += 12
            y -= 1
        months.append({"key": f"{y}-{m:02d}", "label": datetime(y, m, 1).strftime("%b-%Y"), "orders": 0, "revenue": 0.0})
    by_key = {m["key"]: m for m in months}
    all_orders, all_revenue = 0, 0.0
    async for p in db.payments.find({"status": "paid"}, {"amount": 1, "amount_total": 1, "created_at": 1, "paid_at": 1}).limit(MAX_ROWS):
        amount = float(p.get("amount") or p.get("amount_total") or 0)
        all_orders += 1
        all_revenue += amount
        t = _as_dt(p.get("paid_at") or p.get("created_at"))
        bucket = by_key.get(t.strftime("%Y-%m")) if t else None
        if bucket:
            bucket["orders"] += 1
            bucket["revenue"] = round(bucket["revenue"] + amount, 2)
    this = months[-1]

    prefs = (await db.admin_settings.find_one({"_id": "preferences"}) or {}).get("values") or {}
    emails_today = 0
    agg = await db.sent_messages.aggregate([{"$match": {"channel": "email", "at": {"$gte": today}}}, {"$group": {"_id": None, "n": {"$sum": "$sent"}}}]).to_list(1)
    if agg:
        emails_today = agg[0]["n"]

    return {
        "counts": counts,
        "latest_exam": latest_exam,
        "chart": {"hours": hours, "days": days},
        "indicators": indicators,
        "taking_now": taking,
        "activity": await candidate_activity(limit=6),
        "usage": {
            "attempts_this_month": await db.submissions.count_documents({"submitted_at": {"$gte": month_start}}),
            "attempts_total": await db.submissions.count_documents({}),
            "emails_today": emails_today,
            "email_limit": 1000,
        },
        "sales": {"months": months, "this_month": {"orders": this["orders"], "revenue": this["revenue"]}, "all_time": {"orders": all_orders, "revenue": round(all_revenue, 2)}},
        "branding": {"name": prefs.get("Organization name") or None, "logo_url": prefs.get("Logo URL") or None},
    }


@router.get("/overview")
async def overview(date_from: Optional[str] = None, date_to: Optional[str] = None):
    report = await _overall(date_from, date_to)
    rows = report["rows"]
    all_pct = [r[2] for r in rows if r[2] != "" for _ in range(r[1])]
    return {
        "average_percentage": _avg(all_pct),
        "submissions": sum(r[1] for r in rows),
        "exams": [{"name": r[0], "attempts": r[1], "average_percentage": r[2] if r[2] != "" else None} for r in rows if r[1]][:10],
    }


@router.get("/statistics/{report}")
async def statistics(
    report: str,
    exam_id: Optional[str] = None,
    section_id: Optional[str] = None,
    group_id: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
):
    if report not in STATS:
        raise _bad("Unknown report", 404)
    return await build(STATS[report], exam_id=exam_id, section_id=section_id, group_id=group_id, date_from=date_from, date_to=date_to)


@router.get("/export")
async def export(
    type: str = Query(...),
    format: str = Query("xlsx", pattern="^(xlsx|csv)$"),
    exam_id: Optional[str] = None,
    group_id: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
):
    # The two Statistics reports that aren't in the Export Data list can still be downloaded.
    extra = {"exam_stats": ("Exam statistics", True, None), "overall": ("Overall performance", False, None)}
    meta = EXPORTS.get(type) or extra.get(type)
    if not meta:
        raise _bad("Unknown export")
    label, needs_exam, unavailable = meta
    if unavailable:
        raise _bad(unavailable)
    if needs_exam and not exam_id:
        raise _bad("Choose an exam for this export")
    report = await build(type, exam_id=exam_id, group_id=group_id, date_from=date_from, date_to=date_to)

    stamp = datetime.utcnow().strftime("%Y%m%d")
    base = f"{re.sub(r'[^A-Za-z0-9]+', '_', report['title']).strip('_')[:60]}_{stamp}"
    if format == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(report["columns"])
        w.writerows([[_safe(c) for c in r] for r in report["rows"]])
        return StreamingResponse(
            iter([("﻿" + buf.getvalue()).encode("utf-8")]),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": content_disposition(f"{base}.csv")},
        )
    wb = Workbook()
    ws = wb.active
    ws.title = "Report"[:31]
    ws.append(report["columns"])
    for r in report["rows"]:
        ws.append([_safe(c) for c in r])
    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    return StreamingResponse(
        out,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": content_disposition(f"{base}.xlsx")},
    )


def _safe(value):
    """Stops a cell from being read as a spreadsheet formula (names and question text come from users)."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value
