"""HTTP API version 1 tests; ``docs/HTTP_API.md`` is the contract.

Most tests inject a fake engine; the worker tests drive the real worker ``create_app`` builds.
"""

import collections
import hashlib
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path

import pytest
from catalogue_fixtures import placeholder_catalogue

pytest.importorskip("fastapi", reason="HTTP server is an optional extra")

from fastapi.testclient import TestClient  # noqa: E402

from syscon_tts import alerts as alerts_mod  # noqa: E402
from syscon_tts import api as api_mod  # noqa: E402
from syscon_tts import download as download_mod  # noqa: E402
from syscon_tts import engine as engine_mod  # noqa: E402
from syscon_tts import worker as worker_mod  # noqa: E402
from syscon_tts.api import create_app  # noqa: E402
from syscon_tts.config import Settings, load_settings  # noqa: E402
from syscon_tts.engine import SynthesisError, SynthesisUnavailableError  # noqa: E402
from syscon_tts.voices import VoiceNotInstalledError, VoiceUnavailableError  # noqa: E402
from syscon_tts.worker import (  # noqa: E402
    _CRASH_SENTINEL,
    _HANG_SENTINEL,
    _SILENCE_SENTINEL,
    WorkerCrashedError,
    WorkerEngine,
    WorkerTimeoutError,
)

#: Every field ``GET /voices`` returns per voice in API version 1.
VOICE_FIELDS = {
    "id", "language", "name", "license", "lineage", "requires_license_review",
    "speaker_id", "review_status", "is_shown_by_default", "is_language_default",
    "is_installed", "unavailable_reason", "download_status", "download_error",
}


class FakeEngine:
    """Stands in for the synthesis engine; records calls, returns canned audio."""

    def __init__(self, audio=b"RIFF\x24\x00\x00\x00WAVEfake"):
        self.audio = audio
        self.calls = []
        self.error = None
        self.closed = False

    def synthesize_wav(self, text, voice_id, speed=1.0, sentence_silence=0.2):
        self.calls.append((text, voice_id, speed, sentence_silence))
        if self.error is not None:
            raise self.error
        return self.audio

    def close(self):
        self.closed = True


def _settings(tmp_path, **overrides):
    """Settings over the test catalogue, pinned to the placeholder files :func:`_install` writes."""
    values = {
        "voices_manifest": placeholder_catalogue(tmp_path / "catalogue"),
        "data_dir": tmp_path / "data",
        "voices_dir": tmp_path / "voices",
        "alerts_dir": tmp_path / "alerts",
        "default_voice": "en_us_kristin",
    }
    values.update(overrides)
    return Settings(**values)


def _install(settings, model_file_name):
    """Put non-empty placeholder model files in the voices directory."""
    settings.voices_dir.mkdir(parents=True, exist_ok=True)
    (settings.voices_dir / model_file_name).write_bytes(b"model")
    (settings.voices_dir / f"{model_file_name}.json").write_text("{}", encoding="utf-8")


@pytest.fixture
def no_addon(monkeypatch, tmp_path):
    """No addon.json beside this environment, as under pip."""
    monkeypatch.setattr(api_mod, "addon_manifest_path", lambda: tmp_path / "no-addon.json")


@pytest.fixture
def engine():
    return FakeEngine()


@pytest.fixture
def client(tmp_path, engine, no_addon, monkeypatch):
    monkeypatch.setattr(api_mod, "piper_available", lambda: True)
    app = create_app(_settings(tmp_path), engine=engine)
    with TestClient(app) as test_client:
        yield test_client


def _error(response):
    body = response.json()
    assert set(body) == {"code", "detail"}, body
    assert isinstance(body["detail"], str) and body["detail"]
    return body["code"]


# -- /health ----------------------------------------------------------------------


def test_health_reports_api_version_1(client):
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["api_version"] == 1
    assert body["engine_license"] == "GPL-3.0-or-later"
    assert body["syscon_tts_version"]
    assert "piper_tts_version" in body
    assert body["voices_total"] >= 6


def test_health_status_is_ok_only_when_a_voice_can_be_spoken(client, tmp_path):
    body = client.get("/health").json()
    assert body["status"] == "unavailable"  # no voice installed yet
    assert "installed" in body["unavailable_reason"]
    _install(_settings(tmp_path), "en_US-kristin-medium.onnx")
    body = client.get("/health").json()
    assert body["status"] == "ok"
    assert body["unavailable_reason"] is None


def test_health_status_is_not_ok_without_piper(client, tmp_path, monkeypatch):
    _install(_settings(tmp_path), "en_US-kristin-medium.onnx")
    monkeypatch.setattr(api_mod, "piper_available", lambda: False)
    body = client.get("/health").json()
    assert body["status"] == "unavailable"
    assert "piper" in body["unavailable_reason"].lower()


def test_health_status_ignores_installed_held_voices(client, tmp_path):
    _install(_settings(tmp_path), "zh_CN-huayan-medium.onnx")  # held for review
    assert client.get("/health").json()["status"] == "unavailable"


@pytest.mark.skipif(not engine_mod.piper_available(), reason="needs a working Piper")
def test_health_is_not_ok_when_espeak_ng_cannot_load(tmp_path, engine, no_addon, monkeypatch):
    # importing piper alone does not load its compiled espeak-ng bridge.
    _install(_settings(tmp_path), "en_US-kristin-medium.onnx")
    with TestClient(create_app(_settings(tmp_path), engine=engine)) as client:
        assert client.get("/health").json()["status"] == "ok"
        monkeypatch.setitem(sys.modules, "piper.espeakbridge", None)
        body = client.get("/health").json()
    assert body["status"] == "unavailable"
    assert "piper" in body["unavailable_reason"].lower()


def test_health_reports_the_addon_version_from_addon_json(tmp_path, engine, monkeypatch):
    addon_json = tmp_path / "addon.json"
    addon_json.write_text('{\n"addon_version": 3,\n"api_version": 1\n}\n', encoding="utf-8")
    monkeypatch.setattr(api_mod, "addon_manifest_path", lambda: addon_json)
    with TestClient(create_app(_settings(tmp_path), engine=engine)) as client:
        assert client.get("/health").json()["addon_version"] == 3


def test_health_has_no_addon_version_without_addon_json(client):
    body = client.get("/health").json()
    assert "addon_version" not in body
    assert "addon_minor_version" not in body
    assert body["api_version"] == 1


@pytest.mark.parametrize(
    "content", ["not json", '{"addon_version": "3"}', '{"addon_version": true}', "[]"]
)
def test_unreadable_addon_json_reports_no_addon_version(tmp_path, engine, monkeypatch, content):
    addon_json = tmp_path / "addon.json"
    addon_json.write_text(content, encoding="utf-8")
    monkeypatch.setattr(api_mod, "addon_manifest_path", lambda: addon_json)
    with TestClient(create_app(_settings(tmp_path), engine=engine)) as client:
        assert "addon_version" not in client.get("/health").json()


def _health_with_addon_json(tmp_path, engine, monkeypatch, content):
    """The ``/health`` body of a service whose ``addon.json`` holds ``content``."""
    addon_json = tmp_path / "addon.json"
    addon_json.write_text(content, encoding="utf-8")
    monkeypatch.setattr(api_mod, "addon_manifest_path", lambda: addon_json)
    with TestClient(create_app(_settings(tmp_path), engine=engine)) as client:
        return client.get("/health").json()


@pytest.mark.parametrize("minor", [0, 2, 10])
def test_health_reports_the_addon_minor_version_from_addon_json(
    tmp_path, engine, monkeypatch, minor
):
    content = f'{{\n"addon_version": 1,\n"addon_minor_version": {minor},\n"api_version": 1\n}}\n'
    body = _health_with_addon_json(tmp_path, engine, monkeypatch, content)
    assert body["addon_version"] == 1
    assert body["addon_minor_version"] == minor


def test_health_has_no_addon_minor_version_when_addon_json_has_none(
    tmp_path, engine, monkeypatch, caplog
):
    # Every add-on built before the 1.n numbering; a caller reads it as 1.0.
    content = '{\n"addon_version": 1,\n"api_version": 1\n}\n'
    with caplog.at_level(logging.WARNING, logger="syscon_tts.api"):
        body = _health_with_addon_json(tmp_path, engine, monkeypatch, content)
    assert body["addon_version"] == 1
    assert "addon_minor_version" not in body
    assert "add-on manifest" not in caplog.text


@pytest.mark.parametrize("minor", ['"2"', "true", "-1", "1.5", "null"])
def test_a_malformed_addon_minor_version_is_left_out_with_a_warning(
    tmp_path, engine, monkeypatch, caplog, minor
):
    content = f'{{\n"addon_version": 1,\n"addon_minor_version": {minor},\n"api_version": 1\n}}\n'
    with caplog.at_level(logging.WARNING, logger="syscon_tts.api"):
        body = _health_with_addon_json(tmp_path, engine, monkeypatch, content)
    assert body["addon_version"] == 1
    assert "addon_minor_version" not in body
    assert "addon_minor_version" in caplog.text


@pytest.mark.parametrize(
    "content",
    ['{"addon_version": "1", "addon_minor_version": 2}', '{"addon_minor_version": 2}'],
)
def test_no_addon_minor_version_without_a_readable_addon_version(
    tmp_path, engine, monkeypatch, content
):
    body = _health_with_addon_json(tmp_path, engine, monkeypatch, content)
    assert "addon_version" not in body
    assert "addon_minor_version" not in body


def test_addon_json_is_looked_for_beside_the_running_environment(monkeypatch, tmp_path):
    monkeypatch.setattr(api_mod.sys, "prefix", str(tmp_path / "plantstar-tts" / "venv"))
    assert api_mod.addon_manifest_path() == tmp_path / "plantstar-tts" / "addon.json"


# -- /voices ----------------------------------------------------------------------


def test_voices_returns_the_v1_fields(client):
    body = client.get("/voices").json()
    assert body["default_voice"] == "en_us_kristin"
    assert {voice["id"] for voice in body["voices"]} >= {"en_us_kristin", "es_mx_ald"}
    for voice in body["voices"]:
        assert set(voice) == VOICE_FIELDS
        assert voice["download_status"] == "not_downloaded"
        assert voice["is_installed"] is False


def test_voices_reflects_files_installed_after_start(client, tmp_path):
    # An offline import lands files in the voices directory; no restart needed.
    _install(_settings(tmp_path), "en_US-kristin-medium.onnx")
    voices = {voice["id"]: voice for voice in client.get("/voices").json()["voices"]}
    assert voices["en_us_kristin"]["is_installed"] is True
    assert voices["en_us_kristin"]["download_status"] == "installed"


def test_voices_does_not_count_a_file_that_does_not_match_the_catalogue(client, tmp_path):
    # An old file under a re-pinned name (the lessac-lineage es_mx_ald) is not installed.
    settings = _settings(tmp_path)
    _install(settings, "es_MX-ald-medium.onnx")
    (settings.voices_dir / "es_MX-ald-medium.onnx").write_bytes(b"old lessac-lineage model")
    voices = {voice["id"]: voice for voice in client.get("/voices").json()["voices"]}
    assert voices["es_mx_ald"]["is_installed"] is False
    assert voices["es_mx_ald"]["download_status"] == "not_downloaded"
    assert client.get("/health").json()["voices_installed"] == 0


def test_installed_voices_are_hashed_at_startup(tmp_path, engine, no_addon, monkeypatch):
    # Hashing every installed model is slow the first time; at startup it keeps
    # the first /health and /voices inside a caller's short timeout.
    settings = _settings(tmp_path)
    _install(settings, "en_US-kristin-medium.onnx")
    from syscon_tts import hashing as hashing_mod

    hashed_paths = []
    real_file_sha256 = hashing_mod.file_sha256

    def recording_file_sha256(path):
        hashed_paths.append(path)
        return real_file_sha256(path)

    monkeypatch.setattr(hashing_mod, "file_sha256", recording_file_sha256)
    app = create_app(settings, engine=engine)
    with TestClient(app) as client:
        model_path = settings.voices_dir / "en_US-kristin-medium.onnx"
        assert model_path in hashed_paths
        hashed_paths.clear()
        assert client.get("/voices").status_code == 200
        assert hashed_paths == []


def test_startup_removes_partial_downloads_an_earlier_service_left(tmp_path, engine, no_addon):
    settings = _settings(tmp_path)
    settings.voices_dir.mkdir(parents=True)
    orphan = settings.voices_dir / ".syscon-tts-killed.part"
    orphan.write_bytes(b"half a model")
    stamp = time.time() - 2 * 3600
    os.utime(orphan, (stamp, stamp))
    in_progress = settings.voices_dir / ".syscon-tts-running.part"
    in_progress.write_bytes(b"a download another process is writing")
    with TestClient(create_app(settings, engine=engine)):
        assert not orphan.exists()
        assert in_progress.exists()


def test_voices_reports_a_held_voice_as_unavailable(client):
    voices = {voice["id"]: voice for voice in client.get("/voices").json()["voices"]}
    assert voices["zh_cn_huayan"]["requires_license_review"] is True
    assert "license review" in voices["zh_cn_huayan"]["unavailable_reason"]
    assert voices["en_us_kristin"]["unavailable_reason"] is None


def test_voices_filters_by_language(client):
    body = client.get("/voices", params={"language": "es-mx"}).json()
    assert body["voices"][0]["id"] == "es_mx_ald"


def test_discovery_and_overlay_are_off_in_the_service(tmp_path, engine, no_addon):
    overlay = tmp_path / "overlay.json"
    entry = {"id": "site_voice", "name": "Site", "language": "en_US",
             "model": "site.onnx", "config": "site.onnx.json"}
    overlay.write_text(json.dumps({"voices": [entry]}), encoding="utf-8")
    settings = _settings(tmp_path, extra_manifest=overlay)
    _install(settings, "en_US-dropped-medium.onnx")  # unclaimed: discovery would offer it
    with TestClient(create_app(settings, engine=engine)) as client:
        ids = {voice["id"] for voice in client.get("/voices").json()["voices"]}
        assert "site_voice" not in ids
        assert "en_us_dropped_medium" not in ids
        response = client.post("/synthesize", json={"text": "Hi", "voice": "site_voice"})
        assert response.status_code == 404


def _chinese_manifest(tmp_path, file_sha256s):
    entry = {"id": "zh_voice", "name": "Zh", "language": "zh_CN", "license": "CC0",
             "model": "zh.onnx", "config": "zh.onnx.json"}
    english = {"id": "en_voice", "name": "En", "language": "en_US", "license": "CC0",
               "model": "en.onnx", "config": "en.onnx.json"}
    manifest = tmp_path / "zh_voices.json"
    content = {"voices": [entry, english], "chinese_support": {"file_sha256s": file_sha256s}}
    manifest.write_text(json.dumps(content), encoding="utf-8")
    return manifest


def test_chinese_support_is_checked_at_startup(tmp_path, engine, no_addon, monkeypatch):
    # Hashing the g2pW model is slow the first time; doing it at startup keeps
    # the first /health inside a caller's short timeout.
    checks = []

    def recording_check(chinese_support, data_dir):
        checks.append(data_dir)
        return None

    monkeypatch.setattr(api_mod, "chinese_support_problem", recording_check)
    app = create_app(_settings(tmp_path), engine=engine)
    assert checks == []
    with TestClient(app):
        assert checks == [tmp_path / "data"]


def test_health_names_the_reason_every_installed_voice_shares(
    tmp_path, engine, no_addon, monkeypatch
):
    # Only a Chinese voice is installed and Chinese support is missing: say that,
    # not that no voice is installed.
    monkeypatch.setattr(api_mod, "piper_available", lambda: True)
    manifest = _chinese_manifest(tmp_path, {"g2pW/g2pw.onnx": "a" * 64})
    settings = _settings(tmp_path, voices_manifest=manifest)
    _install(settings, "zh.onnx")
    with TestClient(create_app(settings, engine=engine)) as client:
        body = client.get("/health").json()
    assert body["status"] == "unavailable"
    assert body["voices_installed"] == 1
    assert body["unavailable_reason"].startswith("Chinese support is not installed")


def test_chinese_voice_shows_why_it_is_unavailable(tmp_path, engine, no_addon):
    data_dir = tmp_path / "data"
    (data_dir / "g2pW").mkdir(parents=True)
    (data_dir / "g2pW" / "g2pw.onnx").write_bytes(b"changed")
    tokenizer_ref = "huggingface/hub/models--bert-base-chinese/refs/main"
    (data_dir / tokenizer_ref).parent.mkdir(parents=True)
    (data_dir / tokenizer_ref).write_bytes(b"abc")
    file_sha256s = {
        "g2pW/g2pw.onnx": hashlib.sha256(b"original").hexdigest(),
        tokenizer_ref: hashlib.sha256(b"abc").hexdigest(),
    }
    settings = _settings(tmp_path, voices_manifest=_chinese_manifest(tmp_path, file_sha256s))
    with TestClient(create_app(settings, engine=engine)) as client:
        voices = {voice["id"]: voice for voice in client.get("/voices").json()["voices"]}
    assert "g2pW/g2pw.onnx" in voices["zh_voice"]["unavailable_reason"]
    assert voices["en_voice"]["unavailable_reason"] is None


# -- /synthesize ------------------------------------------------------------------


def test_synthesize_returns_wav(client, engine):
    response = client.post("/synthesize", json={"text": "Hello", "voice": "en_us_kristin"})
    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/wav"
    assert response.headers["x-voice"] == "en_us_kristin"
    assert response.content == engine.audio
    assert engine.calls == [("Hello", "en_us_kristin", 1.0, 0.2)]


def test_synthesize_uses_the_default_voice(client, engine):
    assert client.post("/synthesize", json={"text": "Hi"}).status_code == 200
    assert engine.calls[0][1] == "en_us_kristin"


def test_synthesize_ignores_a_format_field(client):
    # There is no mp3 in version 1; unknown fields are ignored.
    response = client.post("/synthesize", json={"text": "Hi", "format": "mp3"})
    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/wav"


def test_text_over_1000_characters_is_refused(tmp_path, engine, no_addon):
    # The service's own default, not a test override.
    with TestClient(create_app(_settings(tmp_path), engine=engine)) as client:
        assert client.post("/synthesize", json={"text": "x" * 1000}).status_code == 200
        response = client.post("/synthesize", json={"text": "x" * 1001})
    assert response.status_code == 413
    assert _error(response) == "text_too_long"
    assert len(engine.calls) == 1


def test_the_text_ceiling_stays_1000_whatever_the_setting(tmp_path, engine, no_addon, monkeypatch):
    # SYSCON_TTS_MAX_CHARS may lower the limit, never raise it past the contract.
    monkeypatch.setenv("SYSCON_TTS_MAX_CHARS", "5000")
    settings = load_settings(
        voices_dir=tmp_path / "voices", data_dir=tmp_path / "data", alerts_dir=tmp_path / "alerts"
    )
    assert settings.max_text_chars == 5000
    with TestClient(create_app(settings, engine=engine)) as client:
        response = client.post("/synthesize", json={"text": "x" * 1001})
    assert response.status_code == 413
    assert _error(response) == "text_too_long"
    assert engine.calls == []


def test_the_request_model_caps_text_at_1000_characters(client, engine):
    text_schema = api_mod.SynthesizeRequest.model_json_schema()["properties"]["text"]
    assert text_schema["maxLength"] == 1000
    # Refused by the model, still with the contract's 413 text_too_long.
    response = client.post("/synthesize", json={"text": "x" * 1001})
    assert response.status_code == 413
    assert _error(response) == "text_too_long"
    assert response.json()["detail"] == "Text is 1001 characters; the limit is 1000."
    assert engine.calls == []


def test_a_long_text_with_another_invalid_field_is_422(client):
    response = client.post("/synthesize", json={"text": "x" * 1001, "speed": 9})
    assert response.status_code == 422
    assert _error(response) == "invalid_request"


def test_a_body_that_is_not_utf8_is_an_invalid_request(client, engine):
    # FastAPI's own answer is a 400 the contract does not list.
    response = client.post(
        "/synthesize", content=b'{"text": "\xff"}', headers={"Content-Type": "application/json"}
    )

    assert response.status_code == 422
    assert _error(response) == "invalid_request"
    assert response.json()["detail"] == "The request body is not valid JSON."
    assert engine.calls == []


def test_download_refuses_more_voice_ids_than_the_cap(client, fake_downloads):
    response = client.post("/voices/download", json={"voice_ids": ["es_es_davefx"] * 1001})
    assert response.status_code == 422
    assert _error(response) == "invalid_request"
    assert "voice_ids" in response.json()["detail"]
    _wait_for_downloads(client)
    assert fake_downloads == []
    assert api_mod.MAX_DOWNLOAD_VOICE_IDS == 1000


def test_the_voice_id_cap_holds_the_whole_bundled_catalogue(tmp_path):
    bundled = load_settings(voices_dir=tmp_path / "voices", data_dir=tmp_path / "data")
    catalogue_size = len(api_mod.VoiceRegistry.from_settings(bundled).all())
    assert catalogue_size <= api_mod.MAX_DOWNLOAD_VOICE_IDS


def _oversized_download_body():
    padding = "x" * (64 * 1024)
    return json.dumps({"voice_ids": ["es_es_davefx"], "padding": padding}).encode("utf-8")


def test_a_body_declared_too_large_is_refused_unread(client, fake_downloads):
    response = client.post(
        "/voices/download", content=_oversized_download_body(),
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 413
    assert _error(response) == "request_too_large"
    _wait_for_downloads(client)
    assert fake_downloads == []


def test_a_streamed_body_that_grows_too_large_is_refused(client, fake_downloads):
    body = _oversized_download_body()

    def chunks():
        for start in range(0, len(body), 4096):
            yield body[start:start + 4096]

    response = client.post(
        "/voices/download", content=chunks(), headers={"content-type": "application/json"}
    )
    assert response.status_code == 413
    assert _error(response) == "request_too_large"
    _wait_for_downloads(client)
    assert fake_downloads == []


def test_a_lower_text_limit_still_applies(tmp_path, engine, no_addon):
    with TestClient(create_app(_settings(tmp_path, max_text_chars=100), engine=engine)) as client:
        assert client.post("/synthesize", json={"text": "x" * 101}).status_code == 413


def test_held_voice_is_refused_at_synthesize(client, engine):
    response = client.post("/synthesize", json={"text": "Ni hao", "voice": "zh_cn_huayan"})
    assert response.status_code == 409
    assert _error(response) == "voice_held"
    assert engine.calls == []


def test_unknown_voice_is_404(client, engine):
    response = client.post("/synthesize", json={"text": "Hi", "voice": "no_such_voice"})
    assert response.status_code == 404
    assert _error(response) == "unknown_voice"
    assert engine.calls == []


def test_blank_text_is_400(client):
    for text in ("", "   ", "\n\t"):
        response = client.post("/synthesize", json={"text": text})
        assert response.status_code == 400, text
        assert _error(response) == "empty_text"


@pytest.mark.parametrize(
    "error, status, code",
    [
        (VoiceNotInstalledError("not here"), 409, "voice_not_installed"),
        (VoiceUnavailableError("g2pW missing"), 409, "voice_unavailable"),
        (SynthesisUnavailableError("no piper"), 501, "synthesis_unavailable"),
        (SynthesisError("piper raised"), 500, "synthesis_failed"),
        (WorkerCrashedError("crashed"), 503, "worker_crashed"),
        (WorkerTimeoutError("hung"), 503, "worker_timeout"),
    ],
)
def test_engine_errors_map_to_v1_codes(client, engine, error, status, code):
    engine.error = error
    response = client.post("/synthesize", json={"text": "Hi"})
    assert response.status_code == status
    assert _error(response) == code


@pytest.mark.parametrize(
    "payload, status",
    [
        ({}, 422),                                   # text is required
        ({"text": "hi", "speed": 0.5}, 200),         # exactly the floor: allowed
        ({"text": "hi", "speed": 2.0}, 200),         # exactly the ceiling: allowed
        ({"text": "hi", "speed": 0}, 422),
        ({"text": "hi", "speed": 0.49}, 422),
        ({"text": "hi", "speed": 2.01}, 422),
        ({"text": "hi", "sentence_silence": 0}, 200),
        ({"text": "hi", "sentence_silence": -0.1}, 422),
        ({"text": "hi", "sentence_silence": 1.0}, 200),  # exactly the cap
        ({"text": "hi", "sentence_silence": 1.01}, 422),
    ],
)
def test_synthesize_validates_its_bounds(client, payload, status):
    response = client.post("/synthesize", json=payload)
    assert response.status_code == status
    if status == 422:
        assert _error(response) == "invalid_request"


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_speed_is_a_clean_422(client, bad):
    # A hand-built body can carry NaN; the error reply must still encode.
    response = client.post(
        "/synthesize",
        content=f'{{"text": "hi", "speed": {bad}}}',
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 422
    assert _error(response) == "invalid_request"


def test_unknown_path_and_method_use_the_error_shape(client):
    assert _error(client.get("/no/such/path")) == "not_found"
    assert _error(client.get("/synthesize")) == "method_not_allowed"


def test_busy_service_sheds_load_with_a_retryable_503(tmp_path, no_addon):
    in_synthesis = threading.Event()
    release = threading.Event()

    class BlockingEngine(FakeEngine):
        def synthesize_wav(self, *args, **kwargs):
            in_synthesis.set()
            release.wait(5)
            return self.audio

    settings = _settings(tmp_path, max_concurrent_synthesis=1)
    with TestClient(create_app(settings, engine=BlockingEngine())) as client:
        results = {}

        def first():
            results["first"] = client.post("/synthesize", json={"text": "one"}).status_code

        thread = threading.Thread(target=first)
        thread.start()
        assert in_synthesis.wait(5), "the first request never entered synthesis"
        second = client.post("/synthesize", json={"text": "two"})
        release.set()
        thread.join(5)

    assert results["first"] == 200
    assert second.status_code == 503
    assert _error(second) == "busy"
    assert second.headers["retry-after"] == "1"


# -- the real worker behind the service ---------------------------------------------


@pytest.fixture
def worker_client(tmp_path, no_addon, monkeypatch):
    """The service with the engine create_app builds itself: an isolated worker."""
    monkeypatch.setenv("SYSCON_TTS_WORKER_SELFTEST", "1")
    # A hang on a new worker's first request waits this long, not the real minute.
    monkeypatch.setattr(worker_mod, "FIRST_LOAD_TIMEOUT", 2.0)

    def build(**overrides):
        return TestClient(create_app(_settings(tmp_path, **overrides)))

    return build


def test_the_service_synthesizes_in_the_isolated_worker(worker_client):
    with worker_client() as client:
        assert isinstance(client.app.state.engine, WorkerEngine)


def test_the_service_uses_the_worker_even_where_piper_cannot_load(tmp_path, no_addon, monkeypatch):
    # The worker answers synthesis_unavailable for itself; the service never synthesizes in-process.
    monkeypatch.setattr(alerts_mod, "piper_available", lambda: False, raising=False)
    monkeypatch.setattr(api_mod, "piper_available", lambda: False)
    app = create_app(_settings(tmp_path))
    try:
        assert isinstance(app.state.engine, WorkerEngine)
    finally:
        app.state.engine.close()


def test_worker_isolation_is_always_on_in_the_service(tmp_path, no_addon, monkeypatch, caplog):
    monkeypatch.setenv("SYSCON_TTS_WORKER_ISOLATION", "0")
    settings = load_settings(
        voices_dir=tmp_path / "voices", data_dir=tmp_path / "data", alerts_dir=tmp_path / "alerts"
    )
    assert settings.worker_isolation is False
    with caplog.at_level(logging.WARNING, logger="syscon_tts.api"):
        app = create_app(settings)
    try:
        assert app.state.settings.worker_isolation is True
        assert isinstance(app.state.engine, WorkerEngine)
        assert "SYSCON_TTS_WORKER_ISOLATION" in caplog.text
    finally:
        app.state.engine.close()


def test_a_second_request_is_busy_rather_than_queued_on_the_worker(worker_client, monkeypatch):
    # The worker runs one synthesis at a time; a request admitted past that
    # would wait on its lock instead of getting the promised 503 busy.
    with worker_client(max_concurrent_synthesis=2, worker_timeout=2) as client:
        engine = client.app.state.engine
        original_synthesize_wav = engine.synthesize_wav
        in_synthesis = threading.Event()

        def entering_synthesize_wav(*args, **kwargs):
            in_synthesis.set()
            return original_synthesize_wav(*args, **kwargs)

        monkeypatch.setattr(engine, "synthesize_wav", entering_synthesize_wav)
        results = {}

        def first():
            results["first"] = client.post("/synthesize", json={"text": _HANG_SENTINEL})

        thread = threading.Thread(target=first)
        thread.start()
        assert in_synthesis.wait(5), "the first request never reached the worker"
        second = client.post("/synthesize", json={"text": "Machine 7 is down."})
        thread.join(10)

    assert second.status_code == 503
    assert _error(second) == "busy"
    assert _error(results["first"]) == "worker_timeout"


def test_a_worker_that_cannot_start_is_a_retryable_503(worker_client, monkeypatch):
    def failing_popen(*args, **kwargs):
        raise OSError("exec format error")

    monkeypatch.setattr(worker_mod.subprocess, "Popen", failing_popen)
    with worker_client() as client:
        response = client.post("/synthesize", json={"text": "Machine 7 is down."})
    assert response.status_code == 503
    assert _error(response) == "worker_crashed"


def test_worker_crash_leaves_service_answering(worker_client):
    with worker_client() as client:
        crashed = client.post("/synthesize", json={"text": _CRASH_SENTINEL})
        assert crashed.status_code == 503
        assert _error(crashed) == "worker_crashed"
        assert client.app.state.engine.worker_pid is None  # the dead worker was dropped

        assert client.get("/health").status_code == 200
        # The next request reaches a fresh worker, which answers for itself.
        after = client.post("/synthesize", json={"text": "Machine 7 is down."})
        assert after.status_code in (409, 501)
        assert _error(after) in ("voice_not_installed", "synthesis_unavailable")
        assert client.app.state.engine.worker_pid is not None


def test_worker_timeout_is_a_retryable_503(worker_client):
    with worker_client(worker_timeout=0.75) as client:
        response = client.post("/synthesize", json={"text": _HANG_SENTINEL})
        assert response.status_code == 503
        assert _error(response) == "worker_timeout"
        assert client.get("/health").status_code == 200
        # The hung worker was stopped; the retry reaches a fresh one and succeeds.
        after = client.post("/synthesize", json={"text": _SILENCE_SENTINEL})
        assert after.status_code == 200
        assert after.headers["content-type"] == "audio/wav"
        assert after.content.startswith(b"RIFF")


def test_health_answers_while_a_synthesis_is_hung(worker_client, monkeypatch):
    with worker_client(worker_timeout=3) as client:
        engine = client.app.state.engine
        original_synthesize_wav = engine.synthesize_wav
        in_synthesis = threading.Event()

        def entering_synthesize_wav(*args, **kwargs):
            in_synthesis.set()
            return original_synthesize_wav(*args, **kwargs)

        monkeypatch.setattr(engine, "synthesize_wav", entering_synthesize_wav)
        results = {}

        def hung():
            results["hung"] = client.post("/synthesize", json={"text": _HANG_SENTINEL})

        thread = threading.Thread(target=hung)
        thread.start()
        assert in_synthesis.wait(5), "the request never reached the worker"
        health = client.get("/health")
        is_still_hung = thread.is_alive()
        thread.join(10)

    assert health.status_code == 200
    assert health.json()["api_version"] == 1
    assert is_still_hung, "/health answered only after the hung synthesis ended"
    assert _error(results["hung"]) == "worker_timeout"


def test_shutdown_stops_the_worker(worker_client):
    with worker_client() as client:
        engine = client.app.state.engine
        client.post("/synthesize", json={"text": "Hi"})  # spawns the worker
    assert engine.worker_pid is None


# -- /voices/download -------------------------------------------------------------


@pytest.fixture
def fake_downloads(monkeypatch, tmp_path):
    """Replace the network fetch: a "download" writes the voice's two files."""
    fetched = []

    def fake_download_voice(profile, voices_dir, force=False, on_progress=None):
        fetched.append(profile.id)
        if profile.id == "es_es_carlfm":
            raise download_mod.DownloadError("HTTP 404 fetching the model")
        Path(voices_dir).mkdir(parents=True, exist_ok=True)
        (Path(voices_dir) / profile.model).write_bytes(b"model")
        (Path(voices_dir) / profile.config).write_text("{}", encoding="utf-8")
        return []

    monkeypatch.setattr(download_mod, "download_voice", fake_download_voice)
    # Room to spare, so the free-space check passes whatever disk runs the tests.
    disk_usage = collections.namedtuple("DiskUsage", "total used free")(10**13, 0, 10**13)
    monkeypatch.setattr(download_mod.shutil, "disk_usage", lambda path: disk_usage)
    return fetched


def _wait_for_downloads(client):
    assert client.app.state.downloads.wait_until_idle(5), "downloads never finished"


def test_voices_lists_a_new_download(client, fake_downloads):
    response = client.post("/voices/download", json={"voice_ids": ["es_es_davefx"]})
    assert response.status_code == 202
    assert response.json() == {"voices": [{"id": "es_es_davefx", "download_status": "queued"}]}
    _wait_for_downloads(client)
    voices = {voice["id"]: voice for voice in client.get("/voices").json()["voices"]}
    assert voices["es_es_davefx"]["download_status"] == "installed"
    assert voices["es_es_davefx"]["is_installed"] is True
    assert fake_downloads == ["es_es_davefx"]


def test_a_failed_download_reports_its_error(client, fake_downloads):
    client.post("/voices/download", json={"voice_ids": ["es_es_carlfm"]})
    _wait_for_downloads(client)
    voices = {voice["id"]: voice for voice in client.get("/voices").json()["voices"]}
    assert voices["es_es_carlfm"]["download_status"] == "failed"
    assert "HTTP 404" in voices["es_es_carlfm"]["download_error"]


def test_an_installed_voice_is_not_downloaded_again(client, fake_downloads, tmp_path):
    _install(_settings(tmp_path), "en_US-kristin-medium.onnx")
    response = client.post("/voices/download", json={"voice_ids": ["en_us_kristin"]})
    assert response.status_code == 202
    assert response.json()["voices"] == [{"id": "en_us_kristin", "download_status": "installed"}]
    _wait_for_downloads(client)
    assert fake_downloads == []


def test_download_refuses_unknown_ids_before_queueing(client, fake_downloads):
    response = client.post(
        "/voices/download", json={"voice_ids": ["es_es_davefx", "no_such_voice"]}
    )
    assert response.status_code == 409
    assert _error(response) == "unknown_voice"
    assert "no_such_voice" in response.json()["detail"]
    _wait_for_downloads(client)
    assert fake_downloads == []


def test_download_refuses_held_voices_before_queueing(client, fake_downloads):
    response = client.post(
        "/voices/download", json={"voice_ids": ["es_es_davefx", "zh_cn_huayan"]}
    )
    assert response.status_code == 409
    assert _error(response) == "voice_held"
    _wait_for_downloads(client)
    assert fake_downloads == []


def test_a_download_request_counts_the_voices_already_queued(
    tmp_path, engine, no_addon, monkeypatch
):
    # Each request fits alone; together they would break the 2 GB reserve.
    megabyte = 1024 * 1024
    disk_usage = collections.namedtuple("DiskUsage", "total used free")(
        10**12, 0, download_mod.FREE_SPACE_RESERVE_BYTES + 100 * megabyte
    )
    monkeypatch.setattr(download_mod.shutil, "disk_usage", lambda path: disk_usage)
    release = threading.Event()

    def blocked_download_voice(profile, voices_dir, force=False, on_progress=None):
        release.wait(5)
        return []

    monkeypatch.setattr(download_mod, "download_voice", blocked_download_voice)
    voices = [
        {"id": voice_id, "name": voice_id, "language": "en_US", "license": "CC0",
         "model": f"{voice_id}.onnx", "config": f"{voice_id}.onnx.json",
         "model_url": f"https://x/{voice_id}.onnx", "config_url": f"https://x/{voice_id}.onnx.json",
         "model_sha256": "a" * 64, "config_sha256": "b" * 64,
         "model_size_bytes": 60 * megabyte, "config_size_bytes": 5000}
        for voice_id in ("first", "second")
    ]
    manifest = tmp_path / "sized_voices.json"
    manifest.write_text(json.dumps({"voices": voices}), encoding="utf-8")
    settings = _settings(tmp_path, voices_manifest=manifest, default_voice="first")
    with TestClient(create_app(settings, engine=engine)) as client:
        first = client.post("/voices/download", json={"voice_ids": ["first"]})
        second = client.post("/voices/download", json={"voice_ids": ["second"]})
        release.set()
        assert client.app.state.downloads.wait_until_idle(5)
    assert first.status_code == 202
    assert second.status_code == 507
    assert _error(second) == "insufficient_disk_space"
    assert "to download second:" in second.json()["detail"]


def test_a_download_request_that_queues_nothing_new_is_not_refused_for_space(
    tmp_path, engine, no_addon, monkeypatch
):
    # The running download has already written part of its file, so the space it still needs is
    # less than its size; a request adding nothing to the queue must not count it again.
    megabyte = 1024 * 1024
    free_space = {"bytes": download_mod.FREE_SPACE_RESERVE_BYTES + 100 * megabyte}
    disk_usage_type = collections.namedtuple("DiskUsage", "total used free")
    monkeypatch.setattr(
        download_mod.shutil, "disk_usage",
        lambda path: disk_usage_type(10**12, 0, free_space["bytes"]),
    )
    download_started = threading.Event()
    release = threading.Event()

    def blocked_download_voice(profile, voices_dir, force=False, on_progress=None):
        download_started.set()
        release.wait(5)
        return []

    monkeypatch.setattr(download_mod, "download_voice", blocked_download_voice)
    voice = {
        "id": "first", "name": "first", "language": "en_US", "license": "CC0",
        "model": "first.onnx", "config": "first.onnx.json",
        "model_url": "https://x/first.onnx", "config_url": "https://x/first.onnx.json",
        "model_sha256": "a" * 64, "config_sha256": "b" * 64,
        "model_size_bytes": 60 * megabyte, "config_size_bytes": 5000,
    }
    manifest = tmp_path / "sized_voices.json"
    manifest.write_text(json.dumps({"voices": [voice]}), encoding="utf-8")
    settings = _settings(tmp_path, voices_manifest=manifest, default_voice="first")
    with TestClient(create_app(settings, engine=engine)) as client:
        first = client.post("/voices/download", json={"voice_ids": ["first"]})
        assert download_started.wait(5), "the queued download never started"
        free_space["bytes"] = download_mod.FREE_SPACE_RESERVE_BYTES + 50 * megabyte
        again = client.post("/voices/download", json={"voice_ids": ["first"]})
        empty = client.post("/voices/download", json={"voice_ids": []})
        release.set()
        assert client.app.state.downloads.wait_until_idle(5)

    assert first.status_code == 202
    assert again.status_code == 202
    assert empty.status_code == 202
    assert empty.json() == {"voices": []}


def test_download_refuses_when_disk_space_would_run_low(client, fake_downloads, monkeypatch):
    def too_full(profiles, voices_dir, **options):
        raise download_mod.InsufficientDiskSpaceError("Not enough disk space to download x.")

    monkeypatch.setattr(download_mod, "check_free_space", too_full)
    response = client.post("/voices/download", json={"voice_ids": ["es_es_davefx"]})
    assert response.status_code == 507
    assert _error(response) == "insufficient_disk_space"
    _wait_for_downloads(client)
    assert fake_downloads == []


def test_an_empty_download_request_queues_nothing(client, fake_downloads):
    response = client.post("/voices/download", json={"voice_ids": []})
    assert response.status_code == 202
    assert response.json() == {"voices": []}


# -- module import --------------------------------------------------------------------


def test_importing_the_module_builds_nothing():
    # Importing used to build an app, which read the environment and parsed
    # the manifest -- so a bad SYSCON_TTS_MANIFEST failed the *import*.
    import os
    import subprocess
    import sys

    env = dict(os.environ, SYSCON_TTS_MANIFEST=str(Path("/nonexistent/voices.json")))
    result = subprocess.run(
        [sys.executable, "-c", "import syscon_tts.api"],
        env=env, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr


def test_default_app_is_built_on_first_access(monkeypatch, tmp_path):
    monkeypatch.setenv("SYSCON_TTS_VOICES_DIR", str(tmp_path))
    monkeypatch.setattr(api_mod, "_default_app", None)
    app = api_mod.app
    assert app is api_mod.app  # cached after the first build
