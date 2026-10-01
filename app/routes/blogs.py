import asyncio
import html as html_lib
import ipaddress
import re
import socket
from datetime import datetime, timezone
from pathlib import PurePath
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request as UrlRequest, build_opener
from uuid import uuid4

from bson import ObjectId
from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel

from app.core.cache import cache_delete_prefix, cache_get_json, cache_set_json
from app.core.html_sanitize import sanitize_html as _sanitize_html, strip_tags
from app.core.security import get_current_admin, try_get_admin
from app.core.storage import upload_blog_image
from app.database.mongodb import db
from app.models.blog import BlogCreate, BlogUpdate

router = APIRouter(prefix="/blogs", tags=["Blogs"])
MAX_IMAGE_SIZE = 10 * 1024 * 1024
ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}


# ─── HTML sanitisation ───────────────────────────────────────────────────────
# The allowlist + sanitiser live in app.core.html_sanitize (nh3 with a stdlib
# fallback). `_sanitize_html` is imported at the top of this module.


def _plain_text(html: str) -> str:
    text = html_lib.unescape(strip_tags(html or ""))
    return re.sub(r"\s+", " ", text).strip()


def _derive(content_html: str) -> dict:
    plain = _plain_text(content_html)
    words = len(plain.split()) if plain else 0
    return {
        "plain_text": plain,
        "word_count": words,
        "reading_time_minutes": max(1, round(words / 200)) if words else 1,
    }


def _snippet(plain: str, length: int = 200) -> str:
    if not plain:
        return ""
    if len(plain) <= length:
        return plain
    cut = plain[:length].rsplit(" ", 1)[0]
    return f"{cut}…"


# ─── Serialisers ─────────────────────────────────────────────────────────────

def _bearer_token(request: Request) -> str | None:
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        return None
    return auth_header.split(" ", 1)[1]


def _iso(value) -> str | None:
    if not isinstance(value, datetime):
        return value
    # Motor returns naive datetimes (no tz_aware client), but everything is
    # stored in UTC, so a missing tzinfo means UTC, not "unspecified".
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    # Microsecond precision makes Google's sitemap parser reject <lastmod> as
    # an "Invalid date" (it expects W3C-DTF, not 6 fractional digits).
    return value.replace(microsecond=0).isoformat()


def _base_fields(blog: dict) -> dict:
    return {
        "_id": str(blog["_id"]),
        "title": blog.get("title"),
        "slug": blog.get("slug"),
        "cover_image": blog.get("cover_image"),
        "cover_image_alt": blog.get("cover_image_alt"),
        "author": blog.get("author"),
        "author_detail": blog.get("author_detail"),
        "country": blog.get("country"),
        "tags": blog.get("tags", []),
        "keywords": blog.get("keywords", []),
        "status": blog.get("status", "draft"),
        "content_format": blog.get("content_format", "html"),
        "word_count": blog.get("word_count", 0),
        "reading_time_minutes": blog.get("reading_time_minutes", 1),
        "scheduled_for": _iso(blog.get("scheduled_for")),
        "published_at": _iso(blog.get("published_at")),
        "created_at": _iso(blog.get("created_at")),
        "updated_at": _iso(blog.get("updated_at")),
    }


def _admin_view(blog: dict) -> dict:
    """Full record — for the editor and admin list."""
    return {
        **_base_fields(blog),
        "content": blog.get("content", ""),
        "excerpt": blog.get("excerpt"),
        "seo": blog.get("seo") or {},
        "plain_text": blog.get("plain_text", ""),
    }


def _public_view(blog: dict) -> dict:
    """A single published post for site visitors. `excerpt` never leaves the server."""
    seo = blog.get("seo") or {}
    return {
        **_base_fields(blog),
        "content": blog.get("content", ""),
        "seo": {
            "meta_title": seo.get("meta_title"),
            "meta_description": seo.get("meta_description"),
            "canonical_url": seo.get("canonical_url"),
            "og_image": seo.get("og_image"),
            "og_image_alt": seo.get("og_image_alt"),
            "schema_markup": seo.get("schema_markup"),
            "noindex": bool(seo.get("noindex", False)),
        },
    }


def _list_view(blog: dict, *, admin: bool = False) -> dict:
    """Card-sized record — no full HTML body."""
    out = {
        **_base_fields(blog),
        "snippet": _snippet(blog.get("plain_text", "")),
    }
    if admin:
        out["excerpt"] = blog.get("excerpt")
    return out


# ─── Image upload ────────────────────────────────────────────────────────────

async def _store_blog_image(image: UploadFile, folder_id: str | None) -> str:
    if image.content_type not in ALLOWED_IMAGE_TYPES:
        raise HTTPException(
            status_code=400,
            detail="Only JPEG, PNG, GIF, and WebP images are allowed",
        )

    content = await image.read(MAX_IMAGE_SIZE + 1)
    if len(content) > MAX_IMAGE_SIZE:
        raise HTTPException(status_code=413, detail="Image must be 10 MB or smaller")

    prefix = f"blogs/{folder_id}" if folder_id else "blogs"
    extension = PurePath(image.filename or "image").suffix.lower() or ".bin"
    object_key = f"{prefix}/{uuid4().hex}{extension}"
    try:
        return upload_blog_image(content, object_key, image.content_type)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Could not upload image") from exc


@router.post("/upload-image")
async def upload_inline_image(
    image: UploadFile = File(...),
    admin: dict = Depends(get_current_admin),
):
    """Upload an image for use inside post content or as a social image."""
    url = await _store_blog_image(image, None)
    return {"url": url}


_EXT_BY_TYPE = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp",
}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("That URL redirects elsewhere — use the image's direct address")


def _download_image_sync(url: str) -> tuple[bytes, str]:
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Provide a valid http(s) image URL")

    # SSRF guard: refuse private / loopback / link-local / reserved targets
    try:
        infos = socket.getaddrinfo(parsed.hostname, None)
    except socket.gaierror:
        raise ValueError("Could not resolve that host")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if any([ip.is_private, ip.is_loopback, ip.is_link_local, ip.is_reserved, ip.is_multicast]):
            raise ValueError("That URL points to a disallowed address")

    req = UrlRequest(url, headers={"User-Agent": "QuestX/1.0 (+blog image fetch)"})
    # Redirects are refused: the address check above only covers the first
    # hop, and a redirect to e.g. 169.254.169.254 would skip it.
    opener = build_opener(_NoRedirect)
    with opener.open(req, timeout=10) as resp:  # noqa: S310 - scheme + host already validated
        ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype not in ALLOWED_IMAGE_TYPES:
            raise ValueError(f"URL is not a supported image ({ctype or 'unknown type'})")
        data = resp.read(MAX_IMAGE_SIZE + 1)
    if len(data) > MAX_IMAGE_SIZE:
        raise ValueError("Image must be 10 MB or smaller")
    if not data:
        raise ValueError("Downloaded file was empty")
    return data, ctype


class FetchImageBody(BaseModel):
    url: str


@router.post("/fetch-image")
async def fetch_image_from_url(body: FetchImageBody, admin: dict = Depends(get_current_admin)):
    """Download a remote image and re-host it on our own storage."""
    try:
        data, ctype = await asyncio.to_thread(_download_image_sync, body.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # network / timeout / bad response
        raise HTTPException(status_code=502, detail="Could not download that image") from exc

    key = f"blogs/{uuid4().hex}{_EXT_BY_TYPE.get(ctype, '.bin')}"
    try:
        url = upload_blog_image(data, key, ctype)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Could not store the image") from exc
    return {"url": url}


@router.post("/{blog_id}/image")
async def upload_blog_cover_image(
    blog_id: str,
    image: UploadFile = File(...),
    admin: dict = Depends(get_current_admin),
):
    if not ObjectId.is_valid(blog_id):
        raise HTTPException(status_code=400, detail="Invalid Blog ID format")
    existing = await db.blogs.find_one({"_id": ObjectId(blog_id)})
    if not existing:
        raise HTTPException(status_code=404, detail="Blog post not found")

    image_url = await _store_blog_image(image, blog_id)
    await db.blogs.update_one(
        {"_id": ObjectId(blog_id)},
        {"$set": {"cover_image": image_url, "updated_at": datetime.now(timezone.utc)}},
    )
    return {"message": "Blog image uploaded successfully", "cover_image": image_url}


# ─── CRUD ────────────────────────────────────────────────────────────────────

def _status_value(status) -> str:
    return status.value if hasattr(status, "value") else status


@router.post("/", status_code=201)
async def create_blog(blog: BlogCreate, admin: dict = Depends(get_current_admin)):
    if await db.blogs.find_one({"slug": blog.slug}):
        raise HTTPException(status_code=400, detail="A blog post with this slug already exists")

    data = blog.model_dump()
    data["status"] = _status_value(data["status"])
    data["content"] = _sanitize_html(data["content"])
    data.update(_derive(data["content"]))

    now = datetime.now(timezone.utc)
    data["created_at"] = now
    data["updated_at"] = now
    data["published_at"] = now if data["status"] == "published" else None
    if data["status"] != "scheduled":
        data["scheduled_for"] = None

    result = await db.blogs.insert_one(data)
    await cache_delete_prefix("blog:")
    return {"message": "Blog post created successfully", "blog_id": str(result.inserted_id)}


@router.get("/")
async def get_blogs(
    tag: str | None = Query(None),
    search: str | None = Query(None),
    limit: int = Query(9, ge=1, le=100),
    skip: int = Query(0, ge=0),
):
    cache_key = f"blog:list:{tag or ''}:{(search or '').strip().lower()}:{skip}:{limit}"
    cached = await cache_get_json(cache_key)
    if cached is not None:
        return cached

    query: dict = {"status": "published"}
    if tag:
        query["tags"] = tag.strip().lower()
    if search and search.strip():
        rx = {"$regex": re.escape(search.strip()), "$options": "i"}
        query["$or"] = [{"title": rx}, {"plain_text": rx}, {"tags": rx}]

    total = await db.blogs.count_documents(query)
    cursor = (
        db.blogs.find(query, {"content": 0})
        .sort("published_at", -1)
        .skip(skip)
        .limit(limit)
    )
    items = [_list_view(b) async for b in cursor]
    result = {"total": total, "skip": skip, "limit": limit, "items": items}
    await cache_set_json(cache_key, result, ttl=120)
    return result


@router.get("/admin")
async def get_blogs_admin(
    status: str | None = Query(None),
    search: str | None = Query(None),
    limit: int = Query(20, ge=1, le=100),
    skip: int = Query(0, ge=0),
    admin: dict = Depends(get_current_admin),
):
    query: dict = {}
    if status:
        query["status"] = status
    if search and search.strip():
        rx = {"$regex": re.escape(search.strip()), "$options": "i"}
        query["$or"] = [{"title": rx}, {"slug": rx}]

    total = await db.blogs.count_documents(query)
    cursor = (
        db.blogs.find(query, {"content": 0})
        .sort("updated_at", -1)
        .skip(skip)
        .limit(limit)
    )
    items = [_list_view(b, admin=True) async for b in cursor]
    return {"total": total, "skip": skip, "limit": limit, "items": items}


@router.get("/sitemap")
async def blog_sitemap():
    """Published slugs + timestamps for the frontend's sitemap.xml."""
    cached = await cache_get_json("blog:sitemap")
    if cached is not None:
        return cached

    cursor = db.blogs.find(
        {"status": "published", "seo.noindex": {"$ne": True}},
        {"slug": 1, "updated_at": 1, "published_at": 1},
    ).sort("published_at", -1)
    result = [
        {
            "slug": b["slug"],
            "updated_at": _iso(b.get("updated_at")),
            "published_at": _iso(b.get("published_at")),
        }
        async for b in cursor
    ]
    await cache_set_json("blog:sitemap", result, ttl=300)
    return result


@router.get("/{id_or_slug}")
async def get_blog(id_or_slug: str, request: Request):
    is_admin = await try_get_admin(_bearer_token(request))

    # Only published posts are cached (admins always get a fresh copy).
    cache_key = f"blog:post:{id_or_slug}"
    if not is_admin:
        cached = await cache_get_json(cache_key)
        if cached is not None:
            return cached

    blog = None
    if ObjectId.is_valid(id_or_slug):
        blog = await db.blogs.find_one({"_id": ObjectId(id_or_slug)})
    if not blog:
        blog = await db.blogs.find_one({"slug": id_or_slug})
    if not blog:
        raise HTTPException(status_code=404, detail="Blog post not found")

    if blog.get("status") != "published" and not is_admin:
        raise HTTPException(status_code=404, detail="Blog post not found")

    if is_admin:
        return _admin_view(blog)

    view = _public_view(blog)
    await cache_set_json(cache_key, view, ttl=300)
    return view


@router.put("/{blog_id}")
async def update_blog(
    blog_id: str,
    blog: BlogUpdate,
    admin: dict = Depends(get_current_admin),
):
    if not ObjectId.is_valid(blog_id):
        raise HTTPException(status_code=400, detail="Invalid Blog ID format")

    existing = await db.blogs.find_one({"_id": ObjectId(blog_id)})
    if not existing:
        raise HTTPException(status_code=404, detail="Blog post not found")

    sent = blog.model_dump(exclude_unset=True)
    # Fields where an explicit null is a real value (clearing the field)
    NULLABLE = {"cover_image", "scheduled_for", "seo", "excerpt"}
    update_data = {k: v for k, v in sent.items() if v is not None or k in NULLABLE}
    if not update_data:
        return {"message": "No changes provided"}

    if "slug" in update_data:
        clash = await db.blogs.find_one(
            {"slug": update_data["slug"], "_id": {"$ne": ObjectId(blog_id)}}
        )
        if clash:
            raise HTTPException(status_code=400, detail="A blog post with this slug already exists")

    if "content" in update_data:
        update_data["content"] = _sanitize_html(update_data["content"])
        update_data.update(_derive(update_data["content"]))

    if "status" in update_data:
        new_status = _status_value(update_data["status"])
        update_data["status"] = new_status
        if new_status == "published":
            if not existing.get("published_at"):
                update_data["published_at"] = datetime.now(timezone.utc)
            update_data["scheduled_for"] = None
        elif new_status == "draft":
            update_data["scheduled_for"] = None
        elif new_status == "scheduled" and not update_data.get("scheduled_for"):
            raise HTTPException(
                status_code=400,
                detail="scheduled_for is required when scheduling a post",
            )

    update_data["updated_at"] = datetime.now(timezone.utc)
    await db.blogs.update_one({"_id": ObjectId(blog_id)}, {"$set": update_data})
    await cache_delete_prefix("blog:")
    return {"message": "Blog post updated successfully"}


@router.delete("/{blog_id}")
async def delete_blog(blog_id: str, admin: dict = Depends(get_current_admin)):
    if not ObjectId.is_valid(blog_id):
        raise HTTPException(status_code=400, detail="Invalid Blog ID format")
    result = await db.blogs.delete_one({"_id": ObjectId(blog_id)})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Blog post not found")
    await cache_delete_prefix("blog:")
    return {"message": "Blog post deleted successfully"}
