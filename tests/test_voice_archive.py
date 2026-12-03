"""export-voices and import-voices tests; downloads are served from memory, never the network."""

import hashlib
import io
import json
import tarfile
from collections import namedtuple

import pytest

from syscon_tts import download as download_mod
from syscon_tts import hashing as hashing_mod
from syscon_tts import voice_archive
from syscon_tts.download import (
    FREE_SPACE_RESERVE_BYTES,
    InsufficientDiskSpaceError,
    LicenseReviewRequired,
)
from syscon_tts.voice_archive import VoiceImportError, export_voices, import_voices
from syscon_tts.voices import UnknownVoiceError, VoiceRegistry

DiskUsage = namedtuple("DiskUsage", "total used free")

#: The bytes behind each catalogued file.
FILES = {
    "a.onnx": b"model of voice a",
    "a.onnx.json": b'{"audio": {"sample_rate": 22050}}',
    "held.onnx": b"model of a held voice",
    "held.onnx.json": b"{}",
    "shared.onnx": b"model with two speakers",
    "shared.onnx.json": b'{"num_speakers": 2}',
}


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _entry(voice_id, stem, **overrides):
    entry = {
        "id": voice_id, "name": voice_id, "language": "en_US", "license": "CC0",
        "model": f"{stem}.onnx", "config": f"{stem}.onnx.json",
        "model_url": f"https://x/{stem}.onnx", "config_url": f"https://x/{stem}.onnx.json",
        "model_sha256": _sha256(FILES[f"{stem}.onnx"]),
        "config_sha256": _sha256(FILES[f"{stem}.onnx.json"]),
        "model_size_bytes": len(FILES[f"{stem}.onnx"]),
        "config_size_bytes": len(FILES[f"{stem}.onnx.json"]),
    }
    entry.update(overrides)
    return entry


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


@pytest.fixture
def served(monkeypatch):
    """urlopen answers from :data:`FILES`, and the disk has room to spare."""
    urls = []

    def fake_urlopen(url, timeout=None):
        urls.append(url)
        return FakeResponse(FILES[url.rsplit("/", 1)[1]])

    monkeypatch.setattr(download_mod.urllib.request, "urlopen", fake_urlopen)
    usage = DiskUsage(10**13, 0, 10**13)
    monkeypatch.setattr(download_mod.shutil, "disk_usage", lambda path: usage)
    return urls


@pytest.fixture
def registry(tmp_path):
    voices = [
        _entry("a", "a"),
        _entry("held", "held", license="CC BY-NC 4.0", license_review_required=True),
        _entry("shared_one", "shared", speaker_id=0),
        _entry("shared_two", "shared", speaker_id=1),
    ]
    manifest = tmp_path / "voices.json"
    manifest.write_text(json.dumps({"voices": voices}), encoding="utf-8")
    return VoiceRegistry.from_manifest(manifest, tmp_path / "voices")


def _archive(path, members):
    """A tar of ``members`` (name -> bytes)."""
    with tarfile.open(path, "w") as archive:
        for name, data in members.items():
            information = tarfile.TarInfo(name)
            information.size = len(data)
            archive.addfile(information, io.BytesIO(data))
    return path


def _archive_contents(path):
    with tarfile.open(path, "r") as archive:
        return {
            member.name: archive.extractfile(member).read() for member in archive.getmembers()
        }


# -- export-voices -------------------------------------------------------------------


def test_export_packs_the_checked_files_of_each_voice(served, registry, tmp_path):
    output = tmp_path / "voices.tar"
    export_voices(registry, ["a", "shared_one", "shared_two"], output)
    assert _archive_contents(output) == {
        name: FILES[name]
        for name in ("a.onnx", "a.onnx.json", "shared.onnx", "shared.onnx.json")
    }


def test_export_refuses_a_held_voice(served, registry, tmp_path):
    with pytest.raises(LicenseReviewRequired):
        export_voices(registry, ["held"], tmp_path / "voices.tar")
    assert served == []
    assert not (tmp_path / "voices.tar").exists()


def test_export_refuses_an_unknown_voice(served, registry, tmp_path):
    with pytest.raises(UnknownVoiceError):
        export_voices(registry, ["a", "nope"], tmp_path / "voices.tar")
    assert served == []


def test_export_leaves_no_archive_when_a_download_does_not_match(
    served, registry, tmp_path, monkeypatch
):
    monkeypatch.setitem(FILES, "a.onnx", b"model of voice A")  # the recorded size, other bytes
    with pytest.raises(download_mod.IntegrityError):
        export_voices(registry, ["a"], tmp_path / "voices.tar")
    assert list(tmp_path.glob("*.tar")) == []


# -- import-voices -------------------------------------------------------------------


@pytest.fixture
def plenty_of_disk(monkeypatch):
    usage = DiskUsage(10**13, 0, 10**13)
    monkeypatch.setattr(download_mod.shutil, "disk_usage", lambda path: usage)


def test_import_installs_catalogued_voices(registry, tmp_path, plenty_of_disk):
    unheld_files = {name: data for name, data in FILES.items() if "held" not in name}
    archive = _archive(tmp_path / "voices.tar", unheld_files)
    notes = []
    imported_ids = import_voices(registry, archive, tmp_path / "voices", on_progress=notes.append)
    assert imported_ids == ["a", "shared_one", "shared_two"]
    for voice_id in imported_ids:
        assert registry.is_installed(registry.get(voice_id))
    assert any("MB" in note and "free" in note for note in notes)


@pytest.mark.parametrize(
    "members,problem",
    [
        ({"a.onnx": FILES["a.onnx"], "a.onnx.json": FILES["a.onnx.json"], "other.onnx": b"x"},
         "other.onnx is not a file of any catalogued voice"),
        ({"held.onnx": FILES["held.onnx"], "held.onnx.json": FILES["held.onnx.json"]},
         "held for license review"),
        ({"a.onnx": b"model of voice A", "a.onnx.json": FILES["a.onnx.json"]},
         "does not match its catalogue checksum"),
        ({"a.onnx": b"short", "a.onnx.json": FILES["a.onnx.json"]},
         "not the size the catalogue records"),
    ],
    ids=["unknown", "held", "mismatched", "wrong_size"],
)
def test_import_refuses_unknown_held_and_mismatched_files(
    registry, tmp_path, plenty_of_disk, members, problem
):
    voices_dir = tmp_path / "voices"
    archive = _archive(tmp_path / "voices.tar", members)
    with pytest.raises(VoiceImportError, match=problem):
        import_voices(registry, archive, voices_dir)
    # Nothing was written: not even the good files beside the bad one.
    assert not voices_dir.exists() or list(voices_dir.iterdir()) == []


def test_import_refuses_a_file_the_catalogue_does_not_pin(tmp_path, plenty_of_disk):
    # Fail closed: a file with no catalogue checksum cannot be verified, so it is not installed.
    voices = [_entry("a", "a", model_sha256=None)]
    manifest = tmp_path / "unpinned_voices.json"
    manifest.write_text(json.dumps({"voices": voices}), encoding="utf-8")
    voices_dir = tmp_path / "voices"
    registry = VoiceRegistry.from_manifest(manifest, voices_dir)
    archive = _archive(
        tmp_path / "voices.tar", {"a.onnx": FILES["a.onnx"], "a.onnx.json": FILES["a.onnx.json"]}
    )
    with pytest.raises(VoiceImportError, match="a.onnx has no catalogue checksum"):
        import_voices(registry, archive, voices_dir)
    assert not voices_dir.exists() or list(voices_dir.iterdir()) == []


@pytest.mark.parametrize("member_name", ["../a.onnx", "sub/a.onnx", "/a.onnx"])
def test_import_refuses_a_path_in_the_archive(registry, tmp_path, plenty_of_disk, member_name):
    archive = _archive(tmp_path / "voices.tar", {member_name: FILES["a.onnx"]})
    with pytest.raises(VoiceImportError, match="plain file name"):
        import_voices(registry, archive, tmp_path / "voices")


def test_import_refuses_a_link_in_the_archive(registry, tmp_path, plenty_of_disk):
    path = tmp_path / "voices.tar"
    with tarfile.open(path, "w") as archive:
        link = tarfile.TarInfo("a.onnx")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        archive.addfile(link)
    with pytest.raises(VoiceImportError, match="not a regular file"):
        import_voices(registry, path, tmp_path / "voices")


def test_import_of_a_held_voice_needs_accept_license(registry, tmp_path, plenty_of_disk):
    archive = _archive(
        tmp_path / "voices.tar",
        {"held.onnx": FILES["held.onnx"], "held.onnx.json": FILES["held.onnx.json"]},
    )
    assert import_voices(registry, archive, tmp_path / "voices", accept_license=True) == ["held"]


def test_import_refused_below_2_gb_free_writes_nothing(registry, tmp_path, monkeypatch):
    voices_dir = tmp_path / "voices"
    usage = DiskUsage(10**12, 0, FREE_SPACE_RESERVE_BYTES)
    monkeypatch.setattr(download_mod.shutil, "disk_usage", lambda path: usage)
    archive = _archive(tmp_path / "voices.tar", {"a.onnx": FILES["a.onnx"]})
    with pytest.raises(InsufficientDiskSpaceError, match="Not enough disk space to import a"):
        import_voices(registry, archive, voices_dir)
    assert not voices_dir.exists() or list(voices_dir.iterdir()) == []


def test_import_replaces_an_older_file_with_the_same_name(registry, tmp_path, plenty_of_disk):
    voices_dir = tmp_path / "voices"
    voices_dir.mkdir()
    (voices_dir / "a.onnx").write_bytes(b"older lessac-lineage file")
    archive = _archive(
        tmp_path / "voices.tar", {"a.onnx": FILES["a.onnx"], "a.onnx.json": FILES["a.onnx.json"]}
    )
    import_voices(registry, archive, voices_dir)
    assert (voices_dir / "a.onnx").read_bytes() == FILES["a.onnx"]
    assert registry.is_installed(registry.get("a"))
    assert [path.name for path in voices_dir.iterdir() if path.name.endswith(".part")] == []


#: Bytes that do not compress, so a gzip archive cut in half is cut inside this member's data.
LARGE_MODEL = b"".join(hashlib.sha256(index.to_bytes(4, "big")).digest() for index in range(4096))


@pytest.fixture
def large_voice_registry(tmp_path):
    """A catalogue of one voice whose model is :data:`LARGE_MODEL`."""
    entry = {
        "id": "large", "name": "Large", "language": "en_US", "license": "CC0",
        "model": "large.onnx", "config": "large.onnx.json",
        "model_sha256": _sha256(LARGE_MODEL), "config_sha256": _sha256(b"{}"),
        "model_size_bytes": len(LARGE_MODEL), "config_size_bytes": 2,
    }
    manifest = tmp_path / "large_voices.json"
    manifest.write_text(json.dumps({"voices": [entry]}), encoding="utf-8")
    return VoiceRegistry.from_manifest(manifest, tmp_path / "voices")


@pytest.mark.parametrize("mode", ["w", "w:gz"], ids=["tar", "tar.gz"])
def test_a_truncated_archive_is_refused_and_installs_nothing(
    large_voice_registry, tmp_path, plenty_of_disk, mode
):
    archive_path = tmp_path / "voices.tar"
    with tarfile.open(archive_path, mode) as archive:
        for name, data in (("large.onnx", LARGE_MODEL), ("large.onnx.json", b"{}")):
            information = tarfile.TarInfo(name)
            information.size = len(data)
            archive.addfile(information, io.BytesIO(data))
    whole = archive_path.read_bytes()
    archive_path.write_bytes(whole[: len(whole) // 2])
    voices_dir = tmp_path / "voices"
    with pytest.raises(VoiceImportError, match="nothing was installed"):
        import_voices(large_voice_registry, archive_path, voices_dir)
    assert not voices_dir.exists() or list(voices_dir.iterdir()) == []


def test_a_member_that_cannot_be_unpacked_is_refused_and_installs_nothing(
    registry, tmp_path, plenty_of_disk, monkeypatch
):
    real_make_temp = voice_archive.tempfiles.make_temp
    made = []

    def disk_fills_on_the_second_file(directory):
        made.append(directory)
        if len(made) == 2:
            raise OSError(28, "No space left on device")
        return real_make_temp(directory)

    monkeypatch.setattr(voice_archive.tempfiles, "make_temp", disk_fills_on_the_second_file)
    archive = _archive(
        tmp_path / "voices.tar", {"a.onnx": FILES["a.onnx"], "a.onnx.json": FILES["a.onnx.json"]}
    )
    voices_dir = tmp_path / "voices"
    with pytest.raises(VoiceImportError, match="nothing was installed: a.onnx.json cannot be"):
        import_voices(registry, archive, voices_dir)
    assert list(voices_dir.iterdir()) == []


def test_imported_files_are_never_hashed_again(registry, tmp_path, plenty_of_disk, monkeypatch):
    # The import hashed every byte it unpacked; the install checks after it must not reread them.
    def hashed_again(path):
        raise AssertionError(f"{path} was hashed again")

    monkeypatch.setattr(hashing_mod, "file_sha256", hashed_again)
    archive = _archive(
        tmp_path / "voices.tar", {"a.onnx": FILES["a.onnx"], "a.onnx.json": FILES["a.onnx.json"]}
    )
    voices_dir = tmp_path / "voices"
    assert import_voices(registry, archive, voices_dir) == ["a"]
    assert hashing_mod.cached_file_sha256(voices_dir / "a.onnx") == _sha256(FILES["a.onnx"])


def test_exported_archive_imports_on_another_host(served, registry, tmp_path, plenty_of_disk):
    output = tmp_path / "voices.tar"
    export_voices(registry, ["a"], output)
    other_voices_dir = tmp_path / "apu_voices"
    assert import_voices(registry, output, other_voices_dir) == ["a"]
    assert voice_archive.__name__ == "syscon_tts.voice_archive"
