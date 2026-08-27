from datetime import datetime, timezone
from pathlib import PurePath
from uuid import uuid4

from bson import ObjectId
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile

from app.core.security import get_current_admin, try_get_admin
from app.core.storage import upload_blog_image
from app.database.mongodb import db
from app.models.blog import BlogCreate, BlogUpdate

router = APIRouter(prefix="/blogs", tags=["Blogs"])
MAX_IMAGE_SIZE = 10 * 1024 * 1024
ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}


def _bearer_token(request: Request) -> str | None:
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        return None
    return auth_header.split(" ", 1)[1]


def _serialize(blog: dict) -> dict:
    blog["_id"] = str(blog["_id"])
    if isinstance(blog.get("created_at"), datetime):
        blog["created_at"] = blog["created_at"].isoformat()
    if isinstance(blog.get("updated_at"), datetime):
        blog["updated_at"] = blog["updated_at"].isoformat()
    return blog


@router.post("/", status_code=201)
async def create_blog(
    title: str = Form(...),
    slug: str = Form(...),
    content: str = Form(...),
    excerpt: str | None = Form(None),
    author: str | None = Form(None),
    author_detail: str | None = Form(None),
    country: str | None = Form(None),
    tags: list[str] = Form([]),
    keywords: list[str] = Form([]),
    status: str = Form("draft"),
    cover_image: UploadFile | None = File(None),
    admin: dict = Depends(get_current_admin),
):
    blog = BlogCreate(
        title=title,
        slug=slug,
        content=content,
        excerpt=excerpt,
        author=author,
        author_detail=author_detail,
        country=country,
        tags=tags,
        keywords=keywords,
        status=status,
    )
    existing = await db.blogs.find_one({"slug": blog.slug})
    if existing:
        raise HTTPException(
            status_code=400,
            detail="A blog post with this slug already exists",
        )

    blog_data = blog.model_dump()
    if cover_image:
        image_url = await _store_blog_image(cover_image, None)
        blog_data["cover_image"] = image_url
    now = datetime.now(timezone.utc)
    blog_data["created_at"] = now
    blog_data["updated_at"] = now

    result = await db.blogs.insert_one(blog_data)
    return {
        "message": "Blog post created successfully",
        "blog_id": str(result.inserted_id),
    }


async def _store_blog_image(image: UploadFile, blog_id: str | None) -> str:
    if image.content_type not in ALLOWED_IMAGE_TYPES:
        raise HTTPException(
            status_code=400,
            detail="Only JPEG, PNG, GIF, and WebP images are allowed",
        )

    content = await image.read(MAX_IMAGE_SIZE + 1)
    if len(content) > MAX_IMAGE_SIZE:
        raise HTTPException(status_code=413, detail="Image must be 10 MB or smaller")

    prefix = f"blogs/{blog_id}" if blog_id else "blogs"
    extension = PurePath(image.filename or "image").suffix.lower() or ".bin"
    object_key = f"{prefix}/{uuid4().hex}{extension}"
    try:
        return upload_blog_image(content, object_key, image.content_type)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Could not upload image") from exc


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


@router.get("/")
async def get_blogs(
    tag: str | None = Query(None),
    limit: int = Query(10, ge=1, le=100),
    skip: int = Query(0, ge=0),
):
    query: dict = {"status": "published"}
    if tag:
        query["tags"] = tag.strip().lower()

    blogs = []
    cursor = db.blogs.find(query).sort("created_at", -1).skip(skip).limit(limit)
    async for blog in cursor:
        blogs.append(_serialize(blog))

    total = await db.blogs.count_documents(query)
    return {"total": total, "skip": skip, "limit": limit, "items": blogs}


@router.get("/admin")
async def get_blogs_admin(
    status: str | None = Query(None),
    limit: int = Query(20, ge=1, le=100),
    skip: int = Query(0, ge=0),
    admin: dict = Depends(get_current_admin),
):
    query: dict = {}
    if status:
        query["status"] = status

    blogs = []
    cursor = db.blogs.find(query).sort("created_at", -1).skip(skip).limit(limit)
    async for blog in cursor:
        blogs.append(_serialize(blog))

    total = await db.blogs.count_documents(query)
    return {"total": total, "skip": skip, "limit": limit, "items": blogs}


@router.get("/{id_or_slug}")
async def get_blog(id_or_slug: str, request: Request):
    blog = None
    if ObjectId.is_valid(id_or_slug):
        blog = await db.blogs.find_one({"_id": ObjectId(id_or_slug)})

    if not blog:
        blog = await db.blogs.find_one({"slug": id_or_slug})

    if not blog:
        raise HTTPException(status_code=404, detail="Blog post not found")

    if blog.get("status") == "draft":
        is_admin = await try_get_admin(_bearer_token(request))
        if not is_admin:
            raise HTTPException(status_code=404, detail="Blog post not found")

    return _serialize(blog)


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

    update_data = {
        k: v for k, v in blog.model_dump(exclude_unset=True).items() if v is not None
    }

    if not update_data:
        return {"message": "No changes provided"}

    if "slug" in update_data:
        slug_check = await db.blogs.find_one(
            {"slug": update_data["slug"], "_id": {"$ne": ObjectId(blog_id)}}
        )
        if slug_check:
            raise HTTPException(
                status_code=400,
                detail="A blog post with this slug already exists",
            )

    update_data["updated_at"] = datetime.now(timezone.utc)

    await db.blogs.update_one({"_id": ObjectId(blog_id)}, {"$set": update_data})

    return {"message": "Blog post updated successfully"}


@router.delete("/{blog_id}")
async def delete_blog(blog_id: str, admin: dict = Depends(get_current_admin)):
    if not ObjectId.is_valid(blog_id):
        raise HTTPException(status_code=400, detail="Invalid Blog ID format")

    existing = await db.blogs.find_one({"_id": ObjectId(blog_id)})
    if not existing:
        raise HTTPException(status_code=404, detail="Blog post not found")

    await db.blogs.delete_one({"_id": ObjectId(blog_id)})

    return {"message": "Blog post deleted successfully"}
