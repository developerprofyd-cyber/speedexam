from app.database.mongodb import db


async def generate_rankings(
    quiz_id: str
):

    students = []

    cursor = db.submissions.find(
        {"quiz_id": quiz_id}
    ).sort(
        "score",
        -1
    )

    async for item in cursor:
        students.append(item)

    rank = 1

    for student in students:

        await db.submissions.update_one(
            {
                "_id": student["_id"]
            },
            {
                "$set": {
                    "rank": rank
                }
            }
        )

        rank += 1

    return True