from fastapi import APIRouter
from app.database.mongodb import db

router = APIRouter(
    prefix="/rankings",
    tags=["Rankings"]
)


@router.get("/{quiz_id}")
async def leaderboard(
    quiz_id: str
):

    data = []

    cursor = db.submissions.find(
        {"quiz_id": quiz_id}
    ).sort(
        "rank",
        1
    )

    async for item in cursor:

        item["_id"] = str(
            item["_id"]
        )

        data.append(item)

    return data