"""
Google Sheet -> SpeedExam Papers importer.

A registered sheet (collection `paper_sheets`) points at a Google Sheet that the
MathMakeSmart team keeps paper links in. Each tab lists papers with a Google
Drive PDF link; this service reads every tab, pulls each PDF, and creates (or
updates) a row in `db.papers` using the same on-disk storage as a manual upload
in routes/papers.py — so imported papers behave exactly like uploaded ones and
show on KeenBean through the existing /public/papers feed.

No Google API key is needed: the sheet is read link-shared as an .xlsx export,
and each PDF is fetched from its Drive "anyone with the link" URL.

Design notes
------------
* Heterogeneous tabs. The real sheet has one layout for Maths/Science/English
  (Subject, Year, Canva link, Status, PDF link), another for QuestX, another for
  End-of-Term (with section headers), another for NAPLAN. `_parse_tab` is column-
  name driven: it finds the header row, then reads whichever of
  Subject / Year / PDF-link columns exist, and carries the most recent section
  header as context. A row is imported only when it has a real Drive *file* link.
* Idempotent. Each imported paper stores `import_source` = {sheet, drive_id}. A
  re-sync updates the existing paper's metadata and re-points the PDF only when
  the Drive id changed, so running sync twice does not duplicate papers.
* Category is inferred per row from the tab name + row text (naplan/selective/oc/
  year-end/end-of-term), falling back to the sheet's default_category.
"""
import asyncio
import io
import re
from datetime import datetime, timezone
from typing import Optional

import httpx
import openpyxl
from bson import ObjectId

from app.core.config import settings
from app.database.mongodb import db
# Reuse the exact storage + validation the manual upload path uses.
from app.routes.papers import CATEGORIES, _read_pdf, _store, _path

SHEETS = db.paper_sheets          # registered source sheets
PAPERS = db.papers                # same collection routes/papers.py manages

MAX_PDF_BYTES = 60 * 1024 * 1024  # skip anything larger than 60 MB
HTTP_TIMEOUT = httpx.Timeout(60.0, connect=15.0)

# ── id / link extraction ────────────────────────────────────────────────────

def sheet_id_from(value: str) -> Optional[str]:
    """Accept a full Sheets URL or a bare id and return the spreadsheet id."""
    value = (value or "").strip()
    if not value:
        return None
    m = re.search(r"/spreadsheets/d/([a-zA-Z0-9-_]+)", value)
    if m:
        return m.group(1)
    if re.fullmatch(r"[a-zA-Z0-9-_]{20,}", value):
        return value
    return None


def drive_file_id(url: str) -> Optional[str]:
    """Return the Drive FILE id from a share link, or None for folders/other."""
    url = (url or "").strip()
    if not url:
        return None
    # https://drive.google.com/file/d/<ID>/view...
    m = re.search(r"/file/d/([a-zA-Z0-9-_]+)", url)
    if m:
        return m.group(1)
    # https://drive.google.com/open?id=<ID>  or  ...uc?id=<ID>
    m = re.search(r"[?&]id=([a-zA-Z0-9-_]+)", url)
    if m:
        return m.group(1)
    return None  # folders (/drive/folders/..) and Docs links are not single PDFs


# ── sheet reading ───────────────────────────────────────────────────────────

async def fetch_workbook(sheet_id: str) -> dict:
    """Download the whole spreadsheet as .xlsx and return {tab_name: [rows]}."""
    url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=xlsx"
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=True) as c:
        r = await c.get(url)
    if r.status_code != 200 or not r.content[:2] == b"PK":
        raise ValueError(
            "Could not read that sheet. Make sure it is shared so that "
            "'Anyone with the link' can view it."
        )
    wb = openpyxl.load_workbook(io.BytesIO(r.content), read_only=True, data_only=True)
    out: dict = {}
    for ws in wb.worksheets:
        rows = []
        for row in ws.iter_rows(values_only=True):
            rows.append(["" if v is None else str(v).strip() for v in row])
        out[ws.title] = rows
    wb.close()
    return out


# ── classification ──────────────────────────────────────────────────────────

_CATS = [
    ("end-of-term", re.compile(r"end[\s-]*of[\s-]*term", re.I)),
    ("year-end", re.compile(r"year[\s-]*end|end[\s-]*of[\s-]*year", re.I)),
    ("naplan", re.compile(r"naplan", re.I)),
    ("selective", re.compile(r"selective", re.I)),
    ("oc", re.compile(r"\boc\b|opportunity\s+class", re.I)),
]


def classify_category(*texts: str, default: str = "other") -> str:
    blob = " ".join(t for t in texts if t)
    for cat, rx in _CATS:
        if rx.search(blob):
            return cat
    return default if default in CATEGORIES else "other"


def norm_subject(s: str) -> Optional[str]:
    s = (s or "").strip()
    if not s:
        return None
    low = s.lower()
    if low in ("math", "maths", "mathematics"):
        return "Maths"
    # Keep multi-word subjects (e.g. "English Writing", "Language Conventions")
    return s[:60]


def parse_year(*texts: str) -> Optional[int]:
    for t in texts:
        m = re.search(r"\b(?:year|grade|yr)\s*([0-9]{1,2})\b", t or "", re.I)
        if m:
            n = int(m.group(1))
            if 1 <= n <= 13:
                return n
    return None


def parse_term(*texts: str) -> Optional[int]:
    for t in texts:
        m = re.search(r"\bterm\s*([1-4])\b", t or "", re.I)
        if m:
            return int(m.group(1))
    return None


# ── tab parsing ─────────────────────────────────────────────────────────────

_PDF_COL = re.compile(r"pdf|formatted file|drive", re.I)
_SUBJECT_COL = re.compile(r"subject|paper name", re.I)
_YEAR_COL = re.compile(r"\byear\b|grade", re.I)


def _parse_tab(tab: str, rows: list, default_category: str) -> list:
    """Yield normalized paper dicts for every data row that has a Drive PDF."""
    items = []
    header = None
    col = {}
    section = ""  # most recent single-cell "section header" row (e.g. "Science ... Term 4")
    for raw in rows:
        cells = list(raw)
        nonempty = [c for c in cells if c]
        # A header row is one that names a PDF/Drive column.
        if any(_PDF_COL.search(c) for c in cells):
            header = cells
            col = {}
            for i, name in enumerate(cells):
                if _PDF_COL.search(name) and "pdf" not in col:
                    col["pdf"] = i
                if _SUBJECT_COL.search(name) and "subject" not in col:
                    col["subject"] = i
                if _YEAR_COL.search(name) and "year" not in col:
                    col["year"] = i
            continue
        if header is None:
            # Before the header: a lone cell is a section title we carry down.
            if len(nonempty) == 1:
                section = nonempty[0]
            continue
        if not nonempty:
            continue
        if len(nonempty) == 1:
            section = nonempty[0]  # sub-section header between data blocks
            continue
        # Data row.
        pdf_raw = cells[col["pdf"]] if "pdf" in col and col["pdf"] < len(cells) else ""
        fid = drive_file_id(pdf_raw)
        if not fid:
            # Try any cell that looks like a Drive file link.
            for c in cells:
                fid = drive_file_id(c)
                if fid:
                    break
        if not fid:
            continue
        subject_raw = cells[col["subject"]] if "subject" in col and col["subject"] < len(cells) else ""
        year_raw = cells[col["year"]] if "year" in col and col["year"] < len(cells) else ""
        subject = norm_subject(subject_raw) or norm_subject(section)
        year = parse_year(year_raw, subject_raw, section, tab)
        term = parse_term(section, tab, subject_raw)
        category = classify_category(tab, section, subject_raw, default=default_category)
        label = CATEGORIES.get(category, category)
        bits = [label]
        if year:
            bits.append(f"Year {year}")
        if subject:
            bits.append(subject)
        if term:
            bits.append(f"Term {term}")
        title = " ".join(bits) or (subject_raw or tab)
        items.append({
            "drive_id": fid,
            "title": title[:200],
            "category": category,
            "year": year,
            "subject": subject,
            "term": term,
            "note": f"Imported from “{tab}”.",
        })
    return items


def parse_workbook(workbook: dict, default_category: str) -> list:
    items = []
    seen = set()
    for tab, rows in workbook.items():
        for it in _parse_tab(tab, rows, default_category):
            if it["drive_id"] in seen:
                continue
            seen.add(it["drive_id"])
            items.append(it)
    return items


# ── Drive download ──────────────────────────────────────────────────────────

async def download_drive_pdf(client: httpx.AsyncClient, file_id: str) -> bytes:
    """Fetch a Drive 'anyone with link' PDF, handling the virus-scan confirm page."""
    r = await client.get(
        "https://drive.google.com/uc", params={"export": "download", "id": file_id}
    )
    if r.content[:4] == b"%PDF":
        return r.content
    ctype = r.headers.get("content-type", "")
    if "text/html" in ctype:
        # Large files show a confirm page; the usercontent host with confirm=t serves the bytes.
        r2 = await client.get(
            "https://drive.usercontent.google.com/download",
            params={"id": file_id, "export": "download", "confirm": "t"},
        )
        if r2.content[:4] == b"%PDF":
            return r2.content
        m = re.search(r'name="confirm"\s+value="([^"]+)"', r.text) or re.search(r"confirm=([0-9A-Za-z_-]+)", r.text)
        if m:
            r3 = await client.get(
                "https://drive.usercontent.google.com/download",
                params={"id": file_id, "export": "download", "confirm": m.group(1)},
            )
            if r3.content[:4] == b"%PDF":
                return r3.content
    raise ValueError(
        "could not download the PDF — the Drive file may be restricted "
        "(set it to 'Anyone with the link') or is not a PDF"
    )


# ── import ──────────────────────────────────────────────────────────────────

async def import_sheet(sheet: dict, admin_id: Optional[str] = None, dry_run: bool = False) -> dict:
    """Read a registered sheet and create/update papers. Returns a summary."""
    sid = sheet["sheet_id"]
    default_category = sheet.get("default_category") or "other"
    preview_pages = int(sheet.get("preview_pages") or 3)
    price = sheet.get("default_price")
    currency = (sheet.get("currency") or "AUD").upper()[:3]
    status = sheet.get("paper_status") or "published"

    workbook = await fetch_workbook(sid)
    parsed = parse_workbook(workbook, default_category)

    summary = {"found": len(parsed), "created": 0, "updated": 0, "skipped": 0,
               "errors": [], "items": []}
    if dry_run:
        summary["items"] = parsed
        return summary

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=True) as client:
        for it in parsed:
            try:
                existing = await PAPERS.find_one({
                    "import_source.sheet": ObjectId(sheet["_id"]),
                    "import_source.drive_id": it["drive_id"],
                })
                now = datetime.now(timezone.utc)
                base = {
                    "title": it["title"], "category": it["category"], "year": it["year"],
                    "subject": it["subject"], "term": it["term"], "note": it["note"],
                    "price": price, "currency": currency, "preview_pages": preview_pages,
                    "status": status, "updated_at": now,
                    "import_source": {"sheet": ObjectId(sheet["_id"]), "drive_id": it["drive_id"]},
                }
                if existing:
                    # Metadata-only refresh; the PDF is already stored under its id.
                    await PAPERS.update_one({"_id": existing["_id"]}, {"$set": base})
                    summary["updated"] += 1
                    continue
                data = await download_drive_pdf(client, it["drive_id"])
                if len(data) > MAX_PDF_BYTES:
                    summary["skipped"] += 1
                    summary["errors"].append(f"{it['title']}: PDF too large")
                    continue
                pages = await asyncio.to_thread(_read_pdf, data)
                paper_id = ObjectId()
                await _store(str(paper_id), data, preview_pages)
                doc = {
                    "_id": paper_id, **base, "pages": pages,
                    "file_name": f"{it['title'][:80]}.pdf", "file_size": len(data),
                    "created_at": now, "created_by": admin_id, "created_by_name": "Sheet import",
                }
                await PAPERS.insert_one(doc)
                summary["created"] += 1
            except Exception as e:  # noqa: BLE001 — one bad row must not stop the sync
                summary["skipped"] += 1
                summary["errors"].append(f"{it.get('title','(row)')}: {e}")

    await SHEETS.update_one(
        {"_id": ObjectId(sheet["_id"])},
        {"$set": {"last_synced_at": datetime.now(timezone.utc), "last_summary": {
            k: summary[k] for k in ("found", "created", "updated", "skipped")
        }}},
    )
    return summary
