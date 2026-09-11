import json
import re
from datetime import datetime
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field, field_validator, model_validator


class BlogStatus(str, Enum):
    draft = "draft"
    scheduled = "scheduled"
    published = "published"


SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class SeoMeta(BaseModel):
    """
    Search / social metadata for a post. Every field is optional — the blog
    route fills blanks from the post itself (title, excerpt, cover_image, …).
    """
    meta_title: Optional[str] = Field(None, max_length=70)
    meta_description: Optional[str] = Field(None, max_length=320)
    canonical_url: Optional[str] = Field(None, max_length=500)
    og_image: Optional[str] = Field(None, max_length=500)
    og_image_alt: Optional[str] = Field(None, max_length=200)
    focus_keyword: Optional[str] = Field(None, max_length=100)
    # Raw JSON-LD, written by the admin. Rendered as-is (replacing the
    # auto-generated Article schema) on the public post page.
    schema_markup: Optional[str] = Field(None, max_length=10000)
    noindex: bool = False

    @field_validator("meta_title", "meta_description", "og_image_alt", "focus_keyword", "schema_markup")
    @classmethod
    def _strip(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        return v or None

    @field_validator("schema_markup")
    @classmethod
    def _validate_schema_markup(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        try:
            json.loads(v)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Structured data must be valid JSON: {exc.msg}") from exc
        return v


class BlogBase(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    slug: str = Field(..., min_length=1, max_length=200)
    # `content` is HTML produced by the rich-text editor. It is sanitised
    # server-side before it is stored.
    content: str = Field(..., min_length=1)
    content_format: str = Field("html", pattern="^(html)$")
    # Internal summary — used as the search-description fallback, never rendered
    # to site visitors.
    excerpt: Optional[str] = Field(None, max_length=500)
    cover_image: Optional[str] = None
    cover_image_alt: Optional[str] = Field(None, max_length=200)
    author: Optional[str] = Field(None, max_length=100)
    author_detail: Optional[str] = Field(None, max_length=300)
    country: Optional[str] = Field(None, max_length=100)
    tags: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    seo: SeoMeta = Field(default_factory=SeoMeta)
    status: BlogStatus = BlogStatus.draft
    # Required when status == "scheduled": when the post should auto-publish.
    scheduled_for: Optional[datetime] = None

    @model_validator(mode="after")
    def _check_schedule(self):
        if self.status == BlogStatus.scheduled and self.scheduled_for is None:
            raise ValueError("scheduled_for is required when status is 'scheduled'")
        return self

    @field_validator("slug")
    @classmethod
    def validate_slug(cls, v: str) -> str:
        v = v.strip().lower()
        if not SLUG_PATTERN.match(v):
            raise ValueError(
                "Slug must contain only lowercase letters, numbers and hyphens "
                "(e.g. 'my-first-blog-post')"
            )
        return v

    @field_validator("tags")
    @classmethod
    def normalize_tags(cls, v: list[str]) -> list[str]:
        return sorted({tag.strip().lower() for tag in v if tag.strip()})

    @field_validator("keywords")
    @classmethod
    def normalize_keywords(cls, v: list[str]) -> list[str]:
        return sorted({keyword.strip().lower() for keyword in v if keyword.strip()})

    @field_validator("author_detail")
    @classmethod
    def validate_author_detail(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and any(char in v for char in "\r\n"):
            raise ValueError("Author detail must be a single line")
        return v.strip() if v is not None else v

    @field_validator("cover_image_alt")
    @classmethod
    def normalize_cover_image_alt(cls, v: Optional[str]) -> Optional[str]:
        return v.strip() if v is not None else v


class BlogCreate(BlogBase):
    pass


class BlogUpdate(BaseModel):
    title: Optional[str] = Field(None, min_length=1, max_length=200)
    slug: Optional[str] = Field(None, min_length=1, max_length=200)
    content: Optional[str] = Field(None, min_length=1)
    content_format: Optional[str] = Field(None, pattern="^(html)$")
    excerpt: Optional[str] = Field(None, max_length=500)
    cover_image: Optional[str] = None
    cover_image_alt: Optional[str] = Field(None, max_length=200)
    author: Optional[str] = Field(None, max_length=100)
    author_detail: Optional[str] = Field(None, max_length=300)
    country: Optional[str] = Field(None, max_length=100)
    tags: Optional[list[str]] = None
    keywords: Optional[list[str]] = None
    seo: Optional[SeoMeta] = None
    status: Optional[BlogStatus] = None
    scheduled_for: Optional[datetime] = None

    @field_validator("slug")
    @classmethod
    def validate_slug(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        v = v.strip().lower()
        if not SLUG_PATTERN.match(v):
            raise ValueError(
                "Slug must contain only lowercase letters, numbers and hyphens "
                "(e.g. 'my-first-blog-post')"
            )
        return v

    @field_validator("tags")
    @classmethod
    def normalize_tags(cls, v: Optional[list[str]]) -> Optional[list[str]]:
        if v is None:
            return v
        return sorted({tag.strip().lower() for tag in v if tag.strip()})

    @field_validator("keywords")
    @classmethod
    def normalize_keywords(cls, v: Optional[list[str]]) -> Optional[list[str]]:
        if v is None:
            return v
        return sorted({keyword.strip().lower() for keyword in v if keyword.strip()})

    @field_validator("author_detail")
    @classmethod
    def validate_author_detail(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and any(char in v for char in "\r\n"):
            raise ValueError("Author detail must be a single line")
        return v.strip() if v is not None else v


class BlogOut(BlogBase):
    id: str
    plain_text: Optional[str] = None
    word_count: int = 0
    reading_time_minutes: int = 1
    scheduled_for: Optional[str] = None
    published_at: Optional[str] = None
    created_at: str
    updated_at: str
