"""
Manually create all database indexes.

Usage (from the repo root, with the venv active):

    python -m scripts.create_indexes

Safe to run any time — `create_index` is idempotent. The API also runs this
automatically on startup; this script is here for deploys where you'd rather
build indexes ahead of time.
"""

import asyncio
import logging

from app.database.indexes import INDEXES, ensure_indexes

logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")


async def main() -> None:
    print(f"Ensuring {len(INDEXES)} indexes...")
    await ensure_indexes()
    print("Done.")


if __name__ == "__main__":
    asyncio.run(main())
