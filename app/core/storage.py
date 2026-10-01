import re
from uuid import uuid4

import boto3

from app.core.config import settings

IMMUTABLE_CACHE = "public, max-age=31536000, immutable"


def _get_s3_client():
    access_key = settings.SPACES_ACCESS_KEY or settings.AWS_ACCESS_KEY_ID
    secret_key = settings.SPACES_SECRET_KEY or settings.AWS_SECRET_ACCESS_KEY

    if not access_key or not secret_key:
        raise RuntimeError("Storage credentials are not configured")

    client_kwargs = {
        "region_name": settings.AWS_REGION,
        "aws_access_key_id": access_key,
        "aws_secret_access_key": secret_key,
    }

    endpoint_url = settings.S3_ENDPOINT_URL
    if not endpoint_url:
        if settings.DO_REGION:
            endpoint_url = f"https://{settings.DO_REGION}.digitaloceanspaces.com"
        elif settings.AWS_REGION:
            endpoint_url = f"https://{settings.AWS_REGION}.digitaloceanspaces.com"

    if endpoint_url:
        client_kwargs["endpoint_url"] = endpoint_url

    return boto3.client("s3", **client_kwargs)


def upload_file_to_storage(file_bytes: bytes, filename: str, content_type: str, folder: str = "quizzes") -> str:
    bucket_name = settings.S3_BUCKET_NAME or settings.DO_BUCKET_NAME
    if not bucket_name:
        raise RuntimeError("Storage bucket name is not configured")

    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", filename).strip("-")
    if not safe_name:
        safe_name = f"upload-{uuid4().hex}"

    key = f"{folder}/{uuid4().hex}-{safe_name}"
    client = _get_s3_client()

    put_args = {
        "Bucket": bucket_name,
        "Key": key,
        "Body": file_bytes,
        "ContentType": content_type,
        # Keys are unique per upload and never overwritten, so CDN edges can
        # keep them for a year instead of re-fetching from the nyc3 origin.
        "CacheControl": IMMUTABLE_CACHE,
    }
    if settings.S3_OBJECT_ACL:
        put_args["ACL"] = settings.S3_OBJECT_ACL

    client.put_object(
        **put_args,
    )

    if settings.S3_PUBLIC_BASE_URL:
        return f"{settings.S3_PUBLIC_BASE_URL.rstrip('/')}/{key}"

    if settings.S3_ENDPOINT_URL:
        endpoint = settings.S3_ENDPOINT_URL.rstrip("/")
        return f"{endpoint}/{bucket_name}/{key}"

    if settings.DO_REGION:
        return f"https://{bucket_name}.{settings.DO_REGION}.digitaloceanspaces.com/{key}"

    return f"https://{bucket_name}.s3.{settings.AWS_REGION}.amazonaws.com/{key}"


def upload_blog_image(file_bytes: bytes, object_key: str, content_type: str) -> str:
    bucket_name = settings.S3_BUCKET_NAME or settings.DO_BUCKET_NAME
    if not bucket_name:
        raise RuntimeError("Storage bucket name is not configured")

    client = _get_s3_client()
    put_args = {
        "Bucket": bucket_name,
        "Key": object_key,
        "Body": file_bytes,
        "ContentType": content_type,
        # Keys are unique per upload and never overwritten, so CDN edges can
        # keep them for a year instead of re-fetching from the nyc3 origin.
        "CacheControl": IMMUTABLE_CACHE,
    }
    if settings.S3_OBJECT_ACL:
        put_args["ACL"] = settings.S3_OBJECT_ACL

    client.put_object(**put_args)

    if settings.S3_PUBLIC_BASE_URL:
        return f"{settings.S3_PUBLIC_BASE_URL.rstrip('/')}/{object_key}"

    if settings.S3_ENDPOINT_URL:
        endpoint = settings.S3_ENDPOINT_URL.rstrip("/")
        return f"{endpoint}/{bucket_name}/{object_key}"

    if settings.DO_REGION:
        return f"https://{bucket_name}.{settings.DO_REGION}.digitaloceanspaces.com/{object_key}"

    return f"https://{bucket_name}.s3.{settings.AWS_REGION}.amazonaws.com/{object_key}"
