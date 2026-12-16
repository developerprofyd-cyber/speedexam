"""
Papers: PDF worksheets and past papers stored in SpeedExam and shown on KeenBean.

Admin (`/admin/papers`):
  GET    /                      list (search with ?q=), newest first
  GET    /meta                  categories and subjects for the form
  POST   /                      upload: multipart form with `file` (PDF) and the paper's details
  PUT    /{id}                  edit details; send `file` too to replace the PDF
  DELETE /{id}
  GET    /{id}/file             download the full PDF (admin)
  POST   /{id}/download-link    a signed link to the full PDF that works for LINK_MINUTES

Public (`/public/papers`):
  GET    /                      published papers (details only, never the file)
  GET    /{id}/preview          the first `preview_pages` pages as a PDF
  GET    /{id}/file?t=...       the full PDF, only with a valid signed link

Files live on disk in settings.PAPERS_DIR as <id>.pdf and <id>.preview.pdf. The preview is a
separate file, so the locked pages never leave the server for people without a signed link.
"""
import asyncio
import base64
import hashlib
import hmac
import io
import os
import re
import time
from datetime import datetime, timezone
from typing import Literal, Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pypdf import PdfReader, PdfWriter

from app.core.config import settings
from app.core.security import get_current_admin
from app.database.mongodb import db

admin_router = APIRouter(prefix="/admin/papers", tags=["Admin Papers"], dependencies=[Depends(get_current_admin)])
public_router = APIRouter(prefix="/public/papers", tags=["Public papers"])

CATEGORIES = {
    "naplan": "NAPLAN",
    "selective": "Selective",
    "oc": "OC",
    "year-end": "Year End Exams",
    "end-of-term": "End of Term Papers",
    "other": "Other",
}
SUBJECTS = {
    "naplan": ["Numeracy", "Reading", "Language Conventions", "Writing"],
    "selective": ["Reading", "Mathematical Reasoning", "Thinking Skills", "Writing"],
    "oc": ["Reading", "Mathematical Reasoning", "Thinking Skills"],
    "year-end": ["Maths", "English", "Science"],
    "end-of-term": ["Maths", "English", "Science"],
    "other": [],
}
Category = Literal["naplan", "selective", "oc", "year-end", "end-of-term", "other"]
LINK_MINUTES = 15
MAX_PREVIEW_PAGES = 10


# ── Storage ───────────────────────────────────────────────────────────────────

def _dir() -> str:
    os.makedirs(settings.PAPERS_DIR, exist_ok=True)
    return settings.PAPERS_DIR


def _path(paper_id: str, preview: bool = False) -> str:
    return os.path.join(_dir(), f"{paper_id}{'.preview' if preview else ''}.pdf")


def _write(path: str, data: bytes) -> None:
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)   # atomic: a reader never sees half a file


def _read_pdf(data: bytes) -> int:
    """Check the upload is a readable PDF and return its page count."""
    if not data.startswith(b"%PDF"):
        raise HTTPException(status_code=400, detail="That file is not a PDF.")
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise HTTPException(status_code=400, detail="This PDF is password-protected. Upload a copy without a password.")
        n = len(reader.pages)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="This PDF could not be read. Try saving it again as a PDF.")
    if n == 0:
        raise HTTPException(status_code=400, detail="This PDF has no pages.")
    return n


def _make_preview(data: bytes, pages: int) -> bytes:
    reader, writer = PdfReader(io.BytesIO(data)), PdfWriter()
    for i in range(min(pages, len(reader.pages))):
        writer.add_page(reader.pages[i])
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


async def _store(paper_id: str, data: bytes, preview_pages: int) -> None:
    await asyncio.to_thread(_write, _path(paper_id), data)
    preview = await asyncio.to_thread(_make_preview, data, preview_pages)
    await asyncio.to_thread(_write, _path(paper_id, True), preview)


async def _upload_bytes(file: UploadFile) -> bytes:
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Choose a PDF file to upload.")
    return data


# ── Signed links ──────────────────────────────────────────────────────────────

def _sign(paper_id: str, expires: int) -> str:
    mac = hmac.new(settings.JWT_SECRET_KEY.encode(), f"paper:{paper_id}:{expires}".encode(), hashlib.sha256).digest()
    return f"{expires}.{base64.urlsafe_b64encode(mac[:18]).decode().rstrip('=')}"


def _check_link(paper_id: str, token: str) -> bool:
    try:
        expires = int(token.split(".", 1)[0])
    except (ValueError, AttributeError):
        return False
    return expires >= time.time() and hmac.compare_digest(_sign(paper_id, expires), token)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _oid(paper_id: str) -> ObjectId:
    if not ObjectId.is_valid(paper_id):
        raise HTTPException(status_code=404, detail="Paper not found")
    return ObjectId(paper_id)


async def _paper_or_404(paper_id: str, published_only: bool = False) -> dict:
    q: dict = {"_id": _oid(paper_id)}
    if published_only:
        q["status"] = "published"
    doc = await db.papers.find_one(q)
    if not doc:
        raise HTTPException(status_code=404, detail="Paper not found")
    return doc


def _iso(v) -> Optional[str]:
    return v.isoformat().replace("+00:00", "Z") if isinstance(v, datetime) else v


def _out(doc: dict, admin: bool = False) -> dict:
    row = {
        "id": str(doc["_id"]),
        "title": doc["title"],
        "category": doc["category"],
        "category_label": CATEGORIES.get(doc["category"], doc["category"]),
        "year": doc.get("year"),
        "subject": doc.get("subject"),
        "term": doc.get("term"),
        "note": doc.get("note"),
        "pages": doc.get("pages"),
        "preview_pages": doc.get("preview_pages"),
        "price": doc.get("price"),
        "currency": doc.get("currency") or "AUD",
        "updated_at": _iso(doc.get("updated_at")),
    }
    if admin:
        row.update({
            "status": doc.get("status", "published"),
            "file_name": doc.get("file_name"),
            "file_size": doc.get("file_size"),
            "created_at": _iso(doc.get("created_at")),
            "created_by": doc.get("created_by_name"),
        })
    return row


def _fields(title, category, year, subject, term, note, price, currency, preview_pages, status) -> dict:
    title = " ".join((title or "").split())
    if not title:
        raise HTTPException(status_code=400, detail="Enter the paper's title.")
    if len(title) > 200:
        raise HTTPException(status_code=400, detail="Keep the title under 200 characters.")
    if category not in CATEGORIES:
        raise HTTPException(status_code=400, detail="Choose a category.")
    if year is not None and not 1 <= year <= 13:
        raise HTTPException(status_code=400, detail="Year must be between 1 and 13.")
    if term is not None and not 1 <= term <= 4:
        raise HTTPException(status_code=400, detail="Term must be between 1 and 4.")
    if price is not None and not 0 <= price <= 10000:
        raise HTTPException(status_code=400, detail="Enter a price between 0 and 10,000.")
    if not 1 <= preview_pages <= MAX_PREVIEW_PAGES:
        raise HTTPException(status_code=400, detail=f"Preview pages must be between 1 and {MAX_PREVIEW_PAGES}.")
    if status not in ("published", "draft"):
        raise HTTPException(status_code=400, detail="Status must be published or draft.")
    return {
        "title": title,
        "category": category,
        "year": year,
        "subject": (subject or "").strip() or None,
        "term": term,
        "note": (note or "").strip()[:500] or None,
        "price": price,
        "currency": (currency or "AUD").strip().upper()[:3],
        "preview_pages": preview_pages,
        "status": status,
    }


def _opt_int(v: Optional[str]) -> Optional[int]:
    v = (v or "").strip()
    if not v:
        return None
    if not re.fullmatch(r"\d{1,4}", v):
        raise HTTPException(status_code=400, detail=f"“{v}” is not a whole number.")
    return int(v)


def _opt_float(v: Optional[str]) -> Optional[float]:
    v = (v or "").strip()
    if not v:
        return None
    try:
        return round(float(v), 2)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"“{v}” is not a price.")


# ── Admin ─────────────────────────────────────────────────────────────────────

@admin_router.get("/meta")
async def meta():
    return {
        "categories": [{"value": k, "label": v} for k, v in CATEGORIES.items()],
        "subjects": SUBJECTS,
        "max_preview_pages": MAX_PREVIEW_PAGES,
        "max_upload_mb": settings.MAX_UPLOAD_SIZE_MB,
    }


@admin_router.get("")
async def list_papers(q: Optional[str] = Query(None, max_length=100)):
    query: dict = {}
    if q and q.strip():
        query["title"] = {"$regex": re.escape(q.strip()), "$options": "i"}
    return [_out(d, admin=True) async for d in db.papers.find(query).sort("_id", -1).limit(2000)]


@admin_router.post("", status_code=201)
async def create_paper(
    file: UploadFile = File(...),
    title: str = Form(...),
    category: str = Form(...),
    year: Optional[str] = Form(None),
    subject: Optional[str] = Form(None),
    term: Optional[str] = Form(None),
    note: Optional[str] = Form(None),
    price: Optional[str] = Form(None),
    currency: Optional[str] = Form("AUD"),
    preview_pages: int = Form(3),
    status: str = Form("published"),
    admin: dict = Depends(get_current_admin),
):
    fields = _fields(title, category, _opt_int(year), subject, _opt_int(term), note, _opt_float(price), currency, preview_pages, status)
    data = await _upload_bytes(file)
    pages = await asyncio.to_thread(_read_pdf, data)
    now = datetime.now(timezone.utc)
    paper_id = ObjectId()
    await _store(str(paper_id), data, fields["preview_pages"])
    doc = {
        "_id": paper_id, **fields, "pages": pages,
        "file_name": (file.filename or "paper.pdf")[:200], "file_size": len(data),
        "created_at": now, "updated_at": now,
        "created_by": admin.get("user_id"),
    }
    uid = admin.get("user_id", "")
    if ObjectId.is_valid(uid):
        u = await db.users.find_one({"_id": ObjectId(uid)}, {"name": 1})
        doc["created_by_name"] = (u or {}).get("name")
    await db.papers.insert_one(doc)
    return _out(doc, admin=True)


@admin_router.put("/{paper_id}")
async def update_paper(
    paper_id: str,
    title: str = Form(...),
    category: str = Form(...),
    year: Optional[str] = Form(None),
    subject: Optional[str] = Form(None),
    term: Optional[str] = Form(None),
    note: Optional[str] = Form(None),
    price: Optional[str] = Form(None),
    currency: Optional[str] = Form("AUD"),
    preview_pages: int = Form(3),
    status: str = Form("published"),
    file: Optional[UploadFile] = File(None),
):
    doc = await _paper_or_404(paper_id)
    fields = _fields(title, category, _opt_int(year), subject, _opt_int(term), note, _opt_float(price), currency, preview_pages, status)
    update = {**fields, "updated_at": datetime.now(timezone.utc)}
    if file is not None and file.filename:
        data = await _upload_bytes(file)
        update["pages"] = await asyncio.to_thread(_read_pdf, data)
        update["file_name"], update["file_size"] = file.filename[:200], len(data)
        await _store(paper_id, data, fields["preview_pages"])
    elif fields["preview_pages"] != doc.get("preview_pages"):
        data = await asyncio.to_thread(lambda: open(_path(paper_id), "rb").read())
        preview = await asyncio.to_thread(_make_preview, data, fields["preview_pages"])
        await asyncio.to_thread(_write, _path(paper_id, True), preview)
    await db.papers.update_one({"_id": doc["_id"]}, {"$set": update})
    return _out({**doc, **update}, admin=True)


@admin_router.delete("/{paper_id}")
async def delete_paper(paper_id: str):
    doc = await _paper_or_404(paper_id)
    await db.papers.delete_one({"_id": doc["_id"]})
    for preview in (False, True):
        try:
            os.remove(_path(paper_id, preview))
        except FileNotFoundError:
            pass
    return {"message": "Paper deleted"}


@admin_router.get("/{paper_id}/file")
async def admin_file(paper_id: str):
    doc = await _paper_or_404(paper_id)
    return FileResponse(_path(paper_id), media_type="application/pdf", filename=doc.get("file_name") or f"{doc['title']}.pdf")


@admin_router.post("/{paper_id}/download-link")
async def download_link(paper_id: str):
    await _paper_or_404(paper_id)
    expires = int(time.time()) + LINK_MINUTES * 60
    return {"path": f"/public/papers/{paper_id}/file?t={_sign(paper_id, expires)}", "expires_in": LINK_MINUTES * 60}


# ── Public ────────────────────────────────────────────────────────────────────

@public_router.get("")
async def public_papers():
    return [_out(d) async for d in db.papers.find({"status": "published"}).sort("_id", -1).limit(5000)]


@public_router.get("/{paper_id}/preview")
async def public_preview(paper_id: str):
    await _paper_or_404(paper_id, published_only=True)
    return FileResponse(_path(paper_id, True), media_type="application/pdf",
                        headers={"Cache-Control": "public, max-age=300", "Content-Disposition": f'inline; filename="preview-{paper_id}.pdf"'})


@public_router.get("/{paper_id}/file")
async def public_file(paper_id: str, t: str = Query(..., max_length=200)):
    if not _check_link(paper_id, t):
        raise HTTPException(status_code=403, detail="This download link has expired. Open the paper again to get a new one.")
    doc = await _paper_or_404(paper_id, published_only=True)
    safe = re.sub(r"[^A-Za-z0-9 ._-]+", "", doc["title"]).strip() or "paper"
    return FileResponse(_path(paper_id), media_type="application/pdf", filename=f"{safe}.pdf",
                        headers={"Cache-Control": "private, no-store"})
