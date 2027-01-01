from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration loaded from environment variables and `.env`."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    google_api_key: str = ""
    # Fast interactive path (evaluation/follow-up per turn). Measured on this
    # machine: Groq qwen3.8-27b TTFT p50 ~0.49 s vs Gemini Flash-Lite ~2.1 s.
    # Empty key disables it and the Gemini path below serves the turn.
    groq_api_key: str = ""
    groq_model: str = "qwen/qwen3.8-27b"
    planner_model: str = "gemini-3.5-flash-lite"
    grader_model: str = "gemini-3.8-flash"
    grader_fallback_model: str = "gemma-4-31b-it"
    local_embedding_model: str = "BAAI/bge-small-en-v1.5"
    db_path: str = "data/voxeval.db"
    reports_dir: str = "reports"

    # STT engine: "moonshine" (default) or "tinyasr" (pilot; see runbook).
    stt_provider: str = "moonshine"
    tinyasr_model: str = "en-ru-uk"
    tinyasr_language: str = "en"
    tinyasr_threads: int = 2

    # Local voice: one Moonshine cache holds the STT model and the TTS voice.
    voice_cache_dir: str = ""  # empty -> ~/.cache/moonshine_voice
    stt_model_arch: str = "small_streaming"
    stt_update_interval: float = 0.5
    stt_keyterm_boost: float = 3.0
    tts_language: str = "en_us"
    # "groq": Orpheus cloud voice with local Piper fallback; "piper": local only.
    tts_provider: str = "groq"
    orpheus_model: str = "canopylabs/orpheus-v1-english"
    orpheus_voice: str = "troy"
    # amy-medium picked from the cached medium voices (prosody/pace measured
    # in T055/T056; high/kokoro voices exceed real-time budget on this CPU).
    tts_voice: str = "piper_en_US-amy-medium"
    tts_speed: float = 0.95

    # Langfuse / OpenTelemetry observability
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_host: str = "https://cloud.langfuse.com"
    enable_tracing: bool = False
    langfuse_redact_pii: bool = True
    otel_exporter_otlp_endpoint: str = ""
    otel_exporter_otlp_headers: str = ""


settings = Settings()
