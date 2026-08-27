import re
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field, field_validator


class BlogStatus(str, Enum):
    draft = "draft"
    published = "published"


SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class BlogBase(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    slug: str = Field(..., min_length=1, max_length=200)
    content: str = Field(..., min_length=1)
    excerpt: Optional[str] = Field(None, max_length=500)
    cover_image: Optional[str] = None
    author: Optional[str] = Field(None, max_length=100)
    author_detail: Optional[str] = Field(None, max_length=300)
    country: Optional[str] = Field(None, max_length=100)
    tags: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    status: BlogStatus = BlogStatus.draft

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


class BlogCreate(BlogBase):
    pass


class BlogUpdate(BaseModel):
    title: Optional[str] = Field(None, min_length=1, max_length=200)
    slug: Optional[str] = Field(None, min_length=1, max_length=200)
    content: Optional[str] = Field(None, min_length=1)
    excerpt: Optional[str] = Field(None, max_length=500)
    cover_image: Optional[str] = None
    author: Optional[str] = Field(None, max_length=100)
    author_detail: Optional[str] = Field(None, max_length=300)
    country: Optional[str] = Field(None, max_length=100)
    tags: Optional[list[str]] = None
    keywords: Optional[list[str]] = None
    status: Optional[BlogStatus] = None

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
    created_at: str
    updated_at: str
