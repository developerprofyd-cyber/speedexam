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
    route stores the metadata supplied for the post.
    """
    meta_title: Optional[str] = Field(None, max_length=70)
    meta_description: Optional[str] = Field(None, max_length=320)
    canonical_url: Optional[str] = Field(None, max_length=500)
    og_image: Optional[str] = Field(None, max_length=500)
    og_image_alt: Optional[str] = Field(None, max_length=200)
    focus_keyword: Optional[str] = Field(None, max_length=100)
    noindex: bool = False

    @field_validator("meta_title", "meta_description", "og_image_alt", "focus_keyword")
    @classmethod
    def _strip(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        return v or None


class BlogBase(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    slug: str = Field(..., min_length=1, max_length=200)
    # `content` is HTML produced by the rich-text editor. It is sanitised
    # server-side before it is stored.
    content: str = Field(..., min_length=1)
    content_format: str = Field("html", pattern="^(html)$")
    cover_image: Optional[str] = None
    author: Optional[str] = Field(None, max_length=100)
    country: Optional[str] = Field(None, max_length=100)
    tags: list[str] = Field(default_factory=list)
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

class BlogCreate(BlogBase):
    pass


class BlogUpdate(BaseModel):
    title: Optional[str] = Field(None, min_length=1, max_length=200)
    slug: Optional[str] = Field(None, min_length=1, max_length=200)
    content: Optional[str] = Field(None, min_length=1)
    content_format: Optional[str] = Field(None, pattern="^(html)$")
    cover_image: Optional[str] = None
    author: Optional[str] = Field(None, max_length=100)
    country: Optional[str] = Field(None, max_length=100)
    tags: Optional[list[str]] = None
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

class BlogOut(BlogBase):
    id: str
    plain_text: Optional[str] = None
    word_count: int = 0
    reading_time_minutes: int = 1
    scheduled_for: Optional[str] = None
    published_at: Optional[str] = None
    created_at: str
    updated_at: str
