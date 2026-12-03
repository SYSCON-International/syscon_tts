"""Syscon TTS - offline Piper text-to-speech: an HTTP service, a CLI and a small library.

PlantStar uses only the HTTP service (``docs/HTTP_API.md``); importing this never loads Piper.
"""

from ._version import __version__
from .alerts import (
    AlertAudio,
    AlertSynthesizer,
    AlertTextTooLongError,
    AlertWriteError,
    InvalidAlertNameError,
    alert_file_name,
    ensure_alert_wav,
    resolve_voice_id,
    sanitize_file_name,
)
from .config import Settings, load_settings
from .download import (
    DownloadError,
    IntegrityError,
    LicenseReviewRequired,
    download_voices,
)
from .engine import (
    SynthesisError,
    SynthesisUnavailableError,
    SynthesizerClosedError,
    TTSEngine,
    piper_available,
)
from .errors import SysconTTSError
from .voices import (
    UnknownVoiceError,
    VoiceError,
    VoiceNotInstalledError,
    VoiceProfile,
    VoiceRegistry,
    normalize_language,
)
from .worker import WorkerEngine

# __version__ comes from ._version (imported above), which pyproject.toml also
# reads -- one source, no drift. See src/syscon_tts/_version.py.

__all__ = [
    "AlertAudio",
    "AlertSynthesizer",
    "AlertTextTooLongError",
    "AlertWriteError",
    "DownloadError",
    "IntegrityError",
    "InvalidAlertNameError",
    "LicenseReviewRequired",
    "Settings",
    "SynthesisError",
    "SynthesisUnavailableError",
    "SynthesizerClosedError",
    "SysconTTSError",
    "TTSEngine",
    "UnknownVoiceError",
    "VoiceError",
    "VoiceNotInstalledError",
    "VoiceProfile",
    "VoiceRegistry",
    "WorkerEngine",
    "__version__",
    "alert_file_name",
    "download_voices",
    "ensure_alert_wav",
    "load_settings",
    "normalize_language",
    "piper_available",
    "resolve_voice_id",
    "sanitize_file_name",
]
