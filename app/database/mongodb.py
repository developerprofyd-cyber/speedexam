import os

from motor.motor_asyncio import AsyncIOMotorClient
from app.core.config import settings

# Explicit pool/timeout tuning — the driver defaults (maxPoolSize=100,
# serverSelectionTimeoutMS=30000) let requests queue silently for up to 30s
# per gunicorn worker instead of failing fast when Mongo is saturated or
# unreachable, which compounds request pileups under load.
client = AsyncIOMotorClient(
    settings.MONGO_URL,
    maxPoolSize=int(os.getenv("MONGO_MAX_POOL_SIZE", "200")),
    minPoolSize=int(os.getenv("MONGO_MIN_POOL_SIZE", "10")),
    connectTimeoutMS=5000,
    serverSelectionTimeoutMS=5000,
    waitQueueTimeoutMS=5000,
)

db = client[settings.DATABASE_NAME]


def get_db():
    return db