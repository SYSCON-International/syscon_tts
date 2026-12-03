"""CLI smoke tests.

The command line is how a host gets provisioned and diagnosed, so a broken
command shows up as a failed install at a customer site. These run on every
platform: nothing here needs Piper.
"""

import hashlib
import io
import json
import os
import sys
import tarfile
import time
import types

import pytest
from test_alerts import FAKE_WAV
from test_catalogue import REVISION, FakePiperVoices, model_card

from syscon_tts import catalogue, cli
from syscon_tts.alerts import (
    AlertSynthesizer,
    add_fingerprint,
    alert_file_name,
    request_fingerprint,
)
from syscon_tts.cli import EXIT_UNAVAILABLE, main
from syscon_tts.config import ENV_NAMES
from syscon_tts.engine import SynthesisUnavailableError, TTSEngine


@pytest.fixture
def env(monkeypatch, tmp_path, fixture_catalogue):
    """Point the CLI at the fixture catalogue and empty, writable directories."""
    for name in ENV_NAMES.values():
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SYSCON_TTS_MANIFEST", str(fixture_catalogue))
    monkeypatch.setenv("SYSCON_TTS_DEFAULT_VOICE", "en_us_kristin")
    monkeypatch.setenv("SYSCON_TTS_VOICES_DIR", str(tmp_path / "voices"))
    monkeypatch.setenv("SYSCON_TTS_ALERTS_DIR", str(tmp_path / "alerts"))
    return tmp_path


def install_fake_voice(env, voice_id="en_us_kristin", is_matching=True):
    """Put placeholder model files where a voice is expected.

    With ``is_matching`` the fixture catalogue is re-pinned to them, so the voice is installed.
    """
    voices = env / "voices"
    voices.mkdir(exist_ok=True)
    stem = {"en_us_kristin": "en_US-kristin-medium"}[voice_id]
    (voices / f"{stem}.onnx").write_bytes(b"not the real model")
    (voices / f"{stem}.onnx.json").write_text("{}", encoding="utf-8")
    if is_matching:
        manifest_path = env / "fixture_voices.json"
        content = json.loads(manifest_path.read_text(encoding="utf-8"))
        for entry in content["voices"]:
            if entry["id"] == voice_id:
                entry["model_sha256"] = hashlib.sha256(b"not the real model").hexdigest()
                entry["config_sha256"] = hashlib.sha256(b"{}").hexdigest()
        manifest_path.write_text(json.dumps(content), encoding="utf-8")


# -- list-voices -------------------------------------------------------------


def test_list_voices_reports_license_state(env, capsys):
    assert main(["list-voices"]) == 0
    out = capsys.readouterr().out
    assert "en_us_kristin" in out
    assert "public domain" in out
    # The one voice that must not ship unreviewed is visibly marked.
    assert "review" in out


def test_list_voices_filters_by_language(env, capsys):
    assert main(["list-voices", "--language", "zh-hant"]) == 0
    rows = [
        line for line in capsys.readouterr().out.splitlines()
        if line.startswith(("en_", "es_", "zh_", "fr_", "de_"))
    ]
    assert [row.split()[0] for row in rows] == ["zh_cn_huayan"]


def test_list_voices_rejects_a_language_with_no_voices(env, capsys):
    assert main(["list-voices", "--language", "ja-jp"]) == 1


# -- doctor --------------------------------------------------------------------


def test_doctor_reports_the_environment(env, capsys):
    # Exit code is 1 here because no models are installed, which is the point:
    # provisioning should fail loudly rather than at the first announcement.
    assert main(["doctor"]) == 1
    captured = capsys.readouterr()
    assert "voices installed  0/7" in captured.out
    assert "default voice     en_us_kristin" in captured.out
    assert "data dir" in captured.out
    # The worker settings are visible, so an operator can see whether the
    # synthesis worker will run as root (C-65).
    assert "worker isolation  on" in captured.out
    assert "worker user       (current user)" in captured.out
    assert "download-voices" in captured.err


def test_doctor_flags_a_misconfigured_default_voice(env, monkeypatch, capsys):
    monkeypatch.setenv("SYSCON_TTS_DEFAULT_VOICE", "en_us_typo")
    assert main(["doctor"]) == 1
    assert "not in the catalogue" in capsys.readouterr().err


def test_doctor_reports_partial_downloads_without_removing_them(env, capsys):
    voices = env / "voices"
    voices.mkdir()
    orphan = voices / ".syscon-tts-abc.part"
    orphan.write_bytes(b"x" * 3_000_000)
    stamp = time.time() - 2 * 3600
    os.utime(orphan, (stamp, stamp))

    main(["doctor", "--quick"])

    assert "1 partial download(s) (3 MB)" in capsys.readouterr().out
    assert orphan.exists()  # doctor usually runs unprivileged: report only


def test_doctor_rejects_a_model_that_does_not_match_its_pin(env, capsys):
    install_fake_voice(env, is_matching=False)
    assert main(["doctor"]) == 1
    err = capsys.readouterr().err
    assert "en_US-kristin-medium.onnx does not match its pinned SHA-256" in err
    assert "download-voices --force en_us_kristin" in err


def test_doctor_language_flags_a_missing_locale_voice(env, capsys):
    # The default (English) voice is installed, so a bare doctor could say
    # "Ready." -- but the site announces in Spanish, whose voice was never
    # downloaded. --language must fail the gate instead of letting it go live
    # in English.
    install_fake_voice(env, "en_us_kristin")
    rc = main(["doctor", "--quick", "--language", "es-mx"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "es-mx" in err
    assert "not installed" in err


def test_doctor_fails_without_piper_on_every_platform(env, monkeypatch, capsys):
    # piper-tts is a plain dependency everywhere, so its absence is a broken
    # install, never a platform note.
    install_fake_voice(env)
    monkeypatch.setattr(cli, "piper_available", lambda: False)
    assert main(["doctor", "--quick"]) == 1
    err = capsys.readouterr().err
    assert "piper-tts" in err
    assert "[piper]" not in err


def test_doctor_quick_skips_hashing(env, capsys):
    install_fake_voice(env, is_matching=False)
    rc = main(["doctor", "--quick"])
    assert "SHA-256" not in capsys.readouterr().err
    # Still not "Ready" on a host without Piper; on one with it, it is.
    assert rc in (0, 1)


def test_doctor_prints_the_data_dir_the_service_reads(env, monkeypatch, capsys):
    monkeypatch.setenv("SYSCON_TTS_DATA_DIR", str(env / "data"))
    main(["doctor", "--quick"])
    out = capsys.readouterr().out
    assert f"data dir          {env / 'data'} (from SYSCON_TTS_DATA_DIR)" in out


def test_doctor_verdict_ignores_voices_the_service_does_not_offer(env, monkeypatch, capsys):
    # A model dropped into the voices directory is discovered by the library, never served.
    voices_dir = env / "voices"
    voices_dir.mkdir()
    (voices_dir / "en_US-site-medium.onnx").write_bytes(b"site model")
    (voices_dir / "en_US-site-medium.onnx.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("SYSCON_TTS_DEFAULT_VOICE", "en_us_site_medium")
    monkeypatch.setattr(cli, "piper_available", lambda: True)
    assert main(["doctor", "--quick"]) == 1
    captured = capsys.readouterr()
    assert "voices installed  0/7" in captured.out
    assert "Configured voice 'en_us_site_medium' is not in the catalogue" in captured.err


#: The Chinese support files the test catalogue records, relative to the data directory.
CHINESE_SUPPORT_FILES = {
    "g2pW/g2pw.onnx": b"g2pw model",
    "huggingface/hub/models--bert-base-chinese/refs/main": b"8f23c25",
}


def chinese_env(env, monkeypatch, is_supported):
    """A catalogue with US English and Mandarin installed, and Chinese support or not."""
    voices_dir = env / "voices"
    voices_dir.mkdir(exist_ok=True)
    entries = []
    for voice_id, language, stem in (
        ("en_us_kristin", "en_US", "en_US-kristin-medium"),
        ("zh_cn_chaowen_medium", "zh_CN", "zh_CN-chaowen-medium"),
    ):
        (voices_dir / f"{stem}.onnx").write_bytes(b"model")
        (voices_dir / f"{stem}.onnx.json").write_text("{}", encoding="utf-8")
        entries.append({
            "id": voice_id, "name": voice_id, "language": language, "license": "CC0",
            "model": f"{stem}.onnx", "config": f"{stem}.onnx.json",
            "model_sha256": hashlib.sha256(b"model").hexdigest(),
            "config_sha256": hashlib.sha256(b"{}").hexdigest(),
            "is_language_default": True,
        })
    data_dir = env / "data"
    if is_supported:
        for relative_path, data in CHINESE_SUPPORT_FILES.items():
            (data_dir / relative_path).parent.mkdir(parents=True, exist_ok=True)
            (data_dir / relative_path).write_bytes(data)
    file_sha256s = {
        relative_path: hashlib.sha256(data).hexdigest()
        for relative_path, data in CHINESE_SUPPORT_FILES.items()
    }
    manifest = env / "chinese_voices.json"
    content = {"voices": entries, "chinese_support": {"file_sha256s": file_sha256s}}
    manifest.write_text(json.dumps(content), encoding="utf-8")
    monkeypatch.setenv("SYSCON_TTS_MANIFEST", str(manifest))
    monkeypatch.setenv("SYSCON_TTS_DATA_DIR", str(data_dir))
    monkeypatch.setattr(cli, "piper_available", lambda: True)


def test_doctor_notes_missing_chinese_support_for_a_site_without_chinese(
    env, monkeypatch, capsys
):
    chinese_env(env, monkeypatch, is_supported=False)
    assert main(["doctor", "--quick"]) == 0
    out = capsys.readouterr().out
    assert "Note: Chinese voices are unavailable" in out
    assert "g2pW" in out


@pytest.mark.parametrize(
    "arguments, default_voices",
    [(["--language", "zh-hans"], None), ([], "zh-hans=zh_cn_chaowen_medium")],
    ids=["requested_language", "configured_voice"],
)
def test_doctor_fails_without_chinese_support_for_a_site_that_speaks_chinese(
    env, monkeypatch, capsys, arguments, default_voices
):
    chinese_env(env, monkeypatch, is_supported=False)
    if default_voices:
        monkeypatch.setenv("SYSCON_TTS_DEFAULT_VOICES", default_voices)
    assert main(["doctor", "--quick", *arguments]) == 1
    err = capsys.readouterr().err
    assert "Chinese voices are unavailable" in err
    assert "g2pW" in err


def test_doctor_probes_the_worker_with_a_requested_chinese_voice(env, monkeypatch, capsys):
    chinese_env(env, monkeypatch, is_supported=True)
    probes = []
    monkeypatch.setattr(
        cli, "_check_worker",
        lambda settings, voice_id, text=None: probes.append((voice_id, text)) or [],
    )
    assert main(["doctor", "--language", "zh-hans"]) == 0
    assert [voice_id for voice_id, _text in probes] == ["en_us_kristin", "zh_cn_chaowen_medium"]
    # A Chinese voice builds g2pW and its tokenizer only when it speaks, so the probe speaks.
    assert probes[1][1]


# -- alert ---------------------------------------------------------------------


def test_alert_serves_a_cache_hit_without_piper(env, capsys):
    # The Windows/macOS development path: audio generated on a Linux box plays
    # back everywhere.
    alerts = env / "alerts"
    alerts.mkdir(parents=True)
    name = alert_file_name("Press 4 fault", "en_us_kristin")
    fingerprint = request_fingerprint("Press 4 fault", "en_us_kristin", 1.0, 0.2)
    (alerts / f"{name}.wav").write_bytes(add_fingerprint(FAKE_WAV, fingerprint))

    assert main(["alert", "Press 4 fault"]) == 0
    assert "cached" in capsys.readouterr().out


def test_alert_on_a_host_without_piper_has_its_own_exit_code(env, monkeypatch, capsys):
    # Must differ from argparse's 2, so provisioning scripts can tell
    # "this host cannot synthesize" from "the command was mistyped".
    def unavailable(self, *args, **kwargs):
        raise SynthesisUnavailableError("no piper")

    monkeypatch.setattr(AlertSynthesizer, "ensure", unavailable)
    assert main(["alert", "Never generated"]) == EXIT_UNAVAILABLE == 69


def test_alert_usage_error_is_argparse_exit_two(env):
    with pytest.raises(SystemExit) as excinfo:
        main(["alert"])
    assert excinfo.value.code == 2


def test_alert_rejects_a_traversing_file_name(env, capsys):
    assert main(["alert", "x", "--file-name", "../escaped"]) == 1
    assert "not allowed" in capsys.readouterr().err
    assert not (env / "escaped.wav").exists()


# -- speak ---------------------------------------------------------------------


def test_speak_writes_the_rendered_audio(env, monkeypatch, capsys):
    calls = []

    def fake_synthesize(self, text, voice_id, fmt="wav", speed=1.0, sentence_silence=0.2):
        calls.append((text, voice_id, fmt))
        return b"AUDIO", "audio/wav"

    monkeypatch.setattr(TTSEngine, "synthesize", fake_synthesize)
    out = env / "hello.mp3"
    assert main(["speak", "-l", "es-mx", "-o", str(out), "hola"]) == 0
    assert out.read_bytes() == b"AUDIO"
    # Format is inferred from the extension; the voice from the locale.
    assert calls == [("hola", "es_mx_ald", "mp3")]


def test_speak_reports_synthesis_failure(env, monkeypatch, capsys):
    def unavailable(self, *args, **kwargs):
        raise SynthesisUnavailableError("no piper")

    monkeypatch.setattr(TTSEngine, "synthesize", unavailable)
    assert main(["speak", "-o", str(env / "x.wav"), "hi"]) == 1
    assert "no piper" in capsys.readouterr().err


# -- download-voices -----------------------------------------------------------


def test_download_voices_passes_the_selection_through(env, monkeypatch, capsys):
    seen = {}

    def fake_download(registry, voices_dir, **kwargs):
        seen.update(kwargs, voices_dir=voices_dir)
        return []

    monkeypatch.setattr(cli, "download_voices", fake_download)
    assert main(["download-voices", "--language", "es-mx", "--accept-license"]) == 0
    assert seen["language"] == "es-mx"
    assert seen["accept_license"] is True
    assert seen["voices_dir"] == env / "voices"


def test_download_voices_reports_errors(env, monkeypatch, capsys):
    from syscon_tts.download import DownloadError

    def failing(*args, **kwargs):
        raise DownloadError("Cannot write to /var/lib/syscon-tts/voices: permission denied.")

    monkeypatch.setattr(cli, "download_voices", failing)
    assert main(["download-voices"]) == 1
    assert "permission denied" in capsys.readouterr().err


# -- serve ---------------------------------------------------------------------


@pytest.fixture
def uvicorn_calls(monkeypatch):
    """Replace uvicorn with a recorder, so serve never binds a socket."""
    calls = []
    fake_uvicorn = types.ModuleType("uvicorn")
    fake_uvicorn.run = lambda app, **kwargs: calls.append((app, kwargs))
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    return calls


def test_serve_runs_the_app_factory(env, uvicorn_calls, capsys):
    assert main(["serve", "--port", "5099"]) == 0
    app, kwargs = uvicorn_calls[0]
    assert app == "syscon_tts.api:create_app"
    assert kwargs["factory"] is True
    assert (kwargs["host"], kwargs["port"]) == ("127.0.0.1", 5099)


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.5", "::", "apu.local"])
def test_serve_refuses_non_loopback_host(env, uvicorn_calls, capsys, host):
    # The service has no authentication; off loopback it is open to the network.
    assert main(["serve", "--host", host]) == 2
    assert uvicorn_calls == []
    assert "--allow-remote" in capsys.readouterr().err


def test_serve_refuses_a_non_loopback_host_from_the_environment(env, uvicorn_calls, monkeypatch):
    monkeypatch.setenv("SYSCON_TTS_HOST", "0.0.0.0")
    assert main(["serve"]) == 2
    assert uvicorn_calls == []


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2", "::1", "localhost", "LOCALHOST"])
def test_serve_accepts_loopback_hosts(env, uvicorn_calls, host):
    assert main(["serve", "--host", host]) == 0
    assert uvicorn_calls[0][1]["host"] == host


@pytest.mark.parametrize("workers", ["2", "4", "0"])
def test_serve_refuses_any_number_of_processes_but_one(env, uvicorn_calls, capsys, workers):
    # Download state lives in the service process; a second process would report a
    # download as not started, and two could fetch the same voice at once.
    assert main(["serve", "--workers", workers]) == 2
    assert uvicorn_calls == []
    assert "single process" in capsys.readouterr().err


def test_serve_binds_a_remote_host_only_with_allow_remote(env, uvicorn_calls):
    assert main(["serve", "--host", "0.0.0.0", "--allow-remote"]) == 0
    assert uvicorn_calls[0][1]["host"] == "0.0.0.0"


# -- benchmark -----------------------------------------------------------------


def test_benchmark_without_installed_voices_fails(env, capsys):
    assert main(["benchmark"]) == 1
    assert "download-voices" in capsys.readouterr().err


def test_benchmark_emits_json(env, monkeypatch, capsys):
    install_fake_voice(env)
    from syscon_tts import benchmark

    monkeypatch.setattr(
        benchmark, "benchmark_voice",
        lambda engine, voice_id, runs: {"voice": voice_id, "threads": engine.threads},
    )
    assert main(["benchmark", "--json", "--threads", "2"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["threads"] == 2
    assert report["results"] == [{"voice": "en_us_kristin", "threads": 2}]


# -- catalogue-add, export-voices, import-voices -------------------------------------


@pytest.fixture
def piper_voices(monkeypatch):
    repository = FakePiperVoices()
    repository.add_clean_bases()
    monkeypatch.setattr(catalogue, "_read_text", lambda url: repository.files[url].decode())
    monkeypatch.setattr(
        catalogue, "_download",
        lambda url, destination: destination.write_bytes(repository.files[url]),
    )
    return repository


@pytest.fixture
def empty_catalogue(tmp_path):
    path = tmp_path / "voices.json"
    path.write_text(json.dumps({"voices": []}), encoding="utf-8")
    return path


def test_catalogue_add_command_refuses_rejected_review_status(env, empty_catalogue, capsys):
    rc = main([
        "catalogue-add", "en_US-joe-medium", "--revision", REVISION,
        "--review-status", "rejected", "--catalogue", str(empty_catalogue),
    ])
    assert rc == 1
    assert "rejected voice is never catalogued" in capsys.readouterr().err
    assert json.loads(empty_catalogue.read_text(encoding="utf-8"))["voices"] == []


def test_catalogue_add_command_writes_the_entry_and_prints_a_summary(
    env, empty_catalogue, piper_voices, capsys
):
    piper_voices.add("en_US-joe-medium", model_card("joe"))
    rc = main([
        "catalogue-add", "en_US-joe-medium", "--revision", REVISION, "--shown-by-default",
        "--language-default", "--gender", "male", "--catalogue", str(empty_catalogue),
    ])
    assert rc == 0
    out = capsys.readouterr().out
    assert "catalogue-add en_US-joe-medium" in out
    assert "en_us_joe_medium" in out
    (entry,) = json.loads(empty_catalogue.read_text(encoding="utf-8"))["voices"]
    assert entry["is_language_default"] is True


def test_catalogue_add_command_takes_several_speaker_ids(
    env, empty_catalogue, piper_voices, capsys
):
    config = {"num_speakers": 2, "speaker_id_map": {"M": 0, "F": 1}}
    card = model_card("sharvard", language="es_ES (Spanish, Spain)", speakers=2,
                      license_line="http://creativecommons.org/licenses/by/3.0/")
    piper_voices.add("es_ES-sharvard-medium", card, config=config)
    # es_ES already has its language default, so two speakers can be added at once.
    castilian_default = {
        "id": "es_es_carlfm", "name": "CarlFM", "language": "es_ES",
        "model": "es_ES-carlfm-x_low.onnx", "config": "es_ES-carlfm-x_low.onnx.json",
        "is_language_default": True,
    }
    empty_catalogue.write_text(json.dumps({"voices": [castilian_default]}), encoding="utf-8")
    rc = main([
        "catalogue-add", "es_ES-sharvard-medium", "--revision", REVISION, "--speaker-id", "0",
        "--speaker-id", "1", "--catalogue", str(empty_catalogue),
    ])
    assert rc == 0
    voices = json.loads(empty_catalogue.read_text(encoding="utf-8"))["voices"]
    assert [entry.get("speaker_id") for entry in voices] == [None, 0, 1]


ARCHIVE_FILES = {"v.onnx": b"voice model", "v.onnx.json": b"{}"}


@pytest.fixture
def archive_env(env, monkeypatch):
    """A catalogue with one voice pinned to :data:`ARCHIVE_FILES`."""
    entry = {
        "id": "v", "name": "V", "language": "en_US", "license": "CC0",
        "model": "v.onnx", "config": "v.onnx.json",
        "model_url": "https://x/v.onnx", "config_url": "https://x/v.onnx.json",
        "model_sha256": hashlib.sha256(ARCHIVE_FILES["v.onnx"]).hexdigest(),
        "config_sha256": hashlib.sha256(ARCHIVE_FILES["v.onnx.json"]).hexdigest(),
        "model_size_bytes": len(ARCHIVE_FILES["v.onnx"]),
        "config_size_bytes": len(ARCHIVE_FILES["v.onnx.json"]),
    }
    manifest = env / "archive_voices.json"
    manifest.write_text(json.dumps({"voices": [entry]}), encoding="utf-8")
    monkeypatch.setenv("SYSCON_TTS_MANIFEST", str(manifest))
    monkeypatch.setenv("SYSCON_TTS_DEFAULT_VOICE", "v")
    return env


def _voice_archive(path, members):
    with tarfile.open(path, "w") as archive:
        for name, data in members.items():
            information = tarfile.TarInfo(name)
            information.size = len(data)
            archive.addfile(information, io.BytesIO(data))
    return path


def test_import_voices_command_installs_an_archive(archive_env, capsys):
    archive = _voice_archive(archive_env / "voices.tar", ARCHIVE_FILES)
    assert main(["import-voices", str(archive)]) == 0
    out = capsys.readouterr().out
    assert "MB is free" in out
    assert "Installed 1 voice(s): v" in out
    assert (archive_env / "voices" / "v.onnx").read_bytes() == ARCHIVE_FILES["v.onnx"]


def test_import_voices_command_refuses_a_mismatched_file(archive_env, capsys):
    archive = _voice_archive(
        archive_env / "voices.tar", {"v.onnx": b"voice mode!", "v.onnx.json": b"{}"}
    )
    assert main(["import-voices", str(archive)]) == 1
    assert "does not match its catalogue checksum" in capsys.readouterr().err
    assert not (archive_env / "voices" / "v.onnx").exists()


def test_export_voices_command_writes_the_archive(archive_env, monkeypatch, capsys):
    from syscon_tts import download

    class FakeResponse(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()

    monkeypatch.setattr(
        download.urllib.request, "urlopen",
        lambda url, timeout=None: FakeResponse(ARCHIVE_FILES[url.rsplit("/", 1)[1]]),
    )
    output = archive_env / "out" / "voices.tar"
    assert main(["export-voices", "v", "--output", str(output)]) == 0
    with tarfile.open(output) as archive:
        assert sorted(archive.getnames()) == ["v.onnx", "v.onnx.json"]
    assert "Wrote 2 file(s)" in capsys.readouterr().out
