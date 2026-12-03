"""SHA-256 of files, cached per process by size, modification time, inode and change time.

Models run to hundreds of megabytes and are checked per request, so unchanged files skip hashing.
"""

from __future__ import annotations

import hashlib
import os
import threading
from pathlib import Path
from typing import Dict, Optional, Tuple

#: Read size for hashing; models are large, so read in one-megabyte chunks.
_CHUNK_SIZE = 1024 * 1024

#: What identifies a file's content without reading it: size, mtime, inode and ctime.
_FileKey = Tuple[int, int, int, int]

_cache: Dict[str, Tuple[_FileKey, str]] = {}
_cache_lock = threading.Lock()

#: One lock per path, so concurrent requests hash a changed file once rather than once each.
_path_locks: Dict[str, threading.Lock] = {}


def file_sha256(path: Path) -> str:
    """Hex SHA-256 of a file, read in chunks."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _file_key(status: os.stat_result) -> _FileKey:
    # A file swapped in by rename can keep the old size and mtime, never the old inode and ctime.
    return (status.st_size, status.st_mtime_ns, status.st_ino, status.st_ctime_ns)


def _cached_digest(path_string: str, key: _FileKey) -> Optional[str]:
    with _cache_lock:
        cached = _cache.get(path_string)
    return cached[1] if cached is not None and cached[0] == key else None


def cached_file_sha256(path: Path) -> str:
    """:func:`file_sha256`, reused while the file's size, mtime, inode and ctime are unchanged."""
    path_string = str(Path(path).resolve())
    digest = _cached_digest(path_string, _file_key(Path(path).stat()))
    if digest is not None:
        return digest
    with _cache_lock:
        path_lock = _path_locks.setdefault(path_string, threading.Lock())
    with path_lock:
        # Taken after the wait: another thread may have hashed the file meanwhile.
        key = _file_key(Path(path).stat())
        digest = _cached_digest(path_string, key)
        if digest is None:
            digest = file_sha256(path)
            with _cache_lock:
                _cache[path_string] = (key, digest)
    return digest


def remember(path: Path, digest: str) -> None:
    """Record ``digest`` as the SHA-256 of ``path`` as it is now: a file just hashed and renamed."""
    path_string = str(Path(path).resolve())
    try:
        key = _file_key(Path(path).stat())
    except OSError:
        return  # already gone; the cache only ever saves a read
    with _cache_lock:
        _cache[path_string] = (key, digest)
