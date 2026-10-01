

import argparse
import json
import os
import re
from pathlib import Path

WORKSPACE_ROOT = Path(__file__).resolve().parents[3]
BACKEND_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = WORKSPACE_ROOT / "Quest X All Chapters"
DEFAULT_MANIFEST = WORKSPACE_ROOT / "frontend" / "quiz-system-frontend" / "lib" / "chapter-videos.json"
CHAPTER_PATTERN = re.compile(r"\bchapter\s*(\d+)\b", re.IGNORECASE)
EXPECTED_CHAPTERS = set(range(1, 9))


def find_chapter_videos(source: Path) -> dict[int, Path]:
    if not source.is_dir():
        raise ValueError(f"Video source directory does not exist: {source}")

    videos: dict[int, Path] = {}
    for path in source.rglob("*.mp4"):
        match = CHAPTER_PATTERN.search(path.stem)
        if not match:
            raise ValueError(f"Cannot determine chapter number from filename: {path.name}")
        chapter = int(match.group(1))
        if chapter in videos:
            raise ValueError(f"More than one MP4 found for chapter {chapter}")
        videos[chapter] = path

    missing = sorted(EXPECTED_CHAPTERS - videos.keys())
    unexpected = sorted(videos.keys() - EXPECTED_CHAPTERS)
    if missing or unexpected:
        raise ValueError(f"Expected chapters 1-8; missing={missing}, unexpected={unexpected}")
    return videos


def upload_videos(videos: dict[int, Path]) -> dict[str, str]:
    import boto3
    from botocore.config import Config
    from dotenv import load_dotenv

    load_dotenv(BACKEND_ROOT / ".env")

    access_key = os.getenv("SPACES_ACCESS_KEY") or os.getenv("AWS_ACCESS_KEY_ID")
    secret_key = os.getenv("SPACES_SECRET_KEY") or os.getenv("AWS_SECRET_ACCESS_KEY")
    bucket = os.getenv("DO_BUCKET_NAME") or os.getenv("S3_BUCKET_NAME")
    region = os.getenv("DO_REGION") or os.getenv("AWS_REGION", "nyc3")
    if not access_key or not secret_key or not bucket:
        raise ValueError("Set SPACES_ACCESS_KEY, SPACES_SECRET_KEY, and DO_BUCKET_NAME in the backend .env")

    client = boto3.client(
        "s3",
        region_name=region,
        endpoint_url=os.getenv("S3_ENDPOINT_URL") or f"https://{region}.digitaloceanspaces.com",
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        config=Config(signature_version="s3v4"),
    )

    public_base = (os.getenv("S3_PUBLIC_BASE_URL") or f"https://{bucket}.{region}.digitaloceanspaces.com").rstrip("/")
    acl = os.getenv("S3_OBJECT_ACL", "public-read").strip()
    manifest: dict[str, str] = {}

    for chapter, path in sorted(videos.items()):
        key = f"chapter-videos/chapter-{chapter}.mp4"
        extra_args = {
            "ContentType": "video/mp4",
            # 30 days at every CDN edge (Lahore/Karachi included) instead of 1:
            # each expiry made the edge re-pull a ~90 MB file from New York.
            # After replacing a video, purge the CDN cache in the DO panel.
            "CacheControl": "public, max-age=2592000",
            "ContentDisposition": "inline",
        }
        if acl:
            extra_args["ACL"] = acl
        client.upload_file(str(path), bucket, key, ExtraArgs=extra_args)
        manifest[str(chapter)] = f"{public_base}/{key}"
        print(f"Uploaded chapter {chapter}: {manifest[str(chapter)]}")

    return manifest


def publish_to_database(manifest: dict[str, str]) -> None:
    """Store the manifest where the API serves it from.

    This is what makes a re-run take effect immediately: students' browsers
    read these URLs at runtime, so swapping origin URLs for CDN ones needs no
    frontend rebuild or redeploy.
    """
    from datetime import datetime

    from dotenv import load_dotenv
    from pymongo import MongoClient

    load_dotenv(BACKEND_ROOT / ".env")
    mongo_url = os.getenv("MONGO_URL")
    database = os.getenv("DATABASE_NAME")
    if not mongo_url or not database:
        print("MONGO_URL / DATABASE_NAME not set — skipped the served manifest.")
        return

    client = MongoClient(mongo_url, serverSelectionTimeoutMS=8000)
    try:
        client[database].app_settings.update_one(
            {"_id": "chapter-videos"},
            {"$set": {"videos": manifest, "updated_at": datetime.utcnow()}},
            upsert=True,
        )
        print(f"Published {len(manifest)} URLs to the served manifest (app_settings/chapter-videos).")
    finally:
        client.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE, help="Directory containing the eight chapter MP4s")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST, help="Frontend JSON file to write after upload")
    parser.add_argument("--dry-run", action="store_true", help="Validate and list files without uploading or writing the manifest")
    parser.add_argument("--skip-db", action="store_true", help="Only write the JSON file; leave the served manifest untouched")
    args = parser.parse_args()

    try:
        videos = find_chapter_videos(args.source)
        if args.dry_run:
            for chapter, path in sorted(videos.items()):
                print(f"Chapter {chapter}: {path}")
            print("Dry run complete; no files uploaded.")
            return

        manifest = upload_videos(videos)
        args.manifest.parent.mkdir(parents=True, exist_ok=True)
        args.manifest.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote frontend manifest: {args.manifest}")

        if args.skip_db:
            print("Skipped the served manifest (--skip-db).")
        else:
            publish_to_database(manifest)
    except (OSError, ValueError) as error:
        raise SystemExit(str(error)) from error


if __name__ == "__main__":
    main()