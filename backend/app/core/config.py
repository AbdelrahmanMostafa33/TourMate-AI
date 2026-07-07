# backend/app/core/config.py

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # === Database ===
    DATABASE_URL: str
    REDIS_URL: str = "redis://localhost:6379/0"

    # === Firebase ===
    FIREBASE_CREDENTIALS: str = "firebase-credentials.json"

    # === Security ===
    SECRET_KEY: str

    # === AI (Gemini) ===
    # Comma-separated for multiple keys: key1,key2,key3
    google_api_key: str = ""

    # === AI (Groq) ===
    # Comma-separated for multiple keys: key1,key2,key3
    groq_api_key: str = ""
    # Override the Groq model ID for all Groq-backed roles (default: openai/gpt-oss-120b)
    groq_model: str = "openai/gpt-oss-120b"
    # Override the Gemini model ID for all Gemini-backed roles.
    gemini_model: str = "gemini-3.8-flash"

    backend_base_url: str = "http://localhost:8000"

    # === Stripe (Sandbox Payments) ===
    STRIPE_SECRET_KEY: str = ""
    STRIPE_PUBLISHABLE_KEY: str = ""
    STRIPE_WEBHOOK_SECRET: str = ""

    # === Duffel (flight search and booking) ===
    DUFFEL_ACCESS_TOKEN: str = ""

    # === LangSmith (Observability) ===
    # Set these in your .env to enable tracing:
    #   LANGCHAIN_TRACING_V2=true
    #   LANGCHAIN_API_KEY=ls_...
    #   LANGCHAIN_PROJECT=tourmate-ai

    class Config:
        env_file = ".env"
        extra = "ignore"


settings = Settings()
