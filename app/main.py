from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.routes.auth import router as auth_router
from app.routes.quizzes import router as quiz_router
from app.routes.submissions import router as submission_router
from app.routes.rankings import router as ranking_router
from app.routes.student import router as student_router
from app.routes.quiz_attempts import router as quiz_attempt_router
from app.routes.organization import router as organization_router

app = FastAPI(
    title="QuestX API",
    version="1.0.0"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router)
app.include_router(quiz_router)
app.include_router(submission_router)
app.include_router(ranking_router)
app.include_router(student_router)
app.include_router(quiz_attempt_router)
app.include_router(organization_router)
@app.get("/")
async def root():
    return {
        "status": "online",
        "service": "QuestX Backend"
    }