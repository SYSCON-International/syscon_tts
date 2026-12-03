"""Piper TTS engine (piper-tts 1.8.0): lazy loading into a bounded cache keyed by model file.

Piper is imported only when synthesis starts; Chinese voices are built only from checked files.
"""

from __future__ import annotations

import importlib
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import wave
from collections import OrderedDict
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .config import DEFAULT_MAX_LOADED_VOICES, default_data_dir
from .errors import SysconTTSError
from .voices import (
    HUGGINGFACE_DIRECTORY_NAME,
    VoiceNotInstalledError,
    VoiceProfile,
    VoiceRegistry,
    VoiceUnavailableError,
    chinese_support_problem,
    primary_language,
)

logger = logging.getLogger(__name__)

#: Bounds on synthesis parameters, as a backstop against a request that asks
#: for far more audio than any announcement needs. The HTTP layer applies its
#: own (tighter) limits; these protect the library and CLI paths as well.
#: Wider than the HTTP bounds so a deliberate CLI render is not over-restricted.
MIN_SPEED = 0.25
MAX_SPEED = 4.0
MAX_SENTENCE_SILENCE = 5.0

#: Piper's phoneme type for voices that go through the g2pW Chinese phonemizer.
PINYIN_PHONEME_TYPE = "pinyin"

#: Piper's model file inside the g2pW directory; its absence means not installed.
G2PW_MODEL_FILE_NAME = "g2pw.onnx"

#: Piper's audio chunks are 16-bit samples.
SAMPLE_WIDTH_IN_BYTES = 2

#: What identifies a file on disk for the model cache: device, inode, size and mtime.
FileSignature = Tuple[int, int, int, int]


def _file_signature(path: Path) -> Optional[FileSignature]:
    """The file's identity on disk, or None when it cannot be read."""
    try:
        status = Path(path).stat()
    except OSError:
        return None
    return (status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns)


class SynthesisError(SysconTTSError):
    """Raised when audio synthesis fails."""


class SynthesizerClosedError(SynthesisError):
    """Raised when a closed engine or :class:`AlertSynthesizer` must synthesize.

    Not a fault in the text or the voice: the caller fetched a synthesizer
    that was then replaced and closed. Retry on the current one.
    """


class SynthesisUnavailableError(SynthesisError):
    """Raised when Piper is not usable on this machine.

    This is the expected condition on Windows and macOS. Callers that only
    need to *replay* previously generated audio should catch this and fall
    back to their cache rather than treating it as a hard failure.
    """


def piper_available() -> bool:
    """True if Piper and its compiled espeak-ng bridge can be imported on this machine."""
    try:
        import piper  # noqa: F401

        # Importing piper does not load the bridge, so a broken espeak-ng would pass unseen.
        import piper.espeakbridge  # noqa: F401
    except Exception:
        return False
    return True


def piper_unavailable_reason() -> str:
    """Explain, in operator terms, why Piper cannot be used here."""
    return (
        "Piper speech synthesis is unavailable: the 'piper-tts' package or its "
        "compiled espeak-ng could not be imported. Reinstall syscon-tts with pip; "
        "it depends on piper-tts 1.8.0, which publishes wheels for Linux, Windows "
        "and macOS on Python 3.9 and later."
    )


def _check_g2pw_present(model_dir) -> None:
    """Replacement for Piper's g2pW download: checks the model is there, never fetches it."""
    model_path = Path(model_dir) / G2PW_MODEL_FILE_NAME
    if not model_path.is_file():
        raise VoiceUnavailableError(
            f"Chinese support is not installed: {model_path} is missing, and the "
            "service never downloads it."
        )


def _write_sentences(wav_file, voice, text, synthesis_config, sentence_silence) -> None:
    """Write Piper's sentence chunks as 16-bit mono WAV, ``sentence_silence`` seconds apart.

    Piper 1.8 yields one chunk per sentence at the voice's rate and dropped its own silence option.
    """
    sample_rate = voice.config.sample_rate
    wav_file.setframerate(sample_rate)
    wav_file.setsampwidth(SAMPLE_WIDTH_IN_BYTES)
    wav_file.setnchannels(1)
    silence = bytes(SAMPLE_WIDTH_IN_BYTES * int(sample_rate * sentence_silence))
    is_first_chunk = True
    for chunk in voice.synthesize(text, syn_config=synthesis_config):
        if not is_first_chunk:
            wav_file.writeframes(silence)
        wav_file.writeframes(chunk.audio_int16_bytes)
        is_first_chunk = False


def _use_checked_tokenizer(data_dir: Path) -> None:
    """Point Hugging Face at the checked tokenizer copy in ``data_dir``, with the network off."""
    huggingface_home = Path(data_dir) / HUGGINGFACE_DIRECTORY_NAME
    hub_cache = huggingface_home / "hub"
    os.environ["HF_HOME"] = str(huggingface_home)
    # HF_HUB_CACHE outranks HF_HOME, so it is pinned too.
    os.environ["HF_HUB_CACHE"] = str(hub_cache)
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    # huggingface_hub reads these once, at import, so one imported earlier keeps its old values.
    constants = sys.modules.get("huggingface_hub.constants")
    if constants is None:
        return
    configured_cache = Path(str(getattr(constants, "HF_HUB_CACHE", ""))).resolve()
    is_checked_cache = configured_cache == hub_cache.resolve()
    is_offline = bool(getattr(constants, "HF_HUB_OFFLINE", False))
    if not (is_checked_cache and is_offline):
        raise VoiceUnavailableError(
            "Chinese support is unavailable: Hugging Face was loaded before the "
            f"tokenizer could be pinned to {hub_cache} offline."
        )


# Unguarded, Piper's g2pW path downloads an archive from an unpinned URL on first
# use and runs its config.py, so the download is replaced by a check that never fetches.
def _guard_chinese_downloads() -> None:
    """Swap Piper's g2pW download function for :func:`_check_g2pw_present`."""
    try:
        phonemize_chinese = importlib.import_module("piper.phonemize_chinese")
    except Exception as error:
        raise VoiceUnavailableError(
            f"Chinese support is not installed: Piper's Chinese phonemizer cannot "
            f"be loaded ({error}). It needs the piper-tts 'zh' extra."
        ) from error
    phonemize_chinese.download_model = _check_g2pw_present


class TTSEngine:
    def __init__(
        self,
        registry: VoiceRegistry,
        max_loaded_voices: int = DEFAULT_MAX_LOADED_VOICES,
        threads: Optional[int] = None,
        data_dir: Optional[Path] = None,
    ):
        self._registry = registry
        self._max_loaded = max(1, int(max_loaded_voices))
        self._threads = int(threads) if threads else None
        # Piper's download_dir: g2pW lives here. Never the current directory.
        self._data_dir = Path(data_dir) if data_dir else default_data_dir()
        # Keyed by model file, least-recently-used first, so eviction pops from
        # the front and speakers of one model share it. Loading and synthesis
        # are serialized per model: a PiperVoice is not documented as re-entrant.
        self._loaded: OrderedDict[str, object] = OrderedDict()
        # The model and config signatures each cached model was loaded from. A
        # file replaced since (an offline import) evicts the model.
        self._loaded_signatures: Dict[str, Tuple] = {}
        self._model_locks: Dict[str, threading.Lock] = {}
        # Guards the maps above -- never held while loading or speaking.
        self._lock = threading.Lock()

    # -- model loading -----------------------------------------------------

    def _model_lock(self, model_file_name: str) -> threading.Lock:
        with self._lock:
            lock = self._model_locks.get(model_file_name)
            if lock is None:
                lock = threading.Lock()
                self._model_locks[model_file_name] = lock
            return lock

    def _cached(self, model_file_name: str, signature: Optional[Tuple] = None):
        """The loaded model, or None; one loaded from files that have since changed is evicted."""
        with self._lock:
            voice = self._loaded.get(model_file_name)
            if voice is None:
                return None
            is_stale = (
                signature is not None
                and self._loaded_signatures.get(model_file_name) != signature
            )
            if is_stale:
                del self._loaded[model_file_name]
                self._loaded_signatures.pop(model_file_name, None)
                logger.info("Evicted model %s: its files changed on disk", model_file_name)
                return None
            self._loaded.move_to_end(model_file_name)
            return voice

    def _remember(self, model_file_name: str, voice, signature: Tuple) -> None:
        with self._lock:
            self._loaded[model_file_name] = voice
            self._loaded_signatures[model_file_name] = signature
            self._loaded.move_to_end(model_file_name)
            while len(self._loaded) > self._max_loaded:
                # Dropping a model another thread is mid-synthesis with is
                # safe: that thread holds its own reference, and the memory is
                # reclaimed once it finishes.
                evicted, _ = self._loaded.popitem(last=False)
                self._loaded_signatures.pop(evicted, None)
                logger.info(
                    "Evicted model %s (max_loaded_voices=%d)",
                    evicted, self._max_loaded,
                )

    def _files_signature(self, profile: VoiceProfile) -> Tuple:
        model_path = self._registry.model_path(profile)
        config_path = self._registry.config_path(profile)
        return (_file_signature(model_path), _file_signature(config_path))

    def _load_voice(self, profile: VoiceProfile):
        # Taken before the files are verified, so a change during loading is
        # caught as stale on the next call rather than cached as current.
        signature = self._files_signature(profile)
        cached = self._cached(profile.model, signature)
        if cached is not None:
            return cached

        # One loader per model; a second caller waits rather than loading a
        # duplicate 60 MB model.
        with self._model_lock(profile.model):
            cached = self._cached(profile.model, signature)
            if cached is not None:
                return cached

            # Check the engine before the models. If Piper cannot run here,
            # downloading voices would not help, so reporting "voice not
            # installed" first would send the operator down a dead end.
            try:
                from piper import PiperVoice  # imported lazily
            except Exception as exc:
                raise SynthesisUnavailableError(piper_unavailable_reason()) from exc

            model_path = self._registry.model_path(profile)
            config_path = self._registry.config_path(profile)
            # A file that does not match its catalogue checksum is not loaded.
            not_installed_reason = self._registry.not_installed_reason(profile)
            if not_installed_reason:
                raise VoiceNotInstalledError(
                    f"{not_installed_reason} Run 'syscon-tts download-voices "
                    f"{profile.id}' to fetch it."
                )

            started = time.monotonic()
            try:
                with open(config_path, encoding="utf-8") as handle:
                    config_dictionary = json.load(handle)
                if self._is_chinese(profile, config_dictionary):
                    self._check_chinese_support()
                voice = self._open_voice(PiperVoice, model_path, config_dictionary)
            except SysconTTSError:
                raise
            except Exception as exc:
                # A corrupt or partial model (onnxruntime InvalidProtobuf), a
                # malformed config (JSONDecodeError, KeyError) or a bad
                # dropped-in voice must surface as our documented error, not a
                # raw library exception -- callers are told `except
                # SysconTTSError` is enough.
                logger.exception("Could not load voice %s", profile.id)
                raise SynthesisError(
                    f"Could not load voice '{profile.id}' from {model_path.name}: "
                    f"{exc}. The model or its config may be corrupt or "
                    f"incomplete; re-fetch it with 'syscon-tts download-voices "
                    f"--force {profile.id}'."
                ) from exc
            logger.info(
                "Loaded voice %s in %.2fs (threads=%s)",
                profile.id, time.monotonic() - started, self._threads or "default",
            )

        self._remember(profile.model, voice, signature)
        return voice

    @staticmethod
    def _is_chinese(profile: VoiceProfile, config_dictionary) -> bool:
        """True for a voice that goes through Piper's g2pW Chinese phonemizer."""
        is_pinyin = False
        if isinstance(config_dictionary, dict):
            is_pinyin = config_dictionary.get("phoneme_type") == PINYIN_PHONEME_TYPE
        return is_pinyin or primary_language(profile.language) == "zh"

    def _check_chinese_support(self) -> None:
        """Refuse a Chinese voice unless its files check out; then pin it to them, offline."""
        problem = chinese_support_problem(self._registry.chinese_support, self._data_dir)
        if problem:
            raise VoiceUnavailableError(problem)
        # Piper imports g2pW/config.py as a module; a written __pycache__ there
        # would be an unrecorded file that turns Chinese off at the next check.
        sys.dont_write_bytecode = True
        _use_checked_tokenizer(self._data_dir)
        _guard_chinese_downloads()

    def _open_voice(self, piper_voice, model_path, config_dictionary):
        """Build a ``PiperVoice`` with our own onnxruntime session options.

        ``PiperVoice.load`` passes a default ``SessionOptions()``, so it offers no thread cap.
        """
        import onnxruntime
        from piper.config import PiperConfig

        options = onnxruntime.SessionOptions()
        if self._threads:
            options.intra_op_num_threads = self._threads
            options.inter_op_num_threads = 1
        config = PiperConfig.from_dict(config_dictionary)
        session = onnxruntime.InferenceSession(
            str(model_path),
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )
        return piper_voice(session=session, config=config, download_dir=self._data_dir)

    @property
    def threads(self) -> Optional[int]:
        """The per-synthesis thread cap, or None for onnxruntime's default."""
        return self._threads

    def preload(self, voice_id: str) -> None:
        """Force a voice to load now (useful at startup)."""
        self._load_voice(self._registry.get(voice_id))

    def loaded_voice_ids(self) -> List[str]:
        """Voices whose models are resident, least recently used model first."""
        with self._lock:
            loaded_models = list(self._loaded)
        profiles = self._registry.all()
        return [
            profile.id
            for model_file_name in loaded_models
            for profile in profiles
            if profile.model == model_file_name
        ]

    # -- synthesis ---------------------------------------------------------

    def synthesize_wav(
        self,
        text: str,
        voice_id: str,
        speed: float = 1.0,
        sentence_silence: float = 0.2,
    ) -> bytes:
        """Render ``text`` to WAV bytes, with ``sentence_silence`` seconds between sentences.

        ``speed`` is a multiplier (2.0 = twice as fast): ``voice.config.length_scale / speed``.
        """
        if not text or not text.strip():
            raise SynthesisError("Text is empty.")
        # Bounds, not just speed > 0: length_scale is
        # voice.config.length_scale / speed, so a near-zero speed (or a large
        # per-sentence silence) turns a short request into minutes of audio and
        # gigabytes of RAM while the voice lock is held.
        # The HTTP layer rejects these too (api.py); this guards every caller,
        # including the CLI and the library.
        if not MIN_SPEED <= speed <= MAX_SPEED:
            raise SynthesisError(
                f"Speed must be between {MIN_SPEED} and {MAX_SPEED} (got {speed})."
            )
        if not 0 <= sentence_silence <= MAX_SENTENCE_SILENCE:
            raise SynthesisError(
                f"sentence_silence must be between 0 and {MAX_SENTENCE_SILENCE} "
                f"seconds (got {sentence_silence})."
            )

        profile = self._registry.get(voice_id)
        voice = self._load_voice(profile)
        from piper import SynthesisConfig  # imported lazily, like PiperVoice

        # A SynthesisConfig length_scale replaces the voice's own, so the
        # voice's pacing is scaled rather than reset to 1.
        synthesis_config = SynthesisConfig(
            speaker_id=profile.speaker_id,
            length_scale=voice.config.length_scale / speed,
        )

        buffer = io.BytesIO()
        try:
            # Serialize per model: concurrent synthesis on one model has no
            # documented guarantee, and parallel CPU burn is not a win here.
            with self._model_lock(profile.model):
                started = time.monotonic()
                with wave.open(buffer, "wb") as wav_file:
                    _write_sentences(
                        wav_file, voice, text, synthesis_config, sentence_silence
                    )
        except SysconTTSError:
            raise
        except Exception as exc:  # pragma: no cover - piper runtime failure
            logger.exception("Synthesis failed with voice %s", profile.id)
            raise SynthesisError(f"Synthesis failed: {exc}") from exc
        logger.info(
            "Synthesized %d chars with %s in %.2fs",
            len(text), profile.id, time.monotonic() - started,
        )
        return buffer.getvalue()

    def synthesize(
        self,
        text: str,
        voice_id: str,
        fmt: str = "wav",
        speed: float = 1.0,
        sentence_silence: float = 0.2,
    ) -> tuple[bytes, str]:
        """Render ``text`` and return ``(audio_bytes, media_type)``.

        Supported ``fmt`` values: ``wav`` (always) and ``mp3`` (requires
        ``ffmpeg`` on the host).
        """
        fmt = fmt.lower()
        if fmt not in ("wav", "mp3"):
            raise SynthesisError(f"Unsupported format '{fmt}'. Use 'wav' or 'mp3'.")
        wav_bytes = self.synthesize_wav(text, voice_id, speed, sentence_silence)
        if fmt == "wav":
            return wav_bytes, "audio/wav"
        return self._wav_to_mp3(wav_bytes), "audio/mpeg"

    @staticmethod
    def _wav_to_mp3(wav_bytes: bytes) -> bytes:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise SynthesisError(
                "MP3 output requires 'ffmpeg', which was not found on PATH. "
                "Install ffmpeg or request WAV output."
            )
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error",
             "-f", "wav", "-i", "pipe:0", "-f", "mp3", "pipe:1"],
            input=wav_bytes,
            capture_output=True,
        )
        if proc.returncode != 0:
            raise SynthesisError(
                f"ffmpeg conversion failed: {proc.stderr.decode('utf-8', 'replace')}"
            )
        return proc.stdout
