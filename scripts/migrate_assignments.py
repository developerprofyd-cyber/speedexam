import asyncio
from datetime import datetime
from app.database.mongodb import db

async def migrate():
    print("Starting migration...")
    
    # 1. Fetch all quizzes
    quizzes_cursor = db.quizzes.find({})
    
    # Check if motor allows to_list
    quizzes = await quizzes_cursor.to_list(length=None)
    
    print(f"Found {len(quizzes)} quizzes.")
    
    migrated_count = 0
    for quiz in quizzes:
        quiz_id = str(quiz["_id"])
        
        # Determine the target year groups (legacy fields)
        year_group = quiz.get("year_group")
        year_groups = quiz.get("year_groups", [])
        
        targets = []
        if isinstance(year_groups, list) and year_groups:
            targets = year_groups
        elif isinstance(year_groups, str):
            targets = [year_groups]
        
        if year_group and year_group not in targets:
            targets.append(year_group)
            
        if not targets:
            print(f"Quiz {quiz_id} has no year_group. Assigning to 'everyone'.")
            assignment_data = {
                "quiz_id": quiz_id,
                "target_type": "everyone",
                "target_ids": [],
                "assigned_at": datetime.utcnow().isoformat()
            }
        else:
            print(f"Quiz {quiz_id} targeting year groups: {targets}")
            assignment_data = {
                "quiz_id": quiz_id,
                "target_type": "year_group",
                "target_ids": targets,
                "assigned_at": datetime.utcnow().isoformat()
            }
            
        # Check if already migrated
        existing = await db.quiz_assignments.find_one({"quiz_id": quiz_id})
        if existing:
            print(f"Quiz {quiz_id} already has assignments. Skipping insertion.")
        else:
            await db.quiz_assignments.insert_one(assignment_data)
            migrated_count += 1
            
        # 2. Remove year_group and year_groups from the quiz document
        update_fields = {}
        if "year_group" in quiz:
            update_fields["year_group"] = ""
        if "year_groups" in quiz:
            update_fields["year_groups"] = ""
            
        if update_fields:
            await db.quizzes.update_one(
                {"_id": quiz["_id"]},
                {"$unset": update_fields}
            )
            print(f"Cleaned up legacy fields for quiz {quiz_id}.")
            
    print(f"Migration completed. Migrated {migrated_count} quizzes.")

if __name__ == "__main__":
    asyncio.run(migrate())
