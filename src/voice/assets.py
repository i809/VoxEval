"""Resolve the local voice models before a call starts.

The STT model and the TTS voice live in one Moonshine cache. Provisioning happens
once at server start (`prepare_voice_assets`); starting a call only reads what is
already on disk, so an interview never waits on a download.
"""

from pathlib import Path

from loguru import logger
from moonshine_voice.download import ensure_tts_voice_downloaded, get_model_for_language
from moonshine_voice.download_file import get_cache_dir
from moonshine_voice.moonshine_api import ModelArch

from src.config import settings

ARCHS = {
    "tiny_streaming": ModelArch.TINY_STREAMING,
    "small_streaming": ModelArch.SMALL_STREAMING,
    "medium_streaming": ModelArch.MEDIUM_STREAMING,
}

# Directory name the Moonshine catalog publishes for each English streaming model.
_MODEL_DIRS = {
    "tiny_streaming": "tiny-streaming-en",
    "small_streaming": "small-streaming-en",
    "medium_streaming": "medium-streaming-en",
}


class VoiceAssetsMissing(RuntimeError):
    """A local voice model is not cached; run `prepare_voice_assets()` first."""


def cache_root() -> Path:
    if settings.voice_cache_dir:
        return Path(settings.voice_cache_dir).expanduser().resolve()
    return get_cache_dir()


def _arch_name() -> str:
    name = (settings.stt_model_arch or "").strip()
    if name not in ARCHS:
        raise ValueError(
            f"Unknown STT model arch '{name}'. Choose one of: {', '.join(ARCHS)}."
        )
    return name


def stt_model_arch() -> ModelArch:
    return ARCHS[_arch_name()]


def tts_asset_root() -> Path:
    """Root the TTS engine expects (it appends `<language>/piper-voices` itself)."""
    return cache_root() / "download.moonshine.ai" / "tts"


def resolve_stt_model() -> tuple[str, ModelArch]:
    """Path of the cached streaming model directory, newest published version.

    Offline by design: this only looks at the cache. A missing model is a
    provisioning error, not something to fetch while a candidate is waiting.
    """
    arch = _arch_name()
    base = cache_root() / "download.moonshine.ai" / "model" / _MODEL_DIRS[arch]
    versions = sorted((p for p in base.glob("*") if p.is_dir()), key=lambda p: p.name)
    if not versions:
        raise VoiceAssetsMissing(
            f"No cached {arch} model under {base}. "
            "Start the server once with network access so startup can provision it."
        )
    return str(versions[-1]), ARCHS[arch]


def warm_tinyasr() -> None:
    """Provision and load-check the TinyASR model once at startup.

    Downloads happen here (startup, with network), never during a call: the
    adapter itself loads with ``offline=True`` against this warm cache.
    """
    from tinyasr import Model

    model = Model(
        settings.tinyasr_model, offline=False, threads=settings.tinyasr_threads
    )
    close = getattr(model, "close", None)
    if callable(close):
        close()


def prepare_voice_assets() -> dict:
    """Provision (if needed) and load-check the local voice models once at startup."""
    arch = _arch_name()
    is_tinyasr = settings.stt_provider == "tinyasr"
    model_path, model_arch = (None, None)
    if not is_tinyasr:
        model_path, model_arch = get_model_for_language(
            "en", ARCHS[arch], cache_root=cache_root()
        )
    ensure_tts_voice_downloaded(
        settings.tts_language,
        settings.tts_voice,
        tts_asset_root(),
        download_missing=True,
        show_progress=False,
    )

    # Load both engines once so the first interview does not pay model warm-up.
    if is_tinyasr:
        warm_tinyasr()
    else:
        from moonshine_voice.transcriber import Transcriber

        transcriber = Transcriber(
            model_path,
            model_arch,
            update_interval=settings.stt_update_interval,
            options={"keyterm_boost": str(settings.stt_keyterm_boost)},
        )
        transcriber.close()

    tts = text_to_speech_engine().load()
    tts.close()

    logger.info(
        f"Local voice ready: stt={settings.stt_provider} "
        f"({model_path or settings.tinyasr_model}) + {settings.tts_voice} "
        f"under {cache_root()}"
    )
    return {
        "stt_provider": settings.stt_provider,
        "stt_model_path": model_path,
        "stt_model_arch": model_arch,
        "tts_voice": settings.tts_voice,
    }


def text_to_speech_engine(speed: float | None = None):
    """Build a TTS engine pinned to the cached voice (never downloads)."""
    from moonshine_voice.tts import TextToSpeech

    engine = (
        TextToSpeech()
        .language(settings.tts_language)
        .voice(settings.tts_voice)
        .models_from(tts_asset_root(), download=False)
    )
    if speed is not None and speed != 1.0:
        engine = engine.options({"speed": str(speed)})
    return engine
