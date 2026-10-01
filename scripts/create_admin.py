"""
Create an admin account from the server.

`POST /auth/admin/register` needs an existing admin's token, so the first
admin (or a recovery admin) is created here instead:

    python -m scripts.create_admin --email you@example.com --name "Your Name"

The password is prompted for, never passed on the command line.
"""

import argparse
import asyncio
import getpass
import sys
from datetime import datetime

from app.core.security import hash_password
from app.database.mongodb import db
from app.models.user import validate_new_password


async def main() -> int:
    parser = argparse.ArgumentParser(description="Create a QuestX admin account")
    parser.add_argument("--email", required=True)
    parser.add_argument("--name", required=True)
    args = parser.parse_args()

    email = args.email.strip().lower()
    if await db.users.find_one({"email": email}):
        print(f"A user with {email} already exists.")
        return 1

    password = getpass.getpass("Password: ")
    if password != getpass.getpass("Repeat password: "):
        print("Passwords don't match.")
        return 1
    try:
        validate_new_password(password)
    except ValueError as exc:
        print(exc)
        return 1

    await db.users.insert_one({
        "name": args.name.strip(),
        "email": email,
        "password": hash_password(password),
        "role": "admin",
        "created_at": datetime.utcnow(),
    })
    print(f"Admin {email} created.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
