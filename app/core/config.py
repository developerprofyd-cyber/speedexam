from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    APP_NAME: str = "QuestX API"

    MONGO_URL: str
    DATABASE_NAME: str

    JWT_SECRET_KEY: str
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440
    RESEND_API_KEY: str                                    # ← add
    RESEND_FROM_EMAIL: str = "onboarding@resend.dev"      # ← add


    class Config:
        env_file = ".env"


settings = Settings()