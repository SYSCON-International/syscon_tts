"""Process isolation for Piper synthesis: an espeak-ng fault kills the worker, not the caller.

A crash becomes :class:`WorkerCrashedError`; a root caller drops the worker to ``worker_user``.
"""

from __future__ import annotations

import collections
import io
import json
import logging
import os
import queue
import signal
import struct
import subprocess
import sys
import threading
import time
import wave
from typing import List, Optional

from .config import Settings
from .engine import (
    SynthesisError,
    SynthesisUnavailableError,
    SynthesizerClosedError,
    TTSEngine,
)
from .errors import SysconTTSError
from .voices import (
    UnknownVoiceError,
    VoiceError,
    VoiceNotInstalledError,
    VoiceRegistry,
    VoiceUnavailableError,
)

logger = logging.getLogger(__name__)

# Why a fresh interpreter (``python -I _worker_entry.py`` under Popen) and not
# multiprocessing: "spawn" re-imports the embedder's __main__, so a module-level
# django.setup() there would re-run in the worker, as root on a root host; and
# forking a multithreaded process that holds onnxruntime's thread pool deadlocks.
# The worker builds its own TTSEngine, so loaded models stay resident across requests.
#
# Privilege: a root caller drops the worker to worker_user at exec (Popen user/group),
# before any of this package runs in it. The worker only reads voice models; the
# caller writes the audio.
#
# Why replies are never unpickled: the worker runs espeak-ng on untrusted text, so it
# is the process most likely to be corrupted. Frames are length-prefixed JSON or raw
# audio, decoded with json.loads into a fixed whitelist of error classes and capped in
# size; a worker that hangs instead is killed after worker_timeout.
#
# Concurrency: one worker, one request at a time, serialized by the caller's lock.


class WorkerCrashedError(SynthesisError):
    """The synthesis worker died or sent garbage mid-request; a retry gets a fresh one."""


class WorkerTimeoutError(SynthesisError):
    """The synthesis worker did not answer within its deadline and was stopped."""


#: Errors the worker may raise that the caller must see as themselves rather
#: than as a generic failure (``ensure``, the CLI and the HTTP service branch on
#: these). Anything not listed is rebuilt as :class:`SynthesisError`.
_ERROR_CLASSES = {
    cls.__name__: cls
    for cls in (
        SynthesisUnavailableError,
        SynthesisError,
        VoiceNotInstalledError,
        VoiceUnavailableError,
        UnknownVoiceError,
        VoiceError,
        SysconTTSError,
    )
}

#: Largest frame accepted in either direction, a guard against a compromised
#: worker forcing an unbounded allocation in the root parent. A 1000-character
#: alert (``max_alert_chars``) renders to a few MB of WAV; 64 MB is far past any
#: real announcement, and a frame over it is treated as a crash.
_MAX_FRAME = 64 * 1024 * 1024

# Reply tags: the first byte of every worker->caller frame says how to read the
# rest, so the caller never has to unpickle to find out.
_TAG_OK_BYTES = b"O"  # payload is raw audio bytes (synthesize)
_TAG_OK_JSON = b"J"   # payload is a JSON value (loaded_voice_ids list, or null)
_TAG_ERR = b"E"       # payload is JSON [class_name, message]; a known failure
_TAG_FATAL = b"F"     # payload is a UTF-8 message; the worker is giving up

#: 4-byte big-endian length prefix on every frame.
_LEN = struct.Struct(">I")

#: Internal diagnostics. When ``SYSCON_TTS_WORKER_SELFTEST=1`` is set, a
#: synthesis request for one of these exact texts makes the worker behave the
#: way a native fault would -- :data:`_CRASH_SENTINEL` aborts (a segfault),
#: :data:`_HANG_SENTINEL` blocks forever (an espeak-ng infinite loop) -- or
#: succeed without Piper: :data:`_SILENCE_SENTINEL` answers a short silent WAV.
#: They let the isolation and the timeouts be verified on a host without Piper
#: (and in CI on every platform). Never set in production; no sentinel can occur
#: in real alert text, which is validated Unicode without NULs.
_CRASH_SENTINEL = "\x00syscon-tts-selftest-crash\x00"
_HANG_SENTINEL = "\x00syscon-tts-selftest-hang\x00"
_SILENCE_SENTINEL = "\x00syscon-tts-selftest-silence\x00"

#: With the self-test on, seconds the worker waits before answering its first
#: request, standing in for a cold load.
_SELFTEST_FIRST_REQUEST_SECONDS_VARIABLE = "SYSCON_TTS_WORKER_SELFTEST_FIRST_REQUEST_SECONDS"

#: Seconds the caller waits for a request that pays a cold load: a newly started
#: worker's first reply (the Piper and onnxruntime imports), and a voice's first
#: synthesis in that worker (hashing and loading the model, and for a Chinese
#: voice the g2pW model and tokenizer, which Piper builds on first use). Other
#: requests wait ``worker_timeout``.
FIRST_LOAD_TIMEOUT = 60.0


# -- framing ------------------------------------------------------------------


def _write_frame(stream, data: bytes) -> None:
    """Write one length-prefixed frame and flush it."""
    stream.write(_LEN.pack(len(data)))
    stream.write(data)
    stream.flush()


def _read_exact(stream, n: int) -> bytes:
    """Read exactly ``n`` bytes, or raise ``EOFError`` if the stream ends."""
    chunks = []
    remaining = n
    while remaining:
        chunk = stream.read(remaining)
        if not chunk:
            raise EOFError
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _read_frame(stream, maxlen: int = _MAX_FRAME) -> bytes:
    """Read one length-prefixed frame. Raises ``EOFError`` or ``OSError``."""
    (length,) = _LEN.unpack(_read_exact(stream, _LEN.size))
    if length > maxlen:
        raise OSError(f"frame of {length} bytes exceeds the {maxlen}-byte limit")
    return _read_exact(stream, length)


# -- worker side (runs in the spawned interpreter) ----------------------------


def _selftest_silence() -> bytes:
    """A tenth of a second of 16-bit mono silence, the silence sentinel's answer."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(22050)
        wav_file.writeframes(bytes(2 * 2205))
    return buffer.getvalue()


def _selftest_first_request_seconds() -> float:
    """The self-test's stand-in for a cold load, in seconds; 0 when unset or not a number."""
    try:
        return max(0.0, float(os.environ.get(_SELFTEST_FIRST_REQUEST_SECONDS_VARIABLE, "0")))
    except ValueError:
        return 0.0


def _serve(settings: Settings, read_stream, write_stream) -> None:
    """Serve synthesis requests until the request stream closes.

    Runs in the spawned child (launched by :mod:`syscon_tts._worker_entry`).
    Builds the engine once and reuses it, so voice models load at most once per
    worker lifetime. Privilege was already dropped by the parent's exec.
    """
    selftest = os.environ.get("SYSCON_TTS_WORKER_SELFTEST") == "1"
    first_request_delay = _selftest_first_request_seconds() if selftest else 0.0
    is_first_request = True
    engine: Optional[TTSEngine] = None

    def _engine() -> TTSEngine:
        nonlocal engine
        if engine is None:
            registry = VoiceRegistry.from_settings(settings)
            engine = TTSEngine(
                registry,
                settings.max_loaded_voices,
                threads=settings.threads,
                data_dir=settings.data_dir,
            )
        return engine

    def _reply(tag: bytes, payload: bytes) -> None:
        _write_frame(write_stream, tag + payload)

    def _reply_ok_json(value) -> None:
        _reply(_TAG_OK_JSON, json.dumps(value).encode("utf-8"))

    def _reply_error(exc: BaseException) -> None:
        _reply(_TAG_ERR, json.dumps([type(exc).__name__, str(exc)]).encode("utf-8"))

    while True:
        try:
            raw = _read_frame(read_stream)
        except EOFError:
            return  # caller closed the pipe; shut down quietly
        except OSError:  # pragma: no cover - corrupt frame
            _reply(_TAG_FATAL, b"Malformed request frame.")
            return

        try:
            request = json.loads(raw)
        except ValueError:  # pragma: no cover - corrupt frame
            _reply(_TAG_FATAL, b"Malformed request frame.")
            return

        op = request[0] if request else None
        if op == "stop":
            return
        if is_first_request:
            is_first_request = False
            time.sleep(first_request_delay)

        if op == "synthesize":
            _, text, voice_id, speed, sentence_silence = request
            # Checked before the engine is touched, so the fault can be
            # exercised on a host without Piper.
            if selftest and text == _CRASH_SENTINEL:
                os.abort()
            if selftest and text == _HANG_SENTINEL:
                threading.Event().wait()  # block forever, no busy loop
            if selftest and text == _SILENCE_SENTINEL:
                _reply(_TAG_OK_BYTES, _selftest_silence())
                continue
            try:
                audio = _engine().synthesize_wav(
                    text, voice_id, speed=speed, sentence_silence=sentence_silence
                )
                _reply(_TAG_OK_BYTES, audio)
            except SysconTTSError as exc:
                _reply_error(exc)
            except Exception as exc:  # pragma: no cover - unexpected
                _reply(
                    _TAG_ERR,
                    json.dumps(["SynthesisError", f"Synthesis failed: {exc}"]).encode("utf-8"),
                )
        elif op == "preload":
            try:
                _engine().preload(request[1])
                _reply_ok_json(None)
            except SysconTTSError as exc:
                _reply_error(exc)
        elif op == "loaded":
            try:
                _reply_ok_json(_engine().loaded_voice_ids())
            except SysconTTSError as exc:
                _reply_error(exc)
        else:  # pragma: no cover - protocol error
            _reply(
                _TAG_ERR,
                json.dumps(["SynthesisError", f"Unknown worker op {op!r}."]).encode("utf-8"),
            )


# -- caller side --------------------------------------------------------------

#: Sentinel the reader thread enqueues when the worker's stream ends.
_EOF = object()


class WorkerEngine:
    """Drop-in for :class:`TTSEngine` that runs synthesis in a worker process.

    Interface-compatible with the parts of ``TTSEngine`` the alert pipeline
    uses (:meth:`synthesize_wav`, :meth:`synthesize`, :meth:`preload`,
    :meth:`loaded_voice_ids`, :attr:`threads`), so
    :class:`~syscon_tts.alerts.AlertSynthesizer` can hold one in place of the
    in-process engine with no other change.

    The worker is spawned lazily on first use and respawned after a crash, so
    constructing this costs nothing until synthesis is actually needed, and a
    single bad message cannot wedge the service.
    """

    #: How long to wait for a crashed worker to be reaped before giving up.
    _REAP_TIMEOUT = 5.0

    def __init__(self, settings: Settings):
        self._settings = settings
        self._user = settings.worker_user
        self._threads = settings.threads
        self._timeout = settings.worker_timeout
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._replies: queue.Queue = queue.Queue()
        self._reader: Optional[threading.Thread] = None
        # False until the current worker has answered once; its first request pays the cold load.
        self._is_warm = False
        # Voices the current worker has synthesized with, most recent last, capped like the
        # engine's model cache: any other voice pays its own cold load.
        self._spoken_voice_ids: collections.OrderedDict = collections.OrderedDict()
        self._spoken_voice_limit = max(1, int(settings.max_loaded_voices))
        self._root_warned = False
        self._closed = False

    # -- lifecycle ---------------------------------------------------------

    def _warn_if_root(self) -> None:
        """Warn once if the worker will run as root with no account to drop to.

        The isolation keeps a crash from killing the caller either way, but a
        crash in a *root* worker is still memory corruption with root's
        privileges -- the exact thing ``worker_user`` exists to defuse. On the
        APU the worker inherits root from the Tornado manager, so an operator
        who never set ``SYSCON_TTS_WORKER_USER`` needs to be told.
        """
        if self._root_warned or self._user:
            return
        if os.name == "posix" and getattr(os, "geteuid", lambda: -1)() == 0:
            logger.warning(
                "Synthesis worker is running as root. Set SYSCON_TTS_WORKER_USER "
                "(or worker_user=) to an unprivileged account that can read the "
                "voices directory, so an espeak-ng fault cannot corrupt a root "
                "process."
            )
        self._root_warned = True

    def _privilege_kwargs(self) -> dict:
        """``Popen`` kwargs that drop a root worker to ``worker_user`` at exec, else empty.

        An account that does not exist is :class:`SynthesisUnavailableError`, naming the setting.
        """
        # The OS drops privilege before the worker runs any of this package, so
        # there is no root window inside it. An unprivileged service or a
        # developer box keeps its user; Windows has no such mechanism.
        can_drop_privilege = os.name == "posix" and hasattr(os, "geteuid")
        if not (self._user and can_drop_privilege):
            return {}
        if os.geteuid() != 0:
            return {}
        import grp
        import pwd

        try:
            pw = pwd.getpwnam(self._user)
        except KeyError:
            raise SynthesisUnavailableError(
                f"Synthesis is unavailable: SYSCON_TTS_WORKER_USER (worker_user) is "
                f"'{self._user}', which is not an account on this host. Set it to an "
                "existing account that can read the voices directory, or unset it."
            ) from None
        groups = sorted({g.gr_gid for g in grp.getgrall() if self._user in g.gr_mem}
                        | {pw.pw_gid})
        return {"user": pw.pw_uid, "group": pw.pw_gid, "extra_groups": groups}

    def _ensure_worker(self) -> None:
        """Spawn the worker if it is not running. Caller holds ``_lock``."""
        if self._proc is not None and self._proc.poll() is None:
            return
        self._warn_if_root()
        self._teardown()

        argv = [sys.executable, "-I", os.path.join(os.path.dirname(__file__), "_worker_entry.py")]
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            # stderr inherited, so the worker's warnings and any traceback reach
            # the embedder's log instead of being swallowed.
            close_fds=True,
            **self._privilege_kwargs(),
        )
        self._proc = proc
        self._is_warm = False
        self._spoken_voice_ids.clear()
        self._replies = queue.Queue()
        self._reader = threading.Thread(
            target=self._reader_loop, args=(proc.stdout, self._replies),
            name="syscon-tts-synth-reader", daemon=True,
        )
        self._reader.start()
        # The worker's first frame is its settings, sent as JSON (never pickled).
        _write_frame(proc.stdin, json.dumps(self._settings.describe()).encode("utf-8"))

    @staticmethod
    def _reader_loop(stdout, replies: queue.Queue) -> None:
        """Read reply frames off the worker's stdout until it ends.

        Runs in a per-worker daemon thread. A blocking read cannot be given a
        timeout portably (``select`` does not take a Windows pipe), so the read
        lives here and the request path waits on the queue with a timeout
        instead. The thread ends on EOF -- which a crash, a kill, or a clean
        stop all produce -- after enqueuing the :data:`_EOF` sentinel.
        """
        try:
            while True:
                replies.put(_read_frame(stdout))
        except (EOFError, OSError, ValueError):
            replies.put(_EOF)

    def _teardown(self) -> None:
        """Forget and stop the current worker. Caller holds ``_lock``.

        Order matters: the reader thread may be blocked in a ``read`` on
        ``stdout``. Killing the process first makes that read return EOF so the
        thread exits; only then is it safe to close the streams. Closing
        ``stdout`` while the read is in flight would deadlock on the buffer lock.
        """
        proc = self._proc
        reader = self._reader
        self._proc = None
        self._reader = None
        if proc is None:
            return
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:  # pragma: no cover - already gone
                pass
        if reader is not None:
            reader.join(self._REAP_TIMEOUT)
        for stream in (proc.stdin, proc.stdout):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass
        try:
            proc.wait(self._REAP_TIMEOUT)
        except (subprocess.TimeoutExpired, OSError):  # pragma: no cover
            pass

    def close(self) -> None:
        """Stop the worker for good. Safe to call more than once.

        Waits for a request already in flight. Every later request raises
        :class:`~syscon_tts.engine.SynthesizerClosedError` instead of spawning
        a new worker -- otherwise a caller still holding a replaced engine
        would quietly start a process nothing will ever stop.
        """
        with self._lock:
            self._closed = True
            if self._proc is not None and self._proc.poll() is None:
                try:
                    _write_frame(self._proc.stdin, json.dumps(["stop"]).encode("utf-8"))
                except OSError:
                    pass
            self._teardown()

    # -- request plumbing --------------------------------------------------

    @property
    def worker_pid(self) -> Optional[int]:
        """PID of the live worker, or ``None``. Used by tests to prove respawn."""
        proc = self._proc
        return proc.pid if proc is not None and proc.poll() is None else None

    def _exit_description(self) -> str:
        """Why the worker is gone, in operator terms."""
        code = self._proc.poll() if self._proc is not None else None
        if code is None:
            return "the synthesis worker stopped responding"
        if code < 0:
            try:
                name = signal.Signals(-code).name
            except ValueError:  # pragma: no cover - exotic signal
                name = f"signal {-code}"
            return f"the synthesis worker was killed by {name}"
        return f"the synthesis worker exited with status {code}"

    def _request(self, message):
        """Send one request and return its result; a worker crash or hang is a ``SynthesisError``.

        A cold load waits :data:`FIRST_LOAD_TIMEOUT`, anything else ``worker_timeout``.
        """
        # A crash ends the worker's stream, so the reader thread enqueues _EOF and
        # the next call respawns a clean worker; a hang past the deadline is
        # killed. Replies are framed bytes for _decode_reply, never unpickled.
        with self._lock:
            if self._closed:
                raise SynthesizerClosedError(
                    "This synthesis engine has been closed; use the one that "
                    "replaced it."
                )
            try:
                self._ensure_worker()
            except OSError as error:
                # A failed exec, or a worker that died before reading its
                # settings (BrokenPipeError), is as retryable as a crash.
                self._teardown()
                raise WorkerCrashedError(
                    f"Synthesis failed: the synthesis worker could not be started "
                    f"({error}). Retry; if it persists, check the syscon-tts install."
                ) from None
            try:
                _write_frame(self._proc.stdin, json.dumps(message).encode("utf-8"))
            except OSError:
                return self._crash_error()

            # Only a synthesis proves a voice loaded: Piper builds the Chinese phonemizer on
            # first use, not at load.
            spoken_voice_id = message[2] if message[0] == "synthesize" else None
            is_cold_load = not self._is_warm or (
                spoken_voice_id is not None and spoken_voice_id not in self._spoken_voice_ids
            )
            deadline = self._timeout
            if is_cold_load:
                deadline = max(FIRST_LOAD_TIMEOUT, self._timeout)
            try:
                reply = self._replies.get(timeout=deadline)
            except queue.Empty:
                self._teardown()
                raise WorkerTimeoutError(
                    f"Synthesis failed: the worker did not respond within "
                    f"{deadline:g}s and was stopped. The text may have "
                    "sent espeak-ng into a loop, or the voice took too long to "
                    "load; the service survived it. Retry, or capture the text "
                    "for the crash corpus."
                ) from None

            if reply is _EOF:
                return self._crash_error()
            self._is_warm = True
            result = self._decode_reply(reply)
            if spoken_voice_id is not None:
                self._spoken_voice_ids[spoken_voice_id] = None
                self._spoken_voice_ids.move_to_end(spoken_voice_id)
                while len(self._spoken_voice_ids) > self._spoken_voice_limit:
                    self._spoken_voice_ids.popitem(last=False)
            return result

    def _crash_error(self) -> None:
        """Reap a dead worker and raise the standard crash ``SynthesisError``."""
        if self._proc is not None:
            try:
                self._proc.wait(self._REAP_TIMEOUT)
            except subprocess.TimeoutExpired:  # pragma: no cover - slow reap
                pass
        reason = self._exit_description()
        self._teardown()
        raise WorkerCrashedError(
            f"Synthesis failed: {reason}. The text may have triggered an "
            "espeak-ng fault; the service survived it. Retry, or capture the "
            "text for the crash corpus."
        ) from None

    def _decode_reply(self, frame: bytes):
        """Turn one framed reply into a value or a typed exception.

        The only decoding is :func:`json.loads`, which runs no code, and an
        error class is taken only from the fixed :data:`_ERROR_CLASSES`
        whitelist -- a worker cannot name an arbitrary callable to instantiate.
        """
        tag, payload = frame[:1], frame[1:]
        if tag == _TAG_OK_BYTES:
            return payload
        if tag == _TAG_FATAL:
            self._teardown()
            raise WorkerCrashedError(
                f"Synthesis failed: {payload.decode('utf-8', 'replace')}"
            )
        # Parse first, raise after -- so a whitelisted error that is itself a
        # ValueError (e.g. InvalidAlertNameError) is not mistaken for a parse
        # failure of the frame.
        if tag in (_TAG_OK_JSON, _TAG_ERR):
            try:
                value = json.loads(payload)
            except ValueError:  # pragma: no cover - corrupt frame
                value = None
            else:
                if tag == _TAG_OK_JSON:
                    return value
                if isinstance(value, list) and len(value) == 2:
                    name, message = value
                    cls = _ERROR_CLASSES.get(name, SynthesisError)
                    raise cls(message)
        self._teardown()
        raise WorkerCrashedError("Synthesis failed: malformed reply from the worker.")

    # -- TTSEngine-compatible surface --------------------------------------

    def synthesize_wav(
        self,
        text: str,
        voice_id: str,
        speed: float = 1.0,
        sentence_silence: float = 0.2,
    ) -> bytes:
        return self._request(
            ("synthesize", text, voice_id, speed, sentence_silence)
        )

    def synthesize(
        self,
        text: str,
        voice_id: str,
        fmt: str = "wav",
        speed: float = 1.0,
        sentence_silence: float = 0.2,
    ) -> tuple[bytes, str]:
        """Render ``text``; the WAV is produced in the worker, MP3 in-process.

        Only the Piper step is the crash risk, so only it is isolated. The
        ffmpeg conversion stays here, reusing the engine's implementation.
        """
        fmt = fmt.lower()
        if fmt not in ("wav", "mp3"):
            raise SynthesisError(f"Unsupported format '{fmt}'. Use 'wav' or 'mp3'.")
        wav_bytes = self.synthesize_wav(text, voice_id, speed, sentence_silence)
        if fmt == "wav":
            return wav_bytes, "audio/wav"
        return TTSEngine._wav_to_mp3(wav_bytes), "audio/mpeg"

    def preload(self, voice_id: str) -> None:
        self._request(("preload", voice_id))

    def loaded_voice_ids(self) -> List[str]:
        try:
            return self._request(("loaded",))
        except SynthesisError:
            return []

    @property
    def threads(self) -> Optional[int]:
        return self._threads
