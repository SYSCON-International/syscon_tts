"""HTTP API version 1 (FastAPI), how PlantStar uses syscon-tts; the contract is docs/HTTP_API.md.

Build the app with :func:`create_app`; ``syscon-tts serve`` runs it as a uvicorn factory.
"""

from __future__ import annotations

import contextlib
import dataclasses
import importlib.metadata
import json
import logging
import sys
import threading
from pathlib import Path
from typing import List, Optional, Tuple

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__, download, tempfiles
from .alerts import _build_engine, resolve_voice_id
from .config import Settings, load_settings
from .engine import (
    SynthesisError,
    SynthesisUnavailableError,
    piper_available,
    piper_unavailable_reason,
)
from .voices import (
    UnknownVoiceError,
    VoiceError,
    VoiceNotInstalledError,
    VoiceProfile,
    VoiceRegistry,
    VoiceUnavailableError,
    chinese_support_problem,
    primary_language,
)
from .worker import WorkerCrashedError, WorkerEngine, WorkerTimeoutError

logger = logging.getLogger(__name__)

#: The HTTP API version this module implements.
API_VERSION = 1

#: License of the engine every install includes (piper-tts and its espeak-ng).
ENGINE_LICENSE = "GPL-3.0-or-later"

#: The contract's ceiling on ``/synthesize`` text; the setting can only lower it.
MAX_TEXT_CHARACTERS = 1000

#: Most ids one ``/voices/download`` request may name: more than any catalogue holds.
MAX_DOWNLOAD_VOICE_IDS = 1000

#: Largest request body the service reads, far past any valid request.
MAX_REQUEST_BODY_BYTES = 64 * 1024

#: The PlantStar TTS add-on's manifest, beside the add-on's ``venv/``.
ADDON_MANIFEST_FILE_NAME = "addon.json"

#: ``unavailable_reason`` of a voice held for license review.
HELD_VOICE_REASON = "Held for license review; the service will not speak or download it."

#: Error codes for the framework's own HTTP errors and a body over the limit.
_HTTP_ERROR_CODES = {404: "not_found", 405: "method_not_allowed", 413: "request_too_large"}


class ApiError(Exception):
    """An error reply of HTTP API version 1: a status, a stable code and a sentence."""

    def __init__(self, status_code: int, code: str, detail: str, headers: Optional[dict] = None):
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail
        self.headers = headers


class SynthesizeRequest(BaseModel):
    text: str = Field(
        ..., max_length=MAX_TEXT_CHARACTERS, description="Text to speak, at most 1,000 characters."
    )
    voice: Optional[str] = Field(
        None, description="Voice id. Defaults to the server's default voice."
    )
    language: Optional[str] = Field(
        None,
        description=(
            "Locale to pick a voice for (es-mx, zh-hans) when 'voice' is not "
            "given. Falls back to the default voice if nothing matches."
        ),
    )
    # A tiny speed (length_scale = voice.config.length_scale / speed) or long
    # per-sentence silence turns a short request into minutes of audio and
    # gigabytes of RAM while the voice lock is held -- an unauthenticated OOM.
    # The bounds keep one request bounded; the engine has its own, wider guards.
    speed: float = Field(
        1.0, ge=0.5, le=2.0, allow_inf_nan=False,
        description="Speed multiplier (0.5-2.0; 1.0 = normal).",
    )
    sentence_silence: float = Field(
        0.2, ge=0, le=1.0, allow_inf_nan=False,
        description="Seconds of silence between sentences (0-1).",
    )


class VoiceDownloadRequest(BaseModel):
    voice_ids: List[str] = Field(
        ..., max_length=MAX_DOWNLOAD_VOICE_IDS, description="Catalogue ids to download."
    )


def addon_manifest_path() -> Path:
    """The add-on's ``addon.json``: beside the environment this interpreter runs in."""
    return Path(sys.prefix).parent / ADDON_MANIFEST_FILE_NAME


def _is_whole_number(value) -> bool:
    """Whether a JSON value is an integer of 0 or more; ``true`` and ``1.0`` are not."""
    is_integer = isinstance(value, int) and not isinstance(value, bool)
    return is_integer and value >= 0


def read_addon_version(path: Path) -> Tuple[Optional[int], Optional[int]]:
    """The add-on version ``1.n`` in ``path`` as ``(addon_version, addon_minor_version)``.

    Each is None when absent or unreadable; the minor is None whenever ``addon_version`` is.
    """
    if not path.is_file():
        return None, None
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError) as error:
        logger.warning("Cannot read the add-on manifest %s: %s", path, error)
        return None, None
    addon_version = data.get("addon_version") if isinstance(data, dict) else None
    if not _is_whole_number(addon_version):
        logger.warning("The add-on manifest %s has no integer addon_version.", path)
        return None, None
    # Every add-on built before the 1.n numbering has no minor, and is 1.0.
    if "addon_minor_version" not in data:
        return addon_version, None
    addon_minor_version = data["addon_minor_version"]
    if not _is_whole_number(addon_minor_version):
        logger.warning(
            "The add-on manifest %s has an addon_minor_version that is not a whole number.", path
        )
        return addon_version, None
    return addon_version, addon_minor_version


def _piper_tts_version() -> Optional[str]:
    try:
        return importlib.metadata.version("piper-tts")
    except importlib.metadata.PackageNotFoundError:
        return None


def _validation_detail(error: RequestValidationError) -> str:
    """One sentence naming each invalid field; never echoes the offending input."""
    messages = []
    for item in error.errors():
        location = ".".join(str(part) for part in item.get("loc", ()) if part != "body")
        message = item.get("msg", "invalid")
        if location:
            message = f"{location}: {message}"
        messages.append(str(message))
    return "; ".join(messages) or "The request is not valid."


def _error_response(status_code: int, code: str, detail: str, headers=None) -> JSONResponse:
    return JSONResponse(
        status_code=status_code, content={"code": code, "detail": detail}, headers=headers
    )


def _text_too_long_detail(error: RequestValidationError, text_limit: int) -> Optional[str]:
    """The ``text_too_long`` sentence when a too-long ``text`` is the only invalid field."""
    items = error.errors()
    if len(items) != 1:
        return None
    item = items[0]
    is_too_long = item.get("type") == "string_too_long"
    is_text = tuple(item.get("loc", ())) == ("body", "text")
    if not (is_too_long and is_text):
        return None
    return f"Text is {len(str(item.get('input', '')))} characters; the limit is {text_limit}."


class _RequestBodyLimit:
    """Refuses a request body over ``limit_in_bytes`` with 413 ``request_too_large``."""

    def __init__(self, app, limit_in_bytes: int):
        self.app = app
        self.limit_in_bytes = limit_in_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        detail = f"The request body is larger than {self.limit_in_bytes} bytes."
        declared_length = Headers(scope=scope).get("content-length", "")
        is_declared_too_large = (
            declared_length.isdigit() and int(declared_length) > self.limit_in_bytes
        )
        if is_declared_too_large:
            response = _error_response(413, _HTTP_ERROR_CODES[413], detail)
            await response(scope, receive, send)
            return
        received_bytes = 0

        async def limited_receive():
            nonlocal received_bytes
            message = await receive()
            if message["type"] == "http.request":
                received_bytes += len(message.get("body", b""))
                if received_bytes > self.limit_in_bytes:
                    # FastAPI hands an HTTP exception raised while reading a body to the handlers.
                    raise StarletteHTTPException(413, detail)
            return message

        await self.app(scope, limited_receive, send)


def _install_error_handlers(app: FastAPI, text_limit: int) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(request: Request, error: ApiError):
        return _error_response(error.status_code, error.code, error.detail, error.headers)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, error: RequestValidationError):
        # The model caps text too; past it the answer stays the contract's 413.
        text_too_long_detail = _text_too_long_detail(error, text_limit)
        if text_too_long_detail:
            return _error_response(413, "text_too_long", text_too_long_detail)
        # The detail is a plain string, so a non-finite float (NaN/inf, which
        # allow_inf_nan=False rejects) in the input cannot break the encoding.
        return _error_response(422, "invalid_request", _validation_detail(error))

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, error: StarletteHTTPException):
        # FastAPI answers 400 for a JSON body that is not UTF-8; the contract says 422.
        if error.status_code == 400:
            return _error_response(422, "invalid_request", "The request body is not valid JSON.")
        code = _HTTP_ERROR_CODES.get(error.status_code, "http_error")
        return _error_response(error.status_code, code, str(error.detail), error.headers)

    @app.exception_handler(Exception)
    async def _unexpected_error(request: Request, error: Exception):
        logger.exception("Unexpected fault answering %s", request.url.path)
        detail = "An unexpected fault occurred in the service."
        return _error_response(500, "internal_error", detail)


def _synthesis_error(error: Exception) -> ApiError:
    """The v1 error reply for an exception raised while synthesizing."""
    message = str(error)
    if isinstance(error, UnknownVoiceError):
        return ApiError(404, "unknown_voice", message)
    if isinstance(error, VoiceNotInstalledError):
        return ApiError(409, "voice_not_installed", message)
    if isinstance(error, VoiceUnavailableError):
        return ApiError(409, "voice_unavailable", message)
    if isinstance(error, WorkerCrashedError):
        return ApiError(503, "worker_crashed", message)
    if isinstance(error, WorkerTimeoutError):
        return ApiError(503, "worker_timeout", message)
    if isinstance(error, SynthesisUnavailableError):
        return ApiError(501, "synthesis_unavailable", message)
    return ApiError(500, "synthesis_failed", message)


def create_app(settings: Optional[Settings] = None, engine=None) -> FastAPI:
    """Build the service; ``engine`` replaces the one ``alerts._build_engine`` would build."""
    settings = settings or load_settings()
    if settings.extra_manifest:
        logger.warning(
            "SYSCON_TTS_EXTRA_MANIFEST (%s) is ignored: the HTTP service offers "
            "catalogued voices only.", settings.extra_manifest,
        )
    if not settings.worker_isolation:
        logger.warning(
            "SYSCON_TTS_WORKER_ISOLATION=0 is ignored: the HTTP service always "
            "synthesizes in the isolated worker."
        )
    settings = dataclasses.replace(
        settings, extra_manifest=None, voice_discovery=False, worker_isolation=True
    )
    registry = VoiceRegistry.from_settings(settings)
    engine = engine or _build_engine(settings, registry)
    downloads = download.DownloadQueue(settings.voices_dir)
    addon_version, addon_minor_version = read_addon_version(addon_manifest_path())

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        # A download killed with an earlier service leaves its partial file behind.
        tempfiles.sweep_stale(settings.voices_dir)
        # Hash the Chinese support files and every installed voice once now, so
        # the first /health and /voices answer from the hash cache rather than
        # hashing well over a gigabyte inside a caller's short timeout.
        chinese_problem = chinese_support_problem(registry.chinese_support, settings.data_dir)
        if chinese_problem:
            logger.warning("Chinese voices are unavailable: %s", chinese_problem)
        installed_count = sum(registry.is_installed(profile) for profile in registry.all())
        logger.info("%d catalogued voices are installed", installed_count)
        # /health reports whether Piper loads; importing it now keeps that out of the first call.
        if not piper_available():
            logger.warning("%s", piper_unavailable_reason())
        try:
            yield
        finally:
            close_engine = getattr(app.state.engine, "close", None)
            if close_engine is not None:
                close_engine()

    app = FastAPI(
        title="Syscon TTS",
        version=__version__,
        description="Offline text-to-speech service, HTTP API version 1.",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.registry = registry
    app.state.engine = engine
    app.state.downloads = downloads
    # SYSCON_TTS_MAX_CHARS may lower the contract's ceiling, never raise it.
    text_limit = min(settings.max_text_chars, MAX_TEXT_CHARACTERS)
    _install_error_handlers(app, text_limit)
    app.add_middleware(_RequestBodyLimit, limit_in_bytes=MAX_REQUEST_BODY_BYTES)
    # Synthesis is CPU-bound and each request's memory grows with its text, so
    # a burst of concurrent /synthesize calls can stack gigabytes while they
    # queue on the engine's lock. FastAPI runs these sync endpoints in a
    # threadpool, so without a gate they all enter at once. Admit a bounded
    # number and shed the rest with 503 instead of letting the box OOM. The
    # worker runs one synthesis at a time, so with it only one is admitted: a
    # second would wait on its lock instead of getting the promised "busy".
    admitted_count = max(1, settings.max_concurrent_synthesis)
    if isinstance(engine, WorkerEngine):
        admitted_count = 1
    gate = threading.BoundedSemaphore(admitted_count)

    def unavailable_reason(profile: VoiceProfile, piper_problem, chinese_problem) -> Optional[str]:
        """Why ``profile`` cannot be spoken on this host, or None."""
        if profile.requires_license_review:
            return HELD_VOICE_REASON
        if piper_problem:
            return piper_problem
        if primary_language(profile.language) == "zh":
            return chinese_problem
        return None

    def voice_problems():
        """The host-wide reasons a voice may be unavailable: Piper, then Chinese support."""
        piper_problem = None if piper_available() else piper_unavailable_reason()
        chinese_problem = chinese_support_problem(registry.chinese_support, settings.data_dir)
        return piper_problem, chinese_problem

    def voice_dictionary(profile: VoiceProfile, piper_problem, chinese_problem) -> dict:
        is_installed = registry.is_installed(profile)
        download_status, download_error = downloads.status(profile.id, is_installed)
        return {
            "id": profile.id,
            "language": profile.language,
            "name": profile.name,
            "license": profile.license,
            "lineage": profile.lineage,
            "requires_license_review": profile.requires_license_review,
            "speaker_id": profile.speaker_id,
            "review_status": profile.review_status,
            "is_shown_by_default": profile.is_shown_by_default,
            "is_language_default": profile.is_language_default,
            "is_installed": is_installed,
            "unavailable_reason": unavailable_reason(profile, piper_problem, chinese_problem),
            "download_status": download_status,
            "download_error": download_error,
        }

    @app.get("/")
    def info():
        return {
            "service": "Syscon TTS",
            "version": __version__,
            "api_version": API_VERSION,
            "engine": "piper",
            "default_voice": settings.default_voice,
            "endpoints": ["/health", "/voices", "/synthesize", "/voices/download"],
        }

    @app.get("/health")
    def health():
        piper_problem, chinese_problem = voice_problems()
        installed = [profile for profile in registry.all() if registry.is_installed(profile)]
        installed_reasons = {
            unavailable_reason(profile, piper_problem, chinese_problem) for profile in installed
        }
        reason = piper_problem
        is_speakable = None in installed_reasons
        if reason is None and not is_speakable:
            reason = (
                "No voice is installed that the service can speak; install one "
                "with POST /voices/download or an offline import."
            )
            # Every installed voice unavailable for one reason (Chinese support, say): name it.
            if len(installed_reasons) == 1:
                reason = installed_reasons.pop()
        body = {
            "status": "unavailable" if reason else "ok",
            "unavailable_reason": reason,
            "api_version": API_VERSION,
            "syscon_tts_version": __version__,
            "piper_tts_version": _piper_tts_version(),
            "engine_license": ENGINE_LICENSE,
            "voices_total": len(registry.all()),
            "voices_installed": len(installed),
        }
        if addon_version is not None:
            body["addon_version"] = addon_version
        if addon_minor_version is not None:
            body["addon_minor_version"] = addon_minor_version
        return body

    @app.get("/voices")
    def list_voices(language: Optional[str] = None):
        profiles = registry.for_language(language) if language else registry.all()
        piper_problem, chinese_problem = voice_problems()
        return {
            "default_voice": settings.default_voice,
            "voices": [
                voice_dictionary(profile, piper_problem, chinese_problem)
                for profile in profiles
            ],
        }

    @app.post("/synthesize")
    def synthesize(request_body: SynthesizeRequest):
        text = request_body.text
        if len(text) > text_limit:
            raise ApiError(
                413, "text_too_long",
                f"Text is {len(text)} characters; the limit is {text_limit}.",
            )
        if not text.strip():
            raise ApiError(400, "empty_text", "Text must not be empty.")
        voice_id = resolve_voice_id(
            registry, settings, request_body.voice, request_body.language
        )
        try:
            profile = registry.get(voice_id)
        except UnknownVoiceError as error:
            raise ApiError(404, "unknown_voice", str(error)) from error
        if profile.requires_license_review:
            raise ApiError(
                409, "voice_held",
                f"Voice '{voice_id}' is held for license review; the service will not speak it.",
            )
        if not gate.acquire(blocking=False):
            raise ApiError(
                503, "busy", "The synthesizer is busy; retry shortly.", {"Retry-After": "1"}
            )
        try:
            audio = engine.synthesize_wav(
                text, voice_id, speed=request_body.speed,
                sentence_silence=request_body.sentence_silence,
            )
        except (SynthesisError, VoiceError) as error:
            raise _synthesis_error(error) from error
        finally:
            gate.release()

        return Response(
            content=audio,
            media_type="audio/wav",
            headers={
                "Content-Disposition": 'attachment; filename="speech.wav"',
                "X-Voice": voice_id,
            },
        )

    @app.post("/voices/download", status_code=202)
    def download_voices(request_body: VoiceDownloadRequest):
        voice_ids = request_body.voice_ids
        unknown_ids = [voice_id for voice_id in voice_ids if not registry.has(voice_id)]
        if unknown_ids:
            raise ApiError(
                409, "unknown_voice",
                f"Not in the voice catalogue: {', '.join(unknown_ids)}. Nothing was queued.",
            )
        profiles = [registry.get(voice_id) for voice_id in voice_ids]
        held_ids = [profile.id for profile in profiles if profile.requires_license_review]
        if held_ids:
            raise ApiError(
                409, "voice_held",
                f"Held for license review: {', '.join(held_ids)}. Nothing was queued.",
            )
        missing = [profile for profile in profiles if not registry.is_installed(profile)]
        pending_profiles = downloads.pending_profiles()
        pending_ids = {profile.id for profile in pending_profiles}
        new_profiles = [profile for profile in missing if profile.id not in pending_ids]
        # A request that queues nothing new needs no space: a download already running has
        # written part of its file, so counting it again here would refuse a no-op.
        if new_profiles:
            try:
                # Voices an earlier request queued will take their space first.
                download.check_free_space(
                    new_profiles, settings.voices_dir, pending_profiles=pending_profiles
                )
            except download.InsufficientDiskSpaceError as error:
                raise ApiError(507, "insufficient_disk_space", str(error)) from error
        # Reported as queued even if the background thread has already picked
        # it up, so the reply does not race the download.
        queued_ids = {profile.id for profile in downloads.submit(missing)}
        voices = []
        for profile in profiles:
            if profile.id in queued_ids:
                download_status = download.DOWNLOAD_STATUS_QUEUED
            else:
                is_installed = registry.is_installed(profile)
                download_status = downloads.status(profile.id, is_installed)[0]
            voices.append({"id": profile.id, "download_status": download_status})
        return {"voices": voices}

    return app


# Importing this module builds nothing, so a bad manifest path cannot fail the
# import; ``uvicorn syscon_tts.api:app`` still works, building the app on first access.
_default_app: Optional[FastAPI] = None


def __getattr__(name: str):
    """Build the default ``app`` lazily, for ``uvicorn syscon_tts.api:app``."""
    global _default_app
    if name == "app":
        if _default_app is None:
            _default_app = create_app()
        return _default_app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
