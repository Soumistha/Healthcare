from pydantic_settings import BaseSettings
from functools import lru_cache


class Settings(BaseSettings):
    DATABASE_URL: str = "sqlite:///./healthcare.db"

    SECRET_KEY: str = "insecure_dev_key_change_me"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440
    ALGORITHM: str = "HS256"

    # Gemini Developer API (Google AI Studio key — https://aistudio.google.com/apikey)
    GEMINI_API_KEY: str = ""
    # Free tier covers the Flash / Flash-Lite families only; Pro models are paid-only.
    LLM_MODEL: str = "gemini-3.5-flash"
    # Thinking tokens count against max_output_tokens on Gemini 3.x — keep headroom.
    LLM_MAX_OUTPUT_TOKENS: int = 2048
    LLM_TIMEOUT_SECONDS: float = 12.0      # hard per-request timeout
    LLM_MAX_ATTEMPTS: int = 2              # total attempts, not extra retries
    LLM_TOTAL_DEADLINE_SECONDS: float = 30.0  # ceiling across all attempts

    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM_NAME: str = "Clinic Appointment System"

    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: str = ""
    GOOGLE_REDIRECT_URI: str = "http://localhost:8000/calendar/oauth2callback"

    APP_BASE_URL: str = "http://localhost:8000"
    ENVIRONMENT: str = "development"

    class Config:
        env_file = ".env"
        extra = "ignore"


@lru_cache
def get_settings() -> Settings:
    return Settings()
