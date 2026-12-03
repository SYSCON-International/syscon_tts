"""Voice-model downloader.

Written in Python rather than shell so it works identically on every platform,
and so it ships inside the wheel -- an operator who ``pip install``s the
package gets the downloader without needing a source checkout.

Only this module needs network access. Once the models are on disk the rest of
the package runs fully offline.
"""

from __future__ import annotations

import collections
import hashlib
import http.client
import logging
import math
import os
import shutil
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from . import hashing, tempfiles
from .errors import SysconTTSError
from .hashing import cached_file_sha256, file_sha256
from .voices import VoiceProfile, VoiceRegistry, normalize_language

logger = logging.getLogger(__name__)

#: Downloads are large (~60 MB per model); allow a generous connect timeout.
DEFAULT_TIMEOUT = 60

#: Free space a download or import must leave on the voices directory's
#: filesystem: the APU's database and logs share it.
FREE_SPACE_RESERVE_BYTES = 2048 * 1024 * 1024

_BYTES_PER_MEGABYTE = 1024 * 1024

#: Mode for installed model files. ``mkstemp`` creates them 0600 and the rename
#: keeps that, so a model fetched with ``sudo`` would be unreadable by the
#: service account and by ``doctor`` run as anyone else. Models are public
#: downloads; there is nothing to hide.
MODEL_FILE_MODE = 0o644


class DownloadError(SysconTTSError):
    """A voice asset could not be retrieved."""


class IntegrityError(DownloadError):
    """A downloaded or installed file does not match its pinned SHA-256."""


class LicenseReviewRequired(DownloadError):
    """Refused to fetch a voice whose license does not clear commercial use.

    Not a hard block -- pass ``accept_license=True`` (``--accept-license`` on
    the command line) once somebody has actually reviewed it. The point is that
    the decision is made by a person, not by a default.
    """


class InsufficientDiskSpaceError(DownloadError):
    """A download would leave less free space than the voices directory must keep."""


#: ``download_status`` values of HTTP API version 1 (docs/HTTP_API.md).
DOWNLOAD_STATUS_NOT_DOWNLOADED = "not_downloaded"
DOWNLOAD_STATUS_QUEUED = "queued"
DOWNLOAD_STATUS_DOWNLOADING = "downloading"
DOWNLOAD_STATUS_INSTALLED = "installed"
DOWNLOAD_STATUS_FAILED = "failed"


@dataclass
class DownloadResult:
    voice_id: str
    file_name: str
    path: Path
    skipped: bool  # True when the file was already present
    size: int


def _fetch(
    url: str,
    dest: Path,
    timeout: int = DEFAULT_TIMEOUT,
    sha256: str = "",
    size_in_bytes: Optional[int] = None,
) -> int:
    """Download ``url`` to ``dest`` atomically, checked against ``sha256``; returns bytes written.

    The download stops, and nothing is installed, once more than ``size_in_bytes`` bytes arrive.
    """
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfiles.make_temp(dest.parent)
    except PermissionError as exc:
        raise DownloadError(
            f"Cannot write to {dest.parent}: permission denied. Run as a user "
            "that can write there (e.g. with sudo), or point "
            "SYSCON_TTS_VOICES_DIR somewhere writable."
        ) from exc
    except OSError as exc:
        # Disk full, read-only filesystem, a file where the directory should
        # be: an actionable message, not a traceback out of provisioning.
        raise DownloadError(
            f"Cannot prepare {dest.parent} for download: "
            f"{exc.strerror or exc}."
        ) from exc
    try:
        # Wrap the descriptor first so it is closed even if urlopen raises --
        # otherwise the leaked handle also blocks the cleanup unlink on Windows.
        digest = hashlib.sha256()
        received_bytes = 0
        with open(fd, "wb") as handle:
            with urllib.request.urlopen(url, timeout=timeout) as response:
                for chunk in iter(lambda: response.read(1024 * 1024), b""):
                    received_bytes += len(chunk)
                    is_oversized = size_in_bytes is not None and received_bytes > size_in_bytes
                    if is_oversized:
                        raise DownloadError(
                            f"{url} sent more than the {size_in_bytes} bytes the catalogue "
                            "records, so the download was stopped. The file was not installed."
                        )
                    digest.update(chunk)
                    handle.write(chunk)
            if hasattr(os, "fchmod"):  # POSIX; Windows has no mode to fix
                os.fchmod(handle.fileno(), MODEL_FILE_MODE)
        size = tmp.stat().st_size
        if size == 0:
            raise DownloadError(f"{url} returned an empty response.")
        if sha256 and digest.hexdigest() != sha256.lower():
            raise IntegrityError(
                f"{url} does not match its pinned SHA-256 (expected {sha256}, "
                f"got {digest.hexdigest()}). The file was not installed."
            )
        tmp.replace(dest)
        hashing.remember(dest, digest.hexdigest())
        return size
    except urllib.error.HTTPError as exc:
        tmp.unlink(missing_ok=True)
        raise DownloadError(f"HTTP {exc.code} fetching {url}") from exc
    except urllib.error.URLError as exc:
        tmp.unlink(missing_ok=True)
        raise DownloadError(
            f"Could not reach {url}: {exc.reason}. This step needs internet "
            "access; on an air-gapped APU, download on another machine and "
            "copy the voices directory across."
        ) from exc
    except DownloadError:
        # Our own errors (empty response, integrity mismatch) -- already
        # actionable. Clean up the temp file and let them through.
        tmp.unlink(missing_ok=True)
        raise
    except (OSError, http.client.HTTPException) as exc:
        # A write that began and then failed: disk filled mid-download, the
        # connection dropped (socket timeout / IncompleteRead), the rename
        # could not complete. Operators get a diagnosis, not a stack trace.
        tmp.unlink(missing_ok=True)
        raise DownloadError(
            f"Download of {url} failed: {getattr(exc, 'strerror', None) or exc}. "
            "Check free disk space and the network connection, then retry."
        ) from exc
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _assets(profile: VoiceProfile):
    return (
        (profile.model, profile.model_url, profile.model_sha256, profile.model_size_bytes),
        (profile.config, profile.config_url, profile.config_sha256, profile.config_size_bytes),
    )


def verify_voice(profile: VoiceProfile, voices_dir: Path) -> list[str]:
    """Check an installed voice against its pinned hashes.

    Returns one message per file that is present but does not match. Missing
    files and voices with no pinned hash (discovered on disk) are not
    reported here -- install state is :meth:`VoiceRegistry.is_installed`'s job.
    """
    problems = []
    for file_name, _url, expected, _size_in_bytes in _assets(profile):
        path = Path(voices_dir) / file_name
        if not expected or not path.is_file():
            continue
        try:
            actual = file_sha256(path)
        except OSError as exc:
            # Unreadable (a sudo-downloaded 0600 model on a box upgraded from
            # 0.0.4), or vanished mid-check. doctor must say which file and
            # why, not die with a PermissionError traceback.
            problems.append(
                f"{profile.id}: cannot read {file_name} to verify it "
                f"({exc.strerror or exc}). Fix its permissions (e.g. "
                f"'sudo chmod 644 {path}') or re-fetch with "
                f"'syscon-tts download-voices --force {profile.id}'."
            )
            continue
        if actual != expected:
            problems.append(
                f"{profile.id}: {file_name} does not match its pinned SHA-256 "
                f"(expected {expected}, got {actual}). Re-fetch it with "
                f"'syscon-tts download-voices --force {profile.id}'."
            )
    return problems


def _is_present_and_matching(path: Path, sha256: str) -> bool:
    """True for a non-empty file that matches ``sha256``, or any non-empty file when unpinned."""
    try:
        is_present = path.is_file() and path.stat().st_size > 0
        if not is_present:
            return False
        return not sha256 or cached_file_sha256(path) == sha256
    except OSError:
        return False


def download_voice(
    profile: VoiceProfile,
    voices_dir: Path,
    force: bool = False,
    on_progress: Optional[Callable[[str], None]] = None,
) -> list[DownloadResult]:
    """Fetch the model and config for one voice profile.

    A present file is kept only when it matches its pinned SHA-256; otherwise it is replaced.
    """
    results: list[DownloadResult] = []
    for file_name, url, sha256, size_in_bytes in _assets(profile):
        dest = Path(voices_dir) / file_name
        if not force and _is_present_and_matching(dest, sha256):
            if on_progress:
                on_progress(f"  ok   {file_name} (already present)")
            results.append(
                DownloadResult(profile.id, file_name, dest, True, dest.stat().st_size)
            )
            continue
        if not url:
            raise DownloadError(
                f"Voice '{profile.id}' has no download URL for {file_name}. "
                "Add one to the voice manifest, or copy the file in manually."
            )
        if on_progress:
            on_progress(f"  get  {file_name}")
        logger.info("Downloading %s for voice %s from %s", file_name, profile.id, url)
        size = _fetch(url, dest, sha256=sha256, size_in_bytes=size_in_bytes)
        results.append(DownloadResult(profile.id, file_name, dest, False, size))
    return results


def download_voices(
    registry: VoiceRegistry,
    voices_dir: Path,
    voice_ids: Optional[Iterable[str]] = None,
    force: bool = False,
    on_progress: Optional[Callable[[str], None]] = None,
    language: Optional[str] = None,
    accept_license: bool = False,
) -> list[DownloadResult]:
    """Fetch the requested voices (the whole catalogue when nothing is named).

    ``language`` narrows the catalogue to one locale, which is how a site
    provisions only what it will actually announce in instead of pulling every
    model. Unknown ids raise before any download starts, so a typo does not
    leave a half-populated voices directory.

    Voices needing a license review are refused when named explicitly and
    skipped (with a note) during a bulk download, unless ``accept_license``
    says somebody has cleared them.
    """
    explicit = bool(voice_ids)
    if explicit:
        profiles = [registry.get(vid) for vid in voice_ids]
        blocked = [p for p in profiles if p.requires_license_review]
        if blocked and not accept_license:
            listing = "; ".join(
                f"{p.id} (license: {p.license}{', ' + p.license_url if p.license_url else ''})"
                for p in blocked
            )
            raise LicenseReviewRequired(
                f"Refusing to download {listing}. PlantStar ships to paying "
                "customers, and this voice's license does not clearly permit "
                "that. Re-run with --accept-license once it has been reviewed."
            )
    else:
        profiles = registry.all()
        if language:
            matches = registry.for_language(language)
            if not matches:
                raise DownloadError(
                    f"No voice in the catalogue for language '{language}'. "
                    f"Known languages: {', '.join(registry.languages())}."
                )
            profiles = matches

        # Held voices are filtered out BEFORE narrowing to the exact locale.
        # Otherwise a site whose native voice is held (es-MX, while es_mx_ald
        # was) narrows to it, drops it, installs nothing and exits 0 -- the site
        # silently announces in English (C-69). Filtering first lets a cleared
        # related-locale voice survive.
        skipped = []
        if not accept_license:
            skipped = [p for p in profiles if p.requires_license_review]
            profiles = [p for p in profiles if not p.requires_license_review]

        if language:
            # Every voice for this locale is held: say so loudly instead of
            # exiting 0 with an empty voices directory.
            if not profiles:
                held = ", ".join(p.id for p in skipped) or "none"
                raise DownloadError(
                    f"Every voice for language '{language}' is held for license "
                    f"review ({held}). Clear it and re-run with --accept-license, "
                    "or name a cleared voice explicitly (e.g. "
                    "download-voices es_es_carlfm)."
                )
            # Prefer the exact locale among what is left: a site asking for es-MX
            # should not also pull Castilian it will never play -- but only now
            # that held voices are gone, so the fallback is a cleared voice.
            wanted = normalize_language(language)
            exact = [p for p in profiles if p.language == wanted]
            if exact:
                profiles = exact

        for profile in skipped:
            if on_progress:
                on_progress(
                    f"  skip {profile.id} (license: {profile.license}; "
                    "name it explicitly with --accept-license to fetch it)"
                )

        # Voices discovered on disk have no download URL -- they are already
        # here by definition, and a bulk download must not fail over them. A
        # voice named explicitly still errors, because the caller asked for
        # something this package cannot do.
        without_urls = [p for p in profiles if not (p.model_url and p.config_url)]
        profiles = [p for p in profiles if p.model_url and p.config_url]
        for profile in without_urls:
            if on_progress:
                on_progress(
                    f"  skip {profile.id} (no download URL; supplied on disk)"
                )

    # An interrupted earlier run (Ctrl-C, a dropped SSH session) leaves its
    # partial model behind, up to ~60 MB apiece. Rerunning the download is
    # what the operator does next, and this command has the write access to
    # clean up -- doctor, run unprivileged, only reports them.
    removed = tempfiles.sweep_stale(Path(voices_dir))
    if removed and on_progress:
        on_progress(f"  removed {removed} partial download(s) from an earlier run")

    # Before anything is fetched, so a refusal writes nothing.
    check_free_space(profiles, voices_dir, force=force)

    results: list[DownloadResult] = []
    for profile in profiles:
        results.extend(download_voice(profile, voices_dir, force, on_progress))
    return results


def free_space_in_bytes(directory: Path) -> int:
    """Free bytes on the filesystem that holds ``directory``, or would once it is created."""
    existing = Path(directory).resolve()
    while not existing.exists() and existing != existing.parent:
        existing = existing.parent
    return shutil.disk_usage(existing).free


def insufficient_space_message(
    action: str, voice_ids: Iterable[str], needed_bytes: int, free_bytes: int
) -> Optional[str]:
    """The refusal message when ``needed_bytes`` would leave less than the reserve, else None."""
    if free_bytes - needed_bytes >= FREE_SPACE_RESERVE_BYTES:
        return None
    needed_megabytes = math.ceil(needed_bytes / _BYTES_PER_MEGABYTE)
    free_megabytes = free_bytes // _BYTES_PER_MEGABYTE
    reserve_megabytes = FREE_SPACE_RESERVE_BYTES // _BYTES_PER_MEGABYTE
    return (
        f"Not enough disk space to {action} {', '.join(voice_ids)}: {needed_megabytes} MB is "
        f"needed, {free_megabytes} MB is free, and {reserve_megabytes} MB must stay free."
    )


def check_free_space(
    profiles: Iterable[VoiceProfile],
    voices_dir: Path,
    force: bool = False,
    pending_profiles: Iterable[VoiceProfile] = (),
) -> None:
    """Raise :class:`InsufficientDiskSpaceError` when downloading ``profiles`` breaks the reserve.

    Queued ``pending_profiles`` count too; a shared file counts once, an installed file not at all.
    """
    profiles = list(profiles)
    needed_bytes = 0
    counted_file_names = set()
    for profile in [*pending_profiles, *profiles]:
        sized_files = (
            (profile.model, profile.model_sha256, profile.model_size_bytes),
            (profile.config, profile.config_sha256, profile.config_size_bytes),
        )
        for file_name, sha256, size_in_bytes in sized_files:
            is_skipped = file_name in counted_file_names or not size_in_bytes
            if is_skipped:
                continue
            counted_file_names.add(file_name)
            is_kept = not force and _is_present_and_matching(Path(voices_dir) / file_name, sha256)
            if not is_kept:
                needed_bytes += size_in_bytes
    if not needed_bytes:
        return
    message = insufficient_space_message(
        "download", [profile.id for profile in profiles], needed_bytes,
        free_space_in_bytes(voices_dir),
    )
    if message:
        raise InsufficientDiskSpaceError(message)


class DownloadQueue:
    """Downloads voices one at a time in a background thread and tracks each voice's state.

    State lives in this process only; a finished download is read back from the disk.
    """

    def __init__(self, voices_dir: Path):
        self._voices_dir = Path(voices_dir)
        self._condition = threading.Condition()
        self._pending: collections.deque = collections.deque()
        # voice id -> (download status, error message); finished downloads are dropped.
        self._states: Dict[str, Tuple[str, Optional[str]]] = {}
        self._thread: Optional[threading.Thread] = None
        self._downloading: Optional[VoiceProfile] = None

    def submit(self, profiles: Iterable[VoiceProfile]) -> List[VoiceProfile]:
        """Queue each profile not already queued or downloading; return the ones queued."""
        queued: List[VoiceProfile] = []
        with self._condition:
            for profile in profiles:
                status, _error = self._states.get(profile.id, (None, None))
                is_in_progress = status in (DOWNLOAD_STATUS_QUEUED, DOWNLOAD_STATUS_DOWNLOADING)
                if is_in_progress:
                    continue
                self._states[profile.id] = (DOWNLOAD_STATUS_QUEUED, None)
                self._pending.append(profile)
                queued.append(profile)
            if queued and self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name="syscon-tts-voice-downloads", daemon=True
                )
                self._thread.start()
        return queued

    def status(self, voice_id: str, is_installed: bool) -> Tuple[str, Optional[str]]:
        """The ``download_status`` and ``download_error`` of one voice."""
        with self._condition:
            status, error = self._states.get(voice_id, (None, None))
        is_in_progress = status in (DOWNLOAD_STATUS_QUEUED, DOWNLOAD_STATUS_DOWNLOADING)
        if is_in_progress:
            return status, None
        if is_installed:
            return DOWNLOAD_STATUS_INSTALLED, None
        if status == DOWNLOAD_STATUS_FAILED:
            return status, error
        return DOWNLOAD_STATUS_NOT_DOWNLOADED, None

    def pending_profiles(self) -> List[VoiceProfile]:
        """The voices queued or downloading, whose space a new request must leave room for."""
        with self._condition:
            pending = list(self._pending)
            if self._downloading is not None:
                pending.insert(0, self._downloading)
        return pending

    def wait_until_idle(self, timeout: float) -> bool:
        """Block until nothing is queued or downloading; False if ``timeout`` passed first."""
        with self._condition:
            return self._condition.wait_for(lambda: self._thread is None, timeout)

    def _run(self) -> None:
        while True:
            with self._condition:
                if not self._pending:
                    self._thread = None
                    self._condition.notify_all()
                    return
                profile = self._pending.popleft()
                self._downloading = profile
                self._states[profile.id] = (DOWNLOAD_STATUS_DOWNLOADING, None)
            try:
                # A download killed earlier in this long-running process leaves its partial file.
                tempfiles.sweep_stale(self._voices_dir)
                # Checked again here: the downloads before this one used up space.
                check_free_space([profile], self._voices_dir)
                download_voice(profile, self._voices_dir)
            except Exception as error:  # noqa: BLE001 - every failure is reported, none ends the thread
                logger.warning("Download of voice %s failed: %s", profile.id, error)
                state = (DOWNLOAD_STATUS_FAILED, str(error) or type(error).__name__)
            else:
                logger.info("Downloaded voice %s", profile.id)
                state = None
            with self._condition:
                self._downloading = None
                if state is None:
                    self._states.pop(profile.id, None)
                else:
                    self._states[profile.id] = state
