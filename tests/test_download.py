"""Downloader tests. Nothing here touches the network."""

import hashlib
import io
import json
import os
import stat
import time
import urllib.error
from collections import namedtuple

import pytest

from syscon_tts import download as download_mod
from syscon_tts import hashing as hashing_mod
from syscon_tts.config import default_manifest_path
from syscon_tts.download import (
    FREE_SPACE_RESERVE_BYTES,
    DownloadError,
    DownloadQueue,
    InsufficientDiskSpaceError,
    IntegrityError,
    LicenseReviewRequired,
    _fetch,
    check_free_space,
    download_voice,
    download_voices,
    verify_voice,
)
from syscon_tts.voices import UnknownVoiceError, VoiceProfile, VoiceRegistry

#: The shape of ``shutil.disk_usage``'s answer.
DiskUsage = namedtuple("DiskUsage", "total used free")

MEGABYTE = 1024 * 1024


@pytest.fixture
def fetched(monkeypatch):
    """Record which profiles would have been downloaded."""
    calls = []

    def fake_download_voice(profile, voices_dir, force=False, on_progress=None):
        calls.append(profile.id)
        return []

    monkeypatch.setattr(download_mod, "download_voice", fake_download_voice)
    return calls


@pytest.fixture
def plenty_of_disk(monkeypatch):
    """A filesystem with far more than the reserve free."""
    usage = DiskUsage(10**13, 0, 10**13)
    monkeypatch.setattr(download_mod.shutil, "disk_usage", lambda path: usage)


@pytest.fixture
def registry(fixture_catalogue, tmp_path, plenty_of_disk):
    return VoiceRegistry.from_manifest(fixture_catalogue, tmp_path / "voices")


def test_bulk_download_skips_voices_needing_license_review(registry, fetched, tmp_path):
    notes = []
    download_voices(registry, tmp_path, on_progress=notes.append)

    assert "zh_cn_huayan" not in fetched
    assert fetched, "everything else should still download"
    assert any("zh_cn_huayan" in note and "license" in note for note in notes)


def test_bulk_download_can_accept_licenses(registry, fetched, tmp_path):
    download_voices(registry, tmp_path, accept_license=True)
    assert "zh_cn_huayan" in fetched


def test_named_review_voice_is_refused(registry, fetched, tmp_path):
    with pytest.raises(LicenseReviewRequired) as excinfo:
        download_voices(registry, tmp_path, voice_ids=["zh_cn_huayan"])
    # The operator has to be told what the problem actually is.
    assert "unknown" in str(excinfo.value).lower()
    assert "--accept-license" in str(excinfo.value)
    assert fetched == []


def test_named_review_voice_downloads_once_accepted(registry, fetched, tmp_path):
    download_voices(
        registry, tmp_path, voice_ids=["zh_cn_huayan"], accept_license=True
    )
    assert fetched == ["zh_cn_huayan"]


def test_language_filter_fetches_one_locale(registry, fetched, tmp_path):
    # How a site provisions only what it will announce in, instead of pulling
    # every model in the catalogue.
    download_voices(registry, tmp_path, language="en-us")
    assert set(fetched) == {"en_us_kristin", "en_us_john"}


def test_unknown_language_is_an_error(registry, fetched, tmp_path):
    with pytest.raises(DownloadError):
        download_voices(registry, tmp_path, language="ja-jp")
    assert fetched == []


@pytest.fixture
def registry_with_held_ald(fixture_catalogue, tmp_path, plenty_of_disk):
    """The fixture catalogue, but with es_mx_ald held.

    Keeps the held-native-voice fallback covered: a held native voice beside a cleared relative.
    """
    manifest = json.loads(fixture_catalogue.read_text(encoding="utf-8"))
    for entry in manifest["voices"]:
        if entry["id"] == "es_mx_ald":
            entry["license_review_required"] = True
    path = tmp_path / "voices.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return VoiceRegistry.from_manifest(path, tmp_path / "voices")


def test_language_download_fetches_the_native_voice(registry, fetched, tmp_path):
    # es_mx_ald is cleared, so an es-MX site gets its native voice and not the
    # Castilian ones it will never play.
    download_voices(registry, tmp_path, language="es-mx")
    assert fetched == ["es_mx_ald"]


def test_language_download_falls_back_to_a_cleared_related_voice(
    registry_with_held_ald, fetched, tmp_path
):
    # C-69: when a locale's native voice is held, held voices must be filtered
    # BEFORE narrowing to the exact locale, or the command installs nothing and
    # exits 0 -- the site then announces in English. The cleared same-language
    # voices must survive the fallback instead.
    download_voices(registry_with_held_ald, tmp_path, language="es-mx")
    assert set(fetched) == {"es_es_carlfm", "es_es_davefx"}
    assert "es_mx_ald" not in fetched


def test_language_with_only_held_voices_fails_loudly(registry, fetched, tmp_path):
    # Mandarin has only the held zh_cn_huayan. Rather than silently install
    # nothing, the command must raise so provisioning does not pass on an empty
    # voices directory.
    with pytest.raises(DownloadError) as excinfo:
        download_voices(registry, tmp_path, language="zh-hans")
    assert "held for license review" in str(excinfo.value)
    assert "--accept-license" in str(excinfo.value)
    assert fetched == []


def test_accept_license_still_fetches_the_held_locale_voice(
    registry_with_held_ald, fetched, tmp_path
):
    # With --accept-license the exact-locale preference applies to the (now
    # un-filtered) held native voice again.
    download_voices(
        registry_with_held_ald, tmp_path, language="es-mx", accept_license=True
    )
    assert fetched == ["es_mx_ald"]


def test_unknown_voice_id_raises_before_any_download(registry, fetched, tmp_path):
    with pytest.raises(UnknownVoiceError):
        download_voices(registry, tmp_path, voice_ids=["es_mx_ald", "nope"])
    assert fetched == []


def test_discovered_voices_do_not_break_a_bulk_download(
    tmp_path, fetched, fixture_catalogue, plenty_of_disk
):
    # A site-supplied model has no download URL. Before, that raised and took
    # the whole provisioning run with it.
    voices_dir = tmp_path / "voices"
    voices_dir.mkdir()
    (voices_dir / "en_US-site-medium.onnx").write_bytes(b"model")
    (voices_dir / "en_US-site-medium.onnx.json").write_text(
        json.dumps({"language": {"code": "en_US"}}), encoding="utf-8"
    )
    registry = VoiceRegistry.from_manifest(fixture_catalogue, voices_dir)

    notes = []
    download_voices(registry, voices_dir, on_progress=notes.append)

    assert "en_us_site_medium" not in fetched
    assert any("en_us_site_medium" in note for note in notes)
    assert "en_us_kristin" in fetched


# -- integrity pins --------------------------------------------------------


def test_every_catalogued_asset_is_pinned(tmp_path):
    # A URL on 'main' is a moving target: an upstream re-upload would change
    # how a voice id sounds on every newly provisioned site.
    bundled_registry = VoiceRegistry.from_manifest(default_manifest_path(), tmp_path)
    for profile in bundled_registry.all():
        for url in (profile.model_url, profile.config_url):
            assert "/resolve/main/" not in url, url
            assert "/resolve/" in url, url
        for digest in (profile.model_sha256, profile.config_sha256):
            assert len(digest) == 64 and int(digest, 16) >= 0, profile.id


# -- fetching (urlopen replaced) -------------------------------------------


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


@pytest.fixture
def serve(monkeypatch):
    """Make urlopen return ``payload``, or raise ``error``."""
    state = {"payload": b"", "error": None, "urls": []}

    def fake_urlopen(url, timeout=None):
        state["urls"].append(url)
        if state["error"]:
            raise state["error"]
        return FakeResponse(state["payload"])

    monkeypatch.setattr(download_mod.urllib.request, "urlopen", fake_urlopen)
    return state


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_fetch_writes_the_file_atomically(serve, tmp_path):
    serve["payload"] = b"model bytes"
    dest = tmp_path / "voices" / "m.onnx"
    assert _fetch("https://x/m.onnx", dest, sha256=sha(b"model bytes")) == 11
    assert dest.read_bytes() == b"model bytes"
    assert list(dest.parent.glob("*.part")) == []


def test_a_fetched_file_is_never_hashed_again(serve, tmp_path, monkeypatch):
    # The download already hashed every byte; the next install check must not read it again.
    serve["payload"] = b"model bytes"
    dest = tmp_path / "voices" / "m.onnx"
    _fetch("https://x/m.onnx", dest, sha256=sha(b"model bytes"))

    def hashed_again(path):
        raise AssertionError(f"{path} was hashed again")

    monkeypatch.setattr(hashing_mod, "file_sha256", hashed_again)
    assert hashing_mod.cached_file_sha256(dest) == sha(b"model bytes")


@pytest.mark.skipif(os.name != "posix", reason="file modes are POSIX-only")
def test_fetched_models_are_readable_by_other_users(serve, tmp_path):
    # mkstemp creates 0600; a model fetched with sudo must still load in the
    # service account and in an unprivileged `doctor`.
    serve["payload"] = b"model bytes"
    dest = tmp_path / "voices" / "m.onnx"
    _fetch("https://x/m.onnx", dest)
    assert stat.S_IMODE(dest.stat().st_mode) == 0o644


def test_fetch_refuses_bytes_that_do_not_match_the_pin(serve, tmp_path):
    serve["payload"] = b"something else entirely"
    dest = tmp_path / "m.onnx"
    with pytest.raises(IntegrityError):
        _fetch("https://x/m.onnx", dest, sha256=sha(b"model bytes"))
    # Nothing is left where the engine would load it.
    assert list(tmp_path.iterdir()) == []


def test_fetch_reports_http_errors(serve, tmp_path):
    serve["error"] = urllib.error.HTTPError("https://x", 404, "nf", {}, None)
    with pytest.raises(DownloadError, match="HTTP 404"):
        _fetch("https://x/m.onnx", tmp_path / "m.onnx")
    assert list(tmp_path.iterdir()) == []


def test_fetch_explains_network_failure(serve, tmp_path):
    serve["error"] = urllib.error.URLError("no route")
    with pytest.raises(DownloadError, match="air-gapped"):
        _fetch("https://x/m.onnx", tmp_path / "m.onnx")
    assert list(tmp_path.iterdir()) == []


def test_fetch_rejects_an_empty_response(serve, tmp_path):
    serve["payload"] = b""
    with pytest.raises(DownloadError, match="empty"):
        _fetch("https://x/m.onnx", tmp_path / "m.onnx")
    assert list(tmp_path.iterdir()) == []


def test_fetch_wraps_a_mid_download_timeout(serve, tmp_path):
    # A socket timeout is an OSError, not a URLError; before the fix it escaped
    # raw and ended provisioning in a traceback.
    serve["error"] = TimeoutError("timed out")
    with pytest.raises(DownloadError, match="failed"):
        _fetch("https://x/m.onnx", tmp_path / "m.onnx")
    assert list(tmp_path.iterdir()) == []  # no .part left behind


def test_fetch_wraps_an_incomplete_read(serve, tmp_path):
    # IncompleteRead is an http.client.HTTPException, not an OSError, so it
    # needs its own arm of the handler.
    import http.client

    serve["error"] = http.client.IncompleteRead(b"partial")
    with pytest.raises(DownloadError):
        _fetch("https://x/m.onnx", tmp_path / "m.onnx")
    assert list(tmp_path.iterdir()) == []


class CountedResponse:
    """A response handing out ``chunks`` one read at a time, counting the reads."""

    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.reads = 0

    def read(self, size=-1):
        self.reads += 1
        return self.chunks.pop(0) if self.chunks else b""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None


def test_a_download_larger_than_the_catalogue_records_is_stopped(tmp_path, monkeypatch):
    # A wrong or hostile server cannot fill the disk: the recorded size bounds every file.
    model_response = CountedResponse([b"x" * 600] * 5)
    responses = {"https://x/v.onnx": model_response, "https://x/v.onnx.json": FakeResponse(b"{}")}
    monkeypatch.setattr(
        download_mod.urllib.request, "urlopen", lambda url, timeout=None: responses[url]
    )
    profile = VoiceProfile(
        id="v", name="v", language="en_US", gender="unspecified",
        model="v.onnx", config="v.onnx.json",
        model_url="https://x/v.onnx", config_url="https://x/v.onnx.json",
        model_size_bytes=1000, config_size_bytes=2,
    )
    voices_dir = tmp_path / "voices"
    with pytest.raises(DownloadError, match="more than the 1000 bytes the catalogue records"):
        download_voice(profile, voices_dir)
    assert model_response.reads == 2
    assert list(voices_dir.iterdir()) == []


def test_verify_voice_reports_an_unreadable_model_instead_of_crashing(
    tmp_path, monkeypatch
):
    # Every site upgraded from 0.0.4 has sudo-downloaded 0600 models; doctor
    # must say which file is unreadable, not die with a PermissionError.
    profile = make_profile()
    (tmp_path / "v.onnx").write_bytes(b"model")
    (tmp_path / "v.onnx.json").write_bytes(b"{}")

    def denied(path):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(download_mod, "file_sha256", denied)
    problems = verify_voice(profile, tmp_path)
    assert problems
    assert all("cannot read" in p for p in problems)


def make_profile(model=b"model", config=b"{}"):
    return VoiceProfile(
        id="v", name="v", language="en_US", gender="unspecified",
        model="v.onnx", config="v.onnx.json",
        model_url="https://x/v.onnx", config_url="https://x/v.onnx.json",
        model_sha256=sha(model), config_sha256=sha(config),
    )


def test_download_voice_skips_files_already_present(serve, tmp_path):
    (tmp_path / "v.onnx").write_bytes(b"model")
    (tmp_path / "v.onnx.json").write_bytes(b"{}")
    results = download_voice(make_profile(), tmp_path)
    assert [r.skipped for r in results] == [True, True]
    assert serve["urls"] == []


def test_download_voice_force_refetches(serve, tmp_path):
    (tmp_path / "v.onnx").write_bytes(b"old")
    serve["payload"] = b"model"
    profile = make_profile(model=b"model", config=b"model")
    results = download_voice(profile, tmp_path, force=True)
    assert [r.skipped for r in results] == [False, False]
    assert (tmp_path / "v.onnx").read_bytes() == b"model"


def test_download_voice_without_url_is_an_error(tmp_path):
    profile = VoiceProfile(
        id="v", name="v", language="en_US", gender="unspecified",
        model="v.onnx", config="v.onnx.json",
    )
    with pytest.raises(DownloadError, match="no download URL"):
        download_voice(profile, tmp_path)


def test_verify_voice_reports_only_mismatches(tmp_path):
    profile = make_profile()
    (tmp_path / "v.onnx").write_bytes(b"model")
    (tmp_path / "v.onnx.json").write_bytes(b"tampered")
    problems = verify_voice(profile, tmp_path)
    assert len(problems) == 1
    assert "v.onnx.json" in problems[0]


def test_verify_voice_ignores_unpinned_and_missing_files(tmp_path):
    unpinned = VoiceProfile(
        id="v", name="v", language="en_US", gender="unspecified",
        model="v.onnx", config="v.onnx.json",
    )
    (tmp_path / "v.onnx").write_bytes(b"anything")
    assert verify_voice(unpinned, tmp_path) == []
    assert verify_voice(make_profile(), tmp_path / "empty") == []


# -- orphaned partial downloads ----------------------------------------------


def _orphan(directory, name, age_seconds, size=10):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_bytes(b"x" * size)
    stamp = time.time() - age_seconds
    os.utime(path, (stamp, stamp))
    return path


def test_download_sweeps_partial_files_from_an_interrupted_run(
    registry, fetched, tmp_path
):
    voices = tmp_path / "voices"
    stale = [
        _orphan(voices, ".syscon-tts-abc.part", 2 * 3600),
        _orphan(voices, "tmpold.part", 2 * 3600),  # from 0.0.4 / 0.1.0
    ]
    live = _orphan(voices, ".syscon-tts-live.part", 5)  # another run, mid-file
    model = _orphan(voices, "en_US-kristin-medium.onnx", 2 * 3600)
    notes = []

    download_voices(registry, voices, language="en-us", on_progress=notes.append)

    assert not any(path.exists() for path in stale)
    assert live.exists() and model.exists()
    assert any("removed 2 partial download" in note for note in notes)


def test_checksum_mismatch_leaves_no_file(serve, tmp_path):
    # A changed or tampered upstream file must never appear where the engine loads models.
    voices_dir = tmp_path / "voices"
    serve["payload"] = b"not the pinned model"
    with pytest.raises(IntegrityError):
        download_voice(make_profile(), voices_dir)
    assert list(voices_dir.iterdir()) == []


def test_held_voice_is_refused(registry, fetched, tmp_path):
    with pytest.raises(LicenseReviewRequired, match="--accept-license"):
        download_voices(registry, tmp_path, voice_ids=["en_us_kristin", "zh_cn_huayan"])
    assert fetched == []


def test_download_voice_refetches_a_present_file_whose_hash_differs(serve, tmp_path):
    # The voice was re-pinned under the same file name (the lessac-lineage
    # es_mx_ald): the old file must not be kept as if it were the new one.
    (tmp_path / "v.onnx").write_bytes(b"old lessac model")
    (tmp_path / "v.onnx.json").write_bytes(b"{}")
    serve["payload"] = b"model"
    results = download_voice(make_profile(), tmp_path)
    assert [r.skipped for r in results] == [False, True]
    assert (tmp_path / "v.onnx").read_bytes() == b"model"
    assert serve["urls"] == ["https://x/v.onnx"]


def _sized_profile(voice_id, model, size_in_bytes):
    return VoiceProfile(
        id=voice_id, name=voice_id, language="en_US", gender="unspecified",
        model=model, config=f"{model}.json", model_sha256="a" * 64, config_sha256="b" * 64,
        model_size_bytes=size_in_bytes, config_size_bytes=0,
    )


def test_download_refused_below_2_gb_free(serve, tmp_path, monkeypatch):
    voices_dir = tmp_path / "voices"
    free_bytes = FREE_SPACE_RESERVE_BYTES + 50 * MEGABYTE
    usage = DiskUsage(10**12, 0, free_bytes)
    monkeypatch.setattr(download_mod.shutil, "disk_usage", lambda path: usage)
    manifest = tmp_path / "voices.json"
    entry = {
        "id": "big", "name": "Big", "language": "en_US", "model": "big.onnx",
        "config": "big.onnx.json", "model_url": "https://x/big.onnx",
        "config_url": "https://x/big.onnx.json", "model_sha256": "a" * 64,
        "config_sha256": "b" * 64, "model_size_bytes": 60 * MEGABYTE, "config_size_bytes": 5000,
        "license": "CC0",
    }
    manifest.write_text(json.dumps({"voices": [entry]}), encoding="utf-8")
    registry = VoiceRegistry.from_manifest(manifest, voices_dir)

    with pytest.raises(InsufficientDiskSpaceError) as excinfo:
        download_voices(registry, voices_dir, voice_ids=["big"])

    assert str(excinfo.value) == (
        "Not enough disk space to download big: 61 MB is needed, 2098 MB is free, "
        "and 2048 MB must stay free."
    )
    assert serve["urls"] == []
    assert not voices_dir.exists() or list(voices_dir.iterdir()) == []


def test_free_space_counts_a_shared_model_once(tmp_path, monkeypatch):
    # Every libritts-high speaker is its own voice, but they share one model file.
    free_bytes = FREE_SPACE_RESERVE_BYTES + 150 * MEGABYTE
    usage = DiskUsage(10**12, 0, free_bytes)
    monkeypatch.setattr(download_mod.shutil, "disk_usage", lambda path: usage)
    speakers = [_sized_profile(f"s{index}", "shared.onnx", 137 * MEGABYTE) for index in range(3)]
    check_free_space(speakers, tmp_path)


def test_free_space_ignores_files_already_installed(tmp_path, monkeypatch):
    model_bytes = b"installed model"
    (tmp_path / "m.onnx").write_bytes(model_bytes)
    (tmp_path / "m.onnx.json").write_bytes(b"{}")
    profile = VoiceProfile(
        id="m", name="m", language="en_US", gender="unspecified", model="m.onnx",
        config="m.onnx.json", model_sha256=sha(model_bytes), config_sha256=sha(b"{}"),
        model_size_bytes=500 * MEGABYTE, config_size_bytes=2,
    )
    usage = DiskUsage(10**12, 0, FREE_SPACE_RESERVE_BYTES)
    monkeypatch.setattr(download_mod.shutil, "disk_usage", lambda path: usage)
    check_free_space([profile], tmp_path)


def test_free_space_counts_downloads_already_queued(tmp_path, monkeypatch):
    # Two requests that each fit alone must not both pass the pre-check.
    usage = DiskUsage(10**12, 0, FREE_SPACE_RESERVE_BYTES + 100 * MEGABYTE)
    monkeypatch.setattr(download_mod.shutil, "disk_usage", lambda path: usage)
    queued = _sized_profile("a", "a.onnx", 60 * MEGABYTE)
    requested = _sized_profile("b", "b.onnx", 60 * MEGABYTE)
    check_free_space([requested], tmp_path)
    with pytest.raises(InsufficientDiskSpaceError, match="Not enough disk space to download b: "):
        check_free_space([requested], tmp_path, pending_profiles=[queued])


def test_a_queued_download_that_would_break_the_reserve_fails(tmp_path, monkeypatch):
    # The reserve is checked again just before each queued download, as the
    # downloads before it use up the space.
    downloaded = []

    def fake_download_voice(profile, voices_dir, force=False, on_progress=None):
        downloaded.append(profile.id)
        return []

    def shrinking_disk_usage(path):
        used_bytes = 60 * MEGABYTE * len(downloaded)
        return DiskUsage(10**12, used_bytes, FREE_SPACE_RESERVE_BYTES + 100 * MEGABYTE - used_bytes)

    monkeypatch.setattr(download_mod, "download_voice", fake_download_voice)
    monkeypatch.setattr(download_mod.shutil, "disk_usage", shrinking_disk_usage)
    queue = DownloadQueue(tmp_path)
    queue.submit([
        _sized_profile("a", "a.onnx", 60 * MEGABYTE),
        _sized_profile("b", "b.onnx", 60 * MEGABYTE),
    ])
    assert queue.wait_until_idle(5)

    assert downloaded == ["a"]
    assert queue.status("b", is_installed=False) == (
        "failed",
        "Not enough disk space to download b: 60 MB is needed, 2088 MB is free, "
        "and 2048 MB must stay free.",
    )


def test_the_download_queue_sweeps_partial_files_before_each_download(tmp_path, monkeypatch):
    # The service runs for months; a download killed mid-file must not leave its
    # partial model behind until the next restart.
    swept_before = []

    def fake_download_voice(profile, voices_dir, force=False, on_progress=None):
        swept_before.append(not orphan.exists())
        orphan.write_bytes(b"half of the next model")
        os.utime(orphan, (time.time() - 2 * 3600, time.time() - 2 * 3600))
        return []

    monkeypatch.setattr(download_mod, "download_voice", fake_download_voice)
    monkeypatch.setattr(
        download_mod.shutil, "disk_usage", lambda path: DiskUsage(10**13, 0, 10**13)
    )
    orphan = _orphan(tmp_path, ".syscon-tts-killed.part", 2 * 3600)
    queue = DownloadQueue(tmp_path)
    queue.submit([
        _sized_profile("a", "a.onnx", MEGABYTE),
        _sized_profile("b", "b.onnx", MEGABYTE),
    ])
    assert queue.wait_until_idle(5)
    assert swept_before == [True, True]


def test_fetch_uses_the_sweepable_temp_name(serve, tmp_path, monkeypatch):
    made = []
    real = download_mod.tempfiles.make_temp

    def spy(directory):
        fd, path = real(directory)
        made.append(path.name)
        return fd, path

    monkeypatch.setattr(download_mod.tempfiles, "make_temp", spy)
    serve["payload"] = b"model bytes"
    _fetch("https://x/m.onnx", tmp_path / "voices" / "m.onnx")
    assert made[0].startswith(".syscon-tts-") and made[0].endswith(".part")
