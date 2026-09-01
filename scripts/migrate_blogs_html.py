"""
One-off migration: bring existing blog posts up to the rich-text schema.

For every blog that predates the HTML editor it:
  * converts plain-text `content` to simple HTML (paragraphs, #/##/### headings,
    - bullet lists) — mirrors the old public renderer so posts look the same
  * sanitises the result
  * fills `plain_text`, `word_count`, `reading_time_minutes`, `content_format`
  * adds an empty `seo` object
  * sets `published_at` (= created_at) for already-published posts

Idempotent: rows that already have `content_format == "html"` and a `plain_text`
are skipped.

    python -m scripts.migrate_blogs_html          # dry run
    python -m scripts.migrate_blogs_html --apply
"""

import argparse
import asyncio
import html as html_lib
import re

from app.database.mongodb import db
from app.routes.blogs import _derive, _sanitize_html


def _looks_like_html(text: str) -> bool:
    return bool(re.search(r"<(p|h[1-6]|ul|ol|div|br|img|blockquote)\b", text or "", re.I))


def _text_to_html(text: str) -> str:
    if _looks_like_html(text):
        return text

    blocks = re.split(r"\n{2,}", (text or "").strip())
    out: list[str] = []
    for block in blocks:
        block = block.strip()
        if not block:
            continue
        if block.startswith("### "):
            out.append(f"<h4>{html_lib.escape(block[4:])}</h4>")
        elif block.startswith("## "):
            out.append(f"<h3>{html_lib.escape(block[3:])}</h3>")
        elif block.startswith("# "):
            out.append(f"<h2>{html_lib.escape(block[2:])}</h2>")
        elif all(line.lstrip().startswith(("- ", "* ")) for line in block.splitlines()):
            items = "".join(
                f"<li>{html_lib.escape(line.lstrip()[2:])}</li>"
                for line in block.splitlines()
            )
            out.append(f"<ul>{items}</ul>")
        else:
            para = html_lib.escape(block).replace("\n", "<br>")
            out.append(f"<p>{para}</p>")
    return "".join(out) or "<p></p>"


async def migrate(apply: bool) -> None:
    changed = 0
    total = 0
    async for blog in db.blogs.find({}):
        total += 1
        if blog.get("content_format") == "html" and blog.get("plain_text"):
            continue

        html = _sanitize_html(_text_to_html(blog.get("content", "")))
        derived = _derive(html)

        update = {
            "content": html,
            "content_format": "html",
            **derived,
            "seo": blog.get("seo") or {},
        }
        if blog.get("status") == "published" and not blog.get("published_at"):
            update["published_at"] = blog.get("created_at")

        changed += 1
        print(f"  {'UPDATE' if apply else 'would update'}: {blog.get('slug')}  ({derived['word_count']} words)")
        if apply:
            await db.blogs.update_one({"_id": blog["_id"]}, {"$set": update})

    print(f"\n{changed}/{total} posts {'migrated' if apply else 'to migrate'}")
    if not apply:
        print("dry run — re-run with --apply")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--apply", action="store_true")
    asyncio.run(migrate(p.parse_args().apply))


if __name__ == "__main__":
    main()
