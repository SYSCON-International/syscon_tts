"""``export-voices`` and ``import-voices``: carry catalogued voices to an APU with no internet.

An import installs nothing unless every file is a catalogued, unheld voice file that matches.
"""

from __future__ import annotations

import contextlib
import hashlib
import lzma
import math
import os
import tarfile
import tempfile
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from . import hashing, tempfiles
from .download import (
    FREE_SPACE_RESERVE_BYTES,
    MODEL_FILE_MODE,
    DownloadError,
    InsufficientDiskSpaceError,
    LicenseReviewRequired,
    download_voice,
    free_space_in_bytes,
    insufficient_space_message,
)
from .voices import VoiceProfile, VoiceRegistry

#: Read size while copying archive members; models are large.
_CHUNK_SIZE = 1024 * 1024

_BYTES_PER_MEGABYTE = 1024 * 1024

#: What reading a truncated or damaged archive raises, plain or compressed.
_ARCHIVE_READ_ERRORS = (tarfile.TarError, EOFError, OSError, lzma.LZMAError, zlib.error)


class VoiceImportError(DownloadError):
    """An archive of voices was refused; nothing from it was installed."""


@dataclass(frozen=True)
class _CatalogueFile:
    """A model or config file the catalogue names, and every voice that uses it."""

    file_name: str
    sha256: str
    size_in_bytes: Optional[int]
    profiles: Tuple[VoiceProfile, ...]


def _catalogue_files(registry: VoiceRegistry) -> Dict[str, _CatalogueFile]:
    """Every catalogued voice file by name; a shared model (libritts-high) lists all its voices."""
    files: Dict[str, _CatalogueFile] = {}
    for profile in registry.all():
        if profile.source != "manifest":
            continue
        profile_files = (
            (profile.model, profile.model_sha256, profile.model_size_bytes),
            (profile.config, profile.config_sha256, profile.config_size_bytes),
        )
        for file_name, sha256, size_in_bytes in profile_files:
            existing = files.get(file_name)
            profiles = (existing.profiles if existing else ()) + (profile,)
            files[file_name] = _CatalogueFile(file_name, sha256, size_in_bytes, profiles)
    return files


def _normalized_member(information: tarfile.TarInfo) -> tarfile.TarInfo:
    """Drop the exporting machine's owner and mode from an archive member."""
    information.uid = 0
    information.gid = 0
    information.uname = ""
    information.gname = ""
    information.mode = MODEL_FILE_MODE
    return information


def export_voices(
    registry: VoiceRegistry,
    voice_ids: Iterable[str],
    output_path: Path,
    accept_license: bool = False,
    on_progress: Optional[Callable[[str], None]] = None,
    download_dir: Optional[Path] = None,
) -> List[str]:
    """Download ``voice_ids``, check their checksums and pack them into a tar for an offline site.

    Returns the file names packed; held voices are refused unless ``accept_license`` is set.
    """
    profiles = [registry.get(voice_id) for voice_id in voice_ids]
    held_ids = [profile.id for profile in profiles if profile.requires_license_review]
    if held_ids and not accept_license:
        raise LicenseReviewRequired(
            f"Refusing to export {', '.join(held_ids)}: held for license review. Re-run with "
            "--accept-license once it has been reviewed."
        )
    output_path = Path(output_path)
    with contextlib.ExitStack() as stack:
        if download_dir:
            staging_directory = Path(download_dir)
        else:
            staging_directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        file_names: List[str] = []
        for profile in profiles:
            for result in download_voice(profile, staging_directory, on_progress=on_progress):
                if result.file_name not in file_names:
                    file_names.append(result.file_name)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        file_descriptor, temporary_name = tempfile.mkstemp(
            dir=str(output_path.parent), prefix=".syscon-tts-export-", suffix=".tar"
        )
        os.close(file_descriptor)
        try:
            with tarfile.open(temporary_name, "w") as archive:
                for file_name in file_names:
                    archive.add(
                        str(staging_directory / file_name), arcname=file_name,
                        filter=_normalized_member,
                    )
            os.replace(temporary_name, output_path)
        except BaseException:
            Path(temporary_name).unlink(missing_ok=True)
            raise
    return file_names


def _is_plain_file_name(name: str) -> bool:
    is_dot_name = name in ("", ".", "..")
    is_path = PurePosixPath(name).name != name or PureWindowsPath(name).name != name
    return not (is_dot_name or is_path)


def _member_problem(
    member: tarfile.TarInfo,
    catalogue_file: Optional[_CatalogueFile],
    accept_license: bool,
) -> Optional[str]:
    """Why one archive member must not be installed, or None when it may."""
    name = member.name
    if not _is_plain_file_name(name):
        return f"{name} is not a plain file name; voice files sit at the top of the archive."
    if not member.isreg():
        return f"{name} is not a regular file."
    if catalogue_file is None:
        return f"{name} is not a file of any catalogued voice."
    if not catalogue_file.sha256:
        return f"{name} has no catalogue checksum, so it cannot be verified."
    is_held = all(profile.requires_license_review for profile in catalogue_file.profiles)
    if is_held and not accept_license:
        voice_ids = ", ".join(profile.id for profile in catalogue_file.profiles)
        return (
            f"{name} belongs to {voice_ids}, held for license review; pass --accept-license "
            "once it has been reviewed."
        )
    is_wrong_size = (
        catalogue_file.size_in_bytes is not None and member.size != catalogue_file.size_in_bytes
    )
    if is_wrong_size:
        return (
            f"{name} is {member.size} bytes, not the size the catalogue records "
            f"({catalogue_file.size_in_bytes} bytes)."
        )
    return None


def _stage_member(
    archive: tarfile.TarFile, member: tarfile.TarInfo, voices_dir: Path
) -> Tuple[Path, str]:
    """Copy one member into a temp file beside its destination; return the file and its SHA-256."""
    file_descriptor, temporary_path = tempfiles.make_temp(voices_dir)
    digest = hashlib.sha256()
    try:
        with open(file_descriptor, "wb") as handle:
            source = archive.extractfile(member)
            for chunk in iter(lambda: source.read(_CHUNK_SIZE), b""):
                digest.update(chunk)
                handle.write(chunk)
            if hasattr(os, "fchmod"):  # POSIX; Windows has no mode to set
                os.fchmod(handle.fileno(), MODEL_FILE_MODE)
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise
    return temporary_path, digest.hexdigest()


def import_voices(
    registry: VoiceRegistry,
    archive_path: Path,
    voices_dir: Path,
    accept_license: bool = False,
    on_progress: Optional[Callable[[str], None]] = None,
) -> List[str]:
    """Install the voices in an ``export-voices`` archive; returns the ids now installed.

    Every member is checked before anything is unpacked, and each file before it is renamed in.
    """
    archive_path = Path(archive_path)
    voices_dir = Path(voices_dir)
    catalogue_files = _catalogue_files(registry)
    try:
        archive = tarfile.open(archive_path, "r:*")
    except (OSError, tarfile.TarError) as error:
        raise VoiceImportError(f"Cannot read {archive_path} as a voice archive: {error}") from error

    with archive:
        try:
            members = archive.getmembers()
        except _ARCHIVE_READ_ERRORS as error:
            raise VoiceImportError(
                f"Refused {archive_path.name}; nothing was installed: the archive cannot be "
                f"read to its end ({error}). Copy it again; it may be truncated or damaged."
            ) from error
        problems: List[str] = []
        planned: List[Tuple[tarfile.TarInfo, _CatalogueFile]] = []
        seen_names = set()
        for member in members:
            catalogue_file = catalogue_files.get(member.name)
            problem = _member_problem(member, catalogue_file, accept_license)
            if member.name in seen_names:
                problem = f"{member.name} appears twice."
            seen_names.add(member.name)
            if problem:
                problems.append(problem)
            else:
                planned.append((member, catalogue_file))
        if problems:
            raise VoiceImportError(
                f"Refused {archive_path.name}; nothing was installed:\n  - "
                + "\n  - ".join(problems)
            )

        planned_names = {member.name for member, _ in planned}
        voice_ids = [
            profile.id for profile in registry.all()
            if profile.model in planned_names or profile.config in planned_names
        ]
        needed_bytes = sum(member.size for member, _ in planned)
        free_bytes = free_space_in_bytes(voices_dir)
        if on_progress:
            on_progress(
                f"The voices need {math.ceil(needed_bytes / _BYTES_PER_MEGABYTE)} MB; "
                f"{free_bytes // _BYTES_PER_MEGABYTE} MB is free where {voices_dir} is, and "
                f"{FREE_SPACE_RESERVE_BYTES // _BYTES_PER_MEGABYTE} MB must stay free."
            )
        message = insufficient_space_message("import", voice_ids, needed_bytes, free_bytes)
        if message:
            raise InsufficientDiskSpaceError(message)

        voices_dir.mkdir(parents=True, exist_ok=True)
        staged: List[Tuple[Path, Path, str]] = []
        try:
            for member, catalogue_file in planned:
                try:
                    temporary_path, sha256 = _stage_member(archive, member, voices_dir)
                except _ARCHIVE_READ_ERRORS as error:
                    raise VoiceImportError(
                        f"Refused {archive_path.name}; nothing was installed: {member.name} "
                        f"cannot be unpacked ({error}). The archive may be truncated or "
                        "damaged, or the voices directory cannot be written."
                    ) from error
                staged.append((temporary_path, voices_dir / member.name, sha256))
                if sha256 != catalogue_file.sha256:
                    raise VoiceImportError(
                        f"Refused {archive_path.name}; nothing was installed: {member.name} "
                        "does not match its catalogue checksum."
                    )
            for temporary_path, destination, sha256 in staged:
                os.replace(temporary_path, destination)
                hashing.remember(destination, sha256)
                if on_progress:
                    on_progress(f"  installed {destination.name}")
            staged = []
        finally:
            for temporary_path, _destination, _sha256 in staged:
                temporary_path.unlink(missing_ok=True)

    installed_registry = VoiceRegistry(registry.all(), voices_dir, registry.chinese_support)
    return [
        profile.id for profile in installed_registry.all()
        if profile.id in voice_ids and installed_registry.is_installed(profile)
    ]
