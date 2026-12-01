from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration loaded from environment variables and `.env`."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    google_api_key: str = ""
    groq_api_key: str = ""

    actor_model: str = "models/gemini-3.8-live"
    planner_model: str = "gemini-3.5-flash-lite"
    grader_model: str = "gemini-3.8-flash"
    grader_fallback_model: str = "gemma-4-31b-it"
    shadow_asr_model: str = "whisper-large-v3-turbo"
    local_embedding_model: str = "BAAI/bge-small-en-v1.5"

    db_path: str = "data/voxeval.db"
    reports_dir: str = "reports"

    # Langfuse / OpenTelemetry observability
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_host: str = "https://cloud.langfuse.com"
    enable_tracing: bool = False
    langfuse_redact_pii: bool = True
    otel_exporter_otlp_endpoint: str = ""
    otel_exporter_otlp_headers: str = ""


settings = Settings()
