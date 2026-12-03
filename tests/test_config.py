"""Configuration and platform-gating tests.

The packaging bug these guard against: paths used to be derived from the source
tree, which silently breaks once the package is installed into site-packages.
"""

import os
import re
from pathlib import Path

import pytest

import syscon_tts
from syscon_tts import config as config_mod
from syscon_tts.config import (
    ENV_NAMES,
    PACKAGE_DIR,
    Settings,
    default_data_dir,
    default_manifest_path,
    load_settings,
    resolve_data_dir,
)
from syscon_tts.engine import (
    SynthesisError,
    SynthesisUnavailableError,
    piper_available,
)

ENV_VARS = list(ENV_NAMES.values())


def _clear_env(monkeypatch):
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def test_manifest_lives_inside_the_package(monkeypatch):
    _clear_env(monkeypatch)
    manifest = default_manifest_path()
    assert manifest.is_file()
    # Must resolve relative to the installed package, not a repo checkout.
    assert PACKAGE_DIR in manifest.parents


def test_defaults_do_not_point_into_the_source_tree(monkeypatch):
    _clear_env(monkeypatch)
    settings = load_settings()
    # Voice models and generated audio must never default to somewhere inside
    # the installed package -- site-packages is not a writable data location.
    assert PACKAGE_DIR not in settings.voices_dir.parents
    assert PACKAGE_DIR not in settings.alerts_dir.parents


def test_env_vars_override_every_path(monkeypatch, tmp_path):
    _clear_env(monkeypatch)
    monkeypatch.setenv("SYSCON_TTS_VOICES_DIR", str(tmp_path / "v"))
    monkeypatch.setenv("SYSCON_TTS_ALERTS_DIR", str(tmp_path / "a"))
    monkeypatch.setenv("SYSCON_TTS_DEFAULT_VOICE", "de_de_thorsten")
    monkeypatch.setenv("SYSCON_TTS_PORT", "9999")

    settings = load_settings()

    assert settings.voices_dir == tmp_path / "v"
    assert settings.alerts_dir == tmp_path / "a"
    assert settings.default_voice == "de_de_thorsten"
    assert settings.port == 9999


def test_default_host_is_loopback(monkeypatch):
    # Binding 0.0.0.0 by default would expose the service on every interface of
    # a plant-floor appliance.
    _clear_env(monkeypatch)
    assert load_settings().host == "127.0.0.1"


def test_describe_is_json_safe(monkeypatch):
    _clear_env(monkeypatch)
    described = load_settings().describe()
    assert set(described) == {
        "voices_manifest", "extra_manifest", "data_dir", "voices_dir", "alerts_dir",
        "host", "port", "default_voice", "default_voices", "max_text_chars",
        "max_alert_chars", "max_loaded_voices", "max_concurrent_synthesis",
        "threads", "file_mode", "dir_mode", "voice_discovery",
        "worker_isolation", "worker_user", "worker_timeout",
    }
    assert all(
        v is None or isinstance(v, (str, int, float, dict)) for v in described.values()
    )


def test_describe_round_trips_through_settings(monkeypatch, tmp_path):
    # The worker rebuilds its Settings from describe(), so a setting missing
    # there silently reverts to its default inside the worker.
    _clear_env(monkeypatch)
    settings = load_settings(data_dir=tmp_path / "data", voice_discovery=False)
    rebuilt = Settings(**settings.describe())
    assert rebuilt == settings


def test_data_dir_comes_from_the_environment(monkeypatch, tmp_path):
    _clear_env(monkeypatch)
    monkeypatch.setenv("SYSCON_TTS_DATA_DIR", str(tmp_path / "data"))
    settings = load_settings()
    assert settings.data_dir == tmp_path / "data"
    # Voices and alerts follow the data dir unless named themselves.
    assert settings.voices_dir == tmp_path / "data" / "voices"
    assert settings.alerts_dir == tmp_path / "data" / "alerts"


def test_data_dir_defaults_to_the_platform_data_dir(monkeypatch):
    _clear_env(monkeypatch)
    assert load_settings().data_dir == default_data_dir()


def test_voice_discovery_defaults_on_and_parses_the_env_flag(monkeypatch):
    _clear_env(monkeypatch)
    assert load_settings().voice_discovery is True
    monkeypatch.setenv("SYSCON_TTS_VOICE_DISCOVERY", "0")
    assert load_settings().voice_discovery is False


def test_http_text_limit_defaults_to_1000_characters(monkeypatch):
    _clear_env(monkeypatch)
    assert load_settings().max_text_chars == 1000


def test_settings_can_be_built_without_the_environment(monkeypatch, tmp_path):
    # The embedded caller (the APU) knows its own paths and must not have to
    # set process-wide environment variables to pass them in.
    _clear_env(monkeypatch)
    settings = load_settings(alerts_dir=tmp_path / "alerts")
    assert settings.alerts_dir == tmp_path / "alerts"
    assert settings.voices_manifest == default_manifest_path()  # untouched
    assert settings.host == "127.0.0.1"


def test_overrides_accept_strings_and_ignore_none(monkeypatch, tmp_path):
    _clear_env(monkeypatch)
    baseline = load_settings()
    settings = load_settings(voices_dir=str(tmp_path), alerts_dir=None)
    assert settings.voices_dir == tmp_path
    assert settings.alerts_dir == baseline.alerts_dir


def test_unknown_override_is_rejected(monkeypatch):
    # A typo'd keyword silently doing nothing would be discovered in
    # production, as audio in the wrong place.
    _clear_env(monkeypatch)
    with pytest.raises(TypeError):
        load_settings(alert_dir="/tmp/typo")


def test_per_language_defaults_from_env(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv(
        "SYSCON_TTS_DEFAULT_VOICES", "zh-hans=zh_cn_huayan, es-mx=es_mx_ald"
    )
    settings = load_settings()
    # Keys are normalized, so the APU's locale spelling matches at lookup time.
    assert settings.default_voices == {
        "zh_CN": "zh_cn_huayan",
        "es_MX": "es_mx_ald",
    }


def test_malformed_per_language_defaults_raise(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("SYSCON_TTS_DEFAULT_VOICES", "zh_cn_huayan")
    with pytest.raises(ValueError):
        load_settings()


def test_file_mode_is_read_as_octal(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("SYSCON_TTS_FILE_MODE", "640")
    assert load_settings().file_mode == 0o640


def test_default_data_dir_is_absolute():
    assert default_data_dir().is_absolute()


# -- keyword overrides are normalized like the environment -------------------


def test_override_language_keys_are_normalized(monkeypatch):
    # {"es-mx": ...} used to be stored as-is and then never matched at lookup.
    _clear_env(monkeypatch)
    settings = load_settings(default_voices={"es-mx": "es_es_davefx", "zh-hans": "x"})
    assert settings.default_voices == {"es_MX": "es_es_davefx", "zh_CN": "x"}


@pytest.mark.parametrize("value", ["0644", "644", 0o644])
def test_override_file_mode_accepts_octal_strings(monkeypatch, value):
    _clear_env(monkeypatch)
    assert load_settings(file_mode=value).file_mode == 0o644


def test_override_ints_are_coerced(monkeypatch):
    _clear_env(monkeypatch)
    settings = load_settings(port="5003", max_loaded_voices="2", threads="1")
    assert (settings.port, settings.max_loaded_voices, settings.threads) == (5003, 2, 1)


def test_worker_timeout_is_a_positive_float(monkeypatch):
    _clear_env(monkeypatch)
    assert load_settings().worker_timeout == 30.0
    # Read as a float (seconds), from either an override or the environment.
    assert load_settings(worker_timeout="1.5").worker_timeout == 1.5
    monkeypatch.setenv("SYSCON_TTS_WORKER_TIMEOUT", "0.5")
    assert load_settings().worker_timeout == 0.5


def test_direct_construction_is_normalized_too():
    settings = Settings(
        default_voices={"es-mx": "es_mx_ald"}, file_mode="0640", port="9000",
        voices_dir="relative/voices",
    )
    assert settings.default_voices == {"es_MX": "es_mx_ald"}
    assert settings.file_mode == 0o640
    assert settings.port == 9000
    assert isinstance(settings.voices_dir, Path)


@pytest.mark.parametrize(
    "field,value",
    [("port", "not-a-port"), ("file_mode", "rw-r--r--"), ("threads", 0),
     ("max_alert_chars", -1), ("port", True), ("worker_timeout", "soon"),
     ("worker_timeout", 0), ("worker_timeout", -1.0), ("worker_timeout", True),
     ("worker_user", ""), ("worker_user", "  "), ("worker_user", "a b"),
     ("worker_user", "a:b"), ("max_concurrent_synthesis", 0)],
)
def test_bad_values_are_rejected(field, value):
    with pytest.raises(ValueError):
        Settings(**{field: value})


def test_bad_env_value_names_the_variable(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("SYSCON_TTS_THREADS", "lots")
    with pytest.raises(ValueError, match="SYSCON_TTS_THREADS"):
        load_settings()


def test_threads_default_to_onnxruntime(monkeypatch):
    _clear_env(monkeypatch)
    assert load_settings().threads is None


# -- data directory choice on Linux ---------------------------------------------


@pytest.fixture
def linux(monkeypatch, tmp_path):
    monkeypatch.setattr(config_mod.sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    return tmp_path


@pytest.mark.skipif(os.name != "posix", reason="needs POSIX permissions")
def test_existing_system_dir_wins_even_when_read_only(linux, monkeypatch):
    # Provisioned with sudo, then inspected by an ordinary user: models only
    # need to be readable, so this must not fall back to ~/.local/share.
    system = linux / "var-lib" / "syscon-tts"
    system.mkdir(parents=True)
    os.chmod(system, 0o555)
    monkeypatch.setattr(config_mod, "SYSTEM_DATA_DIR", system)
    try:
        path, reason = resolve_data_dir()
    finally:
        os.chmod(system, 0o755)
    assert path == system
    assert "exists" in reason


def test_existing_system_dir_is_chosen(linux, monkeypatch):
    system = linux / "var-lib" / "syscon-tts"
    system.mkdir(parents=True)
    monkeypatch.setattr(config_mod, "SYSTEM_DATA_DIR", system)
    assert resolve_data_dir()[0] == system


def test_creatable_system_dir_is_chosen(linux, monkeypatch):
    (linux / "var-lib").mkdir()
    system = linux / "var-lib" / "syscon-tts"
    monkeypatch.setattr(config_mod, "SYSTEM_DATA_DIR", system)
    path, reason = resolve_data_dir()
    assert path == system
    assert "created" in reason


def test_falls_back_to_xdg_when_system_dir_is_unavailable(linux, monkeypatch):
    monkeypatch.setattr(
        config_mod, "SYSTEM_DATA_DIR", linux / "missing-parent" / "syscon-tts"
    )
    path, reason = resolve_data_dir()
    assert path == linux / "xdg" / "syscon-tts"
    assert "fallback" in reason


# -- platform gating -------------------------------------------------------


def test_version_is_single_sourced_from_version_module():
    """The version lives in exactly one place: ``syscon_tts._version``.

    pyproject.toml must read it dynamically rather than carry its own literal,
    so the wheel's metadata and ``syscon_tts.__version__`` can never drift (the
    way 0.1.0 shipped reporting 0.0.4). This test fails if someone reintroduces
    a static ``version =`` in ``[project]``.
    """
    from syscon_tts import _version

    assert syscon_tts.__version__ == _version.__version__

    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    if not pyproject.is_file():  # installed without the source tree
        pytest.skip("pyproject.toml not available")
    text = pyproject.read_text(encoding="utf-8")

    try:
        import tomllib

        parsed = tomllib.loads(text)
        project = parsed["project"]
        assert "version" not in project, (
            "pyproject [project] has a static version; it must be dynamic and "
            "read from syscon_tts._version so there is one source of truth"
        )
        assert "version" in project.get("dynamic", [])
        attr = parsed["tool"]["setuptools"]["dynamic"]["version"]["attr"]
        assert attr == "syscon_tts._version.__version__", attr
    except ImportError:  # pragma: no cover - Python < 3.11 lacks tomllib
        assert re.search(r'^dynamic\s*=\s*\[\s*"version"\s*\]', text, re.MULTILINE)
        assert 'attr = "syscon_tts._version.__version__"' in text


def _pyproject() -> dict:
    """The parsed pyproject.toml, or a skip when the source tree is absent."""
    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    if not pyproject.is_file():
        pytest.skip("pyproject.toml not available")
    tomllib = pytest.importorskip("tomllib")
    return tomllib.loads(pyproject.read_text(encoding="utf-8"))


def test_piper_pin_is_1_8_0():
    """piper-tts is exactly 1.8.0, a plain dependency on every platform.

    Moving it is deliberate: the engine API and its espeak-ng change with it.
    """
    project = _pyproject()["project"]
    pins = [d for d in project["dependencies"] if d.startswith("piper-tts")]
    assert pins == ["piper-tts==1.8.0"], pins
    assert "piper" not in project.get("optional-dependencies", {})


def test_package_is_gpl_and_lists_supported_pythons():
    project = _pyproject()["project"]
    assert project["license"] == "GPL-3.0-or-later"
    classifiers = set(project["classifiers"])
    for version in ("3.9", "3.10", "3.11", "3.12", "3.13"):
        assert f"Programming Language :: Python :: {version}" in classifiers


def test_package_imports_without_piper():
    # Importing the package must not require the engine; Piper is imported
    # only when synthesis is attempted.
    assert syscon_tts.__version__
    assert callable(piper_available)
    assert isinstance(piper_available(), bool)


def test_unavailable_error_is_catchable_as_synthesis_error():
    # Callers that only care "synthesis failed" should not need to know about
    # the platform-specific subclass.
    assert issubclass(SynthesisUnavailableError, SynthesisError)


def test_missing_piper_is_reported_before_missing_models(tmp_path, monkeypatch):
    # On a host that can never synthesize, "voice not installed" would send the
    # operator to download models that still would not help. The engine check
    # must come first.
    import builtins

    from syscon_tts.config import Settings, default_manifest_path
    from syscon_tts.engine import TTSEngine
    from syscon_tts.voices import VoiceNotInstalledError, VoiceRegistry

    real_import = builtins.__import__

    def no_piper(name, *args, **kwargs):
        if name == "piper" or name.startswith("piper."):
            raise ImportError("simulated: no piper on this platform")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_piper)

    settings = Settings(
        voices_manifest=default_manifest_path(),
        voices_dir=tmp_path / "empty",  # no models here either
        alerts_dir=tmp_path / "alerts",
        host="127.0.0.1",
        port=5002,
        default_voice="en_us_kristin",
        max_text_chars=20000,
    )
    registry = VoiceRegistry.from_manifest(
        settings.voices_manifest, settings.voices_dir
    )
    engine = TTSEngine(registry)

    try:
        engine.synthesize_wav("hello", "en_us_kristin")
    except SynthesisUnavailableError as exc:
        assert "not available" in str(exc) or "could not be imported" in str(exc)
    except VoiceNotInstalledError:
        raise AssertionError(
            "reported missing models when the real problem is a missing engine"
        ) from None
    else:
        raise AssertionError("expected SynthesisUnavailableError")


def test_public_api_is_exported():
    for name in (
        "AlertSynthesizer",
        "SynthesisUnavailableError",
        "ensure_alert_wav",
        "piper_available",
        "sanitize_file_name",
    ):
        assert hasattr(syscon_tts, name), name
