from typing import Optional

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    APP_NAME: str = "QuestX API"

    MONGO_URL: str
    DATABASE_NAME: str

    JWT_SECRET_KEY: str
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440

    RESEND_API_KEY: str
    RESEND_FROM_EMAIL: str = "onboarding@resend.dev"

    STRIPE_SECRET_KEY: str
    STRIPE_WEBHOOK_SECRET: str
    AWS_ACCESS_KEY_ID: Optional[str] = None
    AWS_SECRET_ACCESS_KEY: Optional[str] = None
    AWS_REGION: str = "ap-south-1"
    SES_FROM_EMAIL: str
    S3_BUCKET_NAME: Optional[str] = None
    S3_ENDPOINT_URL: Optional[str] = None
    S3_PUBLIC_BASE_URL: Optional[str] = None
    DO_API_TOKEN: Optional[str] = None
    DO_REGION: Optional[str] = None
    DO_BUCKET_NAME: Optional[str] = None
    SPACES_ACCESS_KEY: Optional[str] = None
    SPACES_SECRET_KEY: Optional[str] = None

    FRONTEND_URL: str = "http://localhost:3000"

    class Config:
        env_file = ".env"
        # Allow Resend_API_KEY from .env to map to RESEND_API_KEY
        env_file_encoding = "utf-8"
        case_sensitive = False


settings = Settings()