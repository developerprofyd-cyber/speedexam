"""
Permanently delete an organization or a student, and every record tied to it.

Usage (from the repo root, with the venv active):

    python -m scripts.purge_record --org "Natalie"
    python -m scripts.purge_record --student "Ali Khan"

    # several matches for that name? pick one by id:
    python -m scripts.purge_record --student "Ali Khan" --id 9e1fb94f-...
    # preview only, change nothing:
    python -m scripts.purge_record --org "Natalie" --dry-run

--org / --student accept a name (case-insensitive, exact), an email, or an
id; a student can also be found by username. The script lists everything it
is about to remove and asks you to type DELETE before it touches anything
(--yes skips that prompt).

Organization: the organization, all its students, and everything below.
Student: the account and everything below.

    users, submissions, quiz_attempts, rankings, student_quiz_schedules,
    quiz_reminders, notifications, student_credentials, payments, invoices,
    coupon_redemptions (coupon use counters are given back), wallet_transactions,
    referrals, email_optouts, and for an organization also org_quiz_schedules,
    org_referrals, org_referral_rewards.
    Students are pulled out of groups and quiz assignments, and an organization
    out of organization assignments. Other users' "referred by" links to the
    deleted account are cleared.

Afterwards the rankings of every quiz the deleted students took are rebuilt,
so other students' positions close the gap, and the cached admin dashboard
numbers are cleared.

Not undone: receipt files already uploaded to storage stay there (only the
records pointing at them go), invoice numbers are not reused, and wallet
credit or licence seats already given to *other* accounts for a referral stay.
"""

import argparse
import asyncio
import re
import sys

from bson import ObjectId

from app.core.cache import cache_delete_prefix, init_cache
from app.core.config import settings
from app.database.mongodb import db
from app.services.ranking import generate_rankings


# ─── Finding the target ──────────────────────────────────────────────────────

def _exact(value: str) -> dict:
    return {"$regex": f"^{re.escape(value.strip())}$", "$options": "i"}


def _contains(value: str) -> dict:
    return {"$regex": re.escape(value.strip()), "$options": "i"}


async def _find_students(term: str, pick: str | None) -> list[dict]:
    if pick:
        clauses = [{"student_id": pick}]
        if ObjectId.is_valid(pick):
            clauses.append({"_id": ObjectId(pick)})
        return await db.users.find({"role": "student", "$or": clauses}).to_list(None)

    rx = _exact(term)
    found = await db.users.find({"role": "student", "$or": [
        {"legal_name": rx}, {"name": rx}, {"email": rx}, {"username": rx},
        {"student_id": term.strip()},
    ]}).to_list(None)
    if not found:
        # "First Last" when no full name field matches exactly.
        parts = term.split()
        if len(parts) >= 2:
            found = await db.users.find({
                "role": "student",
                "first_name": _exact(parts[0]),
                "last_name": _exact(" ".join(parts[1:])),
            }).to_list(None)
    return found


async def _find_orgs(term: str, pick: str | None) -> list[dict]:
    if pick:
        if not ObjectId.is_valid(pick):
            return []
        return await db.organizations.find({"_id": ObjectId(pick)}).to_list(None)

    clauses = [{"name": _exact(term)}, {"contact_email": _exact(term)}, {"code": _exact(term)}]
    if ObjectId.is_valid(term.strip()):
        clauses.append({"_id": ObjectId(term.strip())})
    return await db.organizations.find({"$or": clauses}).to_list(None)


async def _suggest(kind: str, term: str) -> None:
    """Near matches, when nothing matched exactly."""
    rx = _contains(term)
    if kind == "org":
        rows = await db.organizations.find({"name": rx}, {"name": 1, "contact_email": 1}).to_list(10)
        lines = [f"  {r.get('name')}  <{r.get('contact_email')}>  id={r['_id']}" for r in rows]
    else:
        rows = await db.users.find(
            {"role": "student", "$or": [{"legal_name": rx}, {"name": rx}, {"email": rx}, {"username": rx}]},
            {"legal_name": 1, "name": 1, "email": 1, "username": 1, "student_id": 1, "organization_name": 1},
        ).to_list(10)
        lines = [
            f"  {r.get('legal_name') or r.get('name')}  <{r.get('email') or r.get('username')}>"
            f"  {r.get('organization_name') or 'solo'}  id={r['student_id']}"
            for r in rows
        ]
    if lines:
        print("Did you mean:")
        print("\n".join(lines))


def _describe_student(u: dict) -> str:
    return (
        f"{u.get('legal_name') or u.get('name')}  <{u.get('email') or u.get('username') or 'no email'}>"
        f"  {u.get('organization_name') or 'solo'}  id={u.get('student_id')}"
    )


# ─── Plan ────────────────────────────────────────────────────────────────────

class Plan:
    """Every write the purge makes, so it can be counted before it runs."""

    def __init__(self):
        self.steps: list[tuple[str, str, dict, dict | None]] = []

    def delete(self, collection: str, query: dict) -> None:
        self.steps.append(("delete", collection, query, None))

    def update(self, collection: str, query: dict, change: dict) -> None:
        self.steps.append(("update", collection, query, change))

    async def preview(self) -> int:
        total = 0
        print(f"\n{'action':<8} {'collection':<24} records")
        print("-" * 42)
        for action, collection, query, _ in self.steps:
            n = await db[collection].count_documents(query)
            total += n
            if n:
                print(f"{action:<8} {collection:<24} {n}")
        return total

    async def run(self) -> None:
        for action, collection, query, change in self.steps:
            if action == "delete":
                res = await db[collection].delete_many(query)
                n = res.deleted_count
            else:
                res = await db[collection].update_many(query, change)
                n = res.modified_count
            if n:
                print(f"{action}d {n:>5}  {collection}")


async def _build_plan(students: list[dict], orgs: list[dict]) -> tuple[Plan, set[str], list[tuple]]:
    """Returns the plan, the quizzes whose rankings must be rebuilt, and the
    coupon counter corrections to apply."""
    student_ids = [u["student_id"] for u in students if u.get("student_id")]
    user_oids = [str(u["_id"]) for u in students]
    org_ids = [str(o["_id"]) for o in orgs]
    emails = [e.lower() for e in (
        [u.get("email") for u in students] + [o.get("contact_email") for o in orgs]
    ) if e]
    payer_ids = user_oids + org_ids

    by_student = {"student_id": {"$in": student_ids}}

    quiz_ids = set(await db.submissions.distinct("quiz_id", by_student))

    payment_query = {"$or": [
        {"payer_id": {"$in": payer_ids}},
        {"student_id": {"$in": student_ids}},
    ]}
    payment_oids = await db.payments.distinct("_id", payment_query)
    payment_refs = [str(p) for p in payment_oids] + list(payment_oids)

    redemption_query = {"$or": [
        {"payer_id": {"$in": payer_ids}},
        {"payment_id": {"$in": payment_refs}},
    ]}
    # Give each coupon back the use (or reservation) these redemptions held.
    coupon_fixes = []
    async for r in db.coupon_redemptions.find(redemption_query, {"coupon_id": 1, "status": 1}):
        if r.get("status") == "redeemed":
            coupon_fixes.append((r["coupon_id"], {"uses_count": -1}))
        elif r.get("status") == "reserved":
            coupon_fixes.append((r["coupon_id"], {"reserved_count": -1}))

    plan = Plan()
    for collection in (
        "submissions", "quiz_attempts", "rankings", "student_quiz_schedules",
        "quiz_reminders", "notifications", "student_credentials",
    ):
        plan.delete(collection, by_student)

    plan.delete("invoices", {"$or": [
        {"payment_id": {"$in": payment_refs}},
        {"payer_id": {"$in": payer_ids}},
        {"student_id": {"$in": student_ids}},
    ]})
    plan.delete("payments", {"_id": {"$in": payment_oids}})
    plan.delete("coupon_redemptions", redemption_query)
    plan.delete("wallet_transactions", {"user_id": {"$in": user_oids}})
    plan.delete("referrals", {"$or": [
        {"referrer_id": {"$in": user_oids}},
        {"referred_id": {"$in": user_oids}},
    ]})
    plan.update(
        "users", {"referred_by": {"$in": user_oids}},
        {"$unset": {"referred_by": "", "referred_by_code": ""}},
    )
    plan.delete("email_optouts", {"email": {"$in": emails}})

    plan.update(
        "groups", {"student_ids": {"$in": student_ids}},
        {"$pull": {"student_ids": {"$in": student_ids}}},
    )
    plan.update(
        "quiz_assignments", {"target_type": "individual", "target_ids": {"$in": student_ids}},
        {"$pull": {"target_ids": {"$in": student_ids}}},
    )

    if org_ids:
        plan.update(
            "quiz_assignments", {"target_type": "organization", "target_ids": {"$in": org_ids}},
            {"$pull": {"target_ids": {"$in": org_ids}}},
        )
        plan.delete("org_quiz_schedules", {"organization_id": {"$in": org_ids}})
        plan.delete("org_referrals", {"$or": [
            {"referrer_org_id": {"$in": org_ids}},
            {"referred_org_id": {"$in": org_ids}},
        ]})
        plan.delete("org_referral_rewards", {"org_id": {"$in": org_ids}})
        plan.update(
            "organizations", {"referred_by_org": {"$in": org_ids}},
            {"$unset": {"referred_by_org": "", "referred_by_org_code": ""}},
        )

    plan.delete("users", {"_id": {"$in": [u["_id"] for u in students]}})
    if org_ids:
        plan.delete("organizations", {"_id": {"$in": [o["_id"] for o in orgs]}})

    return plan, quiz_ids, coupon_fixes


# ─── Main ────────────────────────────────────────────────────────────────────

async def main() -> int:
    parser = argparse.ArgumentParser(description="Permanently delete an organization or a student.")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--org", help="organization name, contact email, code or id")
    target.add_argument("--student", help="student name, email, username or student_id")
    parser.add_argument("--id", help="pick one record when the name matches several")
    parser.add_argument("--dry-run", action="store_true", help="only show what would be deleted")
    parser.add_argument("--yes", action="store_true", help="don't ask for confirmation")
    args = parser.parse_args()

    host = settings.MONGO_URL.rsplit("@", 1)[-1]
    print(f"Database: {settings.DATABASE_NAME} on {host}")

    kind = "org" if args.org else "student"
    term = args.org or args.student

    if kind == "org":
        orgs = await _find_orgs(term, args.id)
        matches = orgs
    else:
        orgs = []
        matches = await _find_students(term, args.id)

    if not matches:
        print(f"No {'organization' if kind == 'org' else 'student'} found for {term!r}.")
        await _suggest(kind, term)
        return 1

    if len(matches) > 1:
        print(f"{len(matches)} records match {term!r}. Run again with --id <id> to pick one:")
        for m in matches:
            if kind == "org":
                print(f"  {m.get('name')}  <{m.get('contact_email')}>  id={m['_id']}")
            else:
                print("  " + _describe_student(m))
        return 1

    if kind == "org":
        org = orgs[0]
        students = await db.users.find({"organization_id": str(org["_id"])}).to_list(None)
        print(f"\nOrganization: {org.get('name')}  <{org.get('contact_email')}>  id={org['_id']}")
        print(f"Students on its roster: {len(students)}")
    else:
        students = matches
        print(f"\nStudent: {_describe_student(students[0])}")

    plan, quiz_ids, coupon_fixes = await _build_plan(students, orgs)
    total = await plan.preview()
    if coupon_fixes:
        print(f"{'update':<8} {'coupons (counters)':<24} {len(coupon_fixes)}")
    print(f"\n{total} records affected. Rankings to rebuild: {len(quiz_ids)} quiz(zes).")

    if args.dry_run:
        print("Dry run - nothing was changed.")
        return 0

    if not args.yes:
        answer = input("\nThis cannot be undone. Type DELETE to continue: ")
        if answer.strip() != "DELETE":
            print("Cancelled - nothing was changed.")
            return 1

    print()
    await plan.run()
    for coupon_id, inc in coupon_fixes:
        await db.coupons.update_one({"_id": coupon_id}, {"$inc": inc})

    # Close the gaps the deleted students leave in other students' positions.
    rebuilt = 0
    for qid in quiz_ids:
        if ObjectId.is_valid(qid) and await db.quizzes.find_one({"_id": ObjectId(qid)}, {"_id": 1}):
            await generate_rankings(qid)
            rebuilt += 1
    print(f"rebuilt rankings for {rebuilt} quiz(zes)")

    # Dashboard tiles are cached for a minute; drop them so they update now.
    await init_cache()
    await cache_delete_prefix("admin:")

    print("\nDone.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
