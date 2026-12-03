import concurrent.futures
import hashlib
import json
import os
import re
import threading
from collections import Counter
from pathlib import Path

import pytest

from syscon_tts import hashing
from syscon_tts.config import DEFAULT_VOICE, default_manifest_path
from syscon_tts.voices import (
    JENNY_DIOCO_LICENSE,
    UnknownVoiceError,
    VoiceError,
    VoiceProfile,
    VoiceRegistry,
    chinese_support_problem,
    is_license_allowed,
    normalize_language,
    quality_from_model_name,
)

#: The piper-voices commits the 1.0.0 catalogue pins: the voices offered before
#: 1.0.0 and cori, and the 2026 retrains the voice review used.
CATALOGUE_COMMITS = (
    "c10ece1aade47bb51c153c893d14e5bf8e5b7117",
    "4a409e3cbfd0a189930b38f127a38e107677e8ac",
)

#: Lineages a catalogued voice must never have.
REFUSED_LINEAGE_PATTERN = re.compile(
    r"lessac|libritts[-_ ]?r\b|\bryan\b|xiao[_ ]?ya", re.IGNORECASE
)


def _write_manifest(tmp_path: Path, name: str = "voices.json", voices=None) -> Path:
    manifest = {
        "voices": voices
        or [
            {
                "id": "test_voice",
                "name": "Test Voice",
                "language": "en_US",
                "gender": "female",
                "model": "test.onnx",
                "config": "test.onnx.json",
            }
        ]
    }
    p = tmp_path / name
    p.write_text(json.dumps(manifest), encoding="utf-8")
    return p


def _install(voices_dir: Path, stem: str, language: str = "en_US") -> None:
    """Drop a model/config pair on disk the way a provisioned host has them."""
    voices_dir.mkdir(parents=True, exist_ok=True)
    (voices_dir / f"{stem}.onnx").write_bytes(b"not-a-real-model")
    (voices_dir / f"{stem}.onnx.json").write_text(
        json.dumps({"language": {"code": language}, "dataset": stem.split("-")[1]}),
        encoding="utf-8",
    )


# -- bundled catalogue -----------------------------------------------------


def test_bundled_manifest_ships_with_the_package(tmp_path):
    # The manifest must resolve from package data, not the source tree, or the
    # installed wheel breaks on import.
    assert default_manifest_path().is_file()
    reg = VoiceRegistry.from_manifest(default_manifest_path(), tmp_path)
    ids = {v.id for v in reg.all()}
    assert DEFAULT_VOICE in ids
    assert len(reg.all()) >= 6
    assert len({v.language for v in reg.all()}) >= 3


def test_bundled_manifest_covers_every_apu_ui_locale(tmp_path):
    # The APU offers en-US, es-MX, zh-Hans and zh-Hant (base_settings.LANGUAGES).
    # A locale with no voice is a site that cannot make announcements.
    reg = VoiceRegistry.from_manifest(default_manifest_path(), tmp_path)
    for locale in ("en-us", "es-mx", "zh-hans", "zh-hant"):
        assert reg.for_language(locale), f"no voice for {locale}"


def test_bundled_manifest_entries_have_download_urls():
    reg = VoiceRegistry.from_manifest(default_manifest_path(), Path("."))
    for profile in reg.all():
        assert profile.model_url, f"{profile.id} has no model_url"
        assert profile.config_url, f"{profile.id} has no config_url"
        # A URL pointing at a different file than `model` names would download
        # successfully and then fail to load, which is a miserable way to find
        # a typo.
        assert profile.model_url.endswith(profile.model), profile.id
        assert profile.config_url.endswith(profile.config), profile.id


def test_bundled_manifest_names_are_ascii():
    # A UTF-8 em dash written through a cp1252 round-trip shipped as garbled
    # voice names in 0.0.1; these strings reach operator-facing UI.
    reg = VoiceRegistry.from_manifest(default_manifest_path(), Path("."))
    for profile in reg.all():
        assert profile.name.isascii(), f"{profile.id}: {profile.name!r}"


def test_bundled_manifest_ids_are_stable_and_well_formed():
    # Ids are stored in the APU's settings table. Renaming one silently breaks
    # every site already using it, so once the APU ships, ids may only be added
    # to. (es_mx_ald_x_low was withdrawn in 0.0.3, before any APU stored it.)
    # Retired in 1.0.0, being lessac lineage: fr_fr_siwis and de_de_thorsten,
    # which the APU never offered, and the held zh_cn_huayan, which chaowen
    # replaces. A stored retired id falls back to its language's default voice.
    released = {"en_us_kristin", "en_us_john", "es_mx_ald", "es_es_davefx", "es_es_carlfm"}
    retired = {"zh_cn_huayan", "fr_fr_siwis", "de_de_thorsten"}
    reg = VoiceRegistry.from_manifest(default_manifest_path(), Path("."))
    ids = {p.id for p in reg.all()}
    assert released <= ids, f"released ids removed: {released - ids}"
    assert not retired & ids
    for voice_id in ids:
        assert voice_id.replace("_", "").isalnum() and voice_id.islower(), voice_id


def test_default_voice_is_licensed_for_commercial_use():
    # PlantStar ships to paying customers; the out-of-the-box voice must not
    # need a legal conversation first.
    reg = VoiceRegistry.from_manifest(default_manifest_path(), Path("."))
    assert not reg.get(DEFAULT_VOICE).requires_license_review


def test_license_review_voices_explain_themselves():
    reg = VoiceRegistry.from_manifest(default_manifest_path(), Path("."))
    for profile in reg.all():
        assert profile.license, profile.id
        if profile.requires_license_review:
            assert profile.notes, (
                f"{profile.id} needs a license review but says nothing about why"
            )
        else:
            assert is_license_allowed(profile.license), profile.id


def _bundled_catalogue():
    """The bundled catalogue's raw entries and its registry."""
    raw = json.loads(default_manifest_path().read_text(encoding="utf-8"))
    return raw["voices"], VoiceRegistry.from_manifest(default_manifest_path(), Path("."))


def test_bundled_catalogue_integrity():
    entries, registry = _bundled_catalogue()
    for entry in entries:
        profile = registry.get(entry["id"])
        assert entry["model_size_bytes"] > 0 and entry["config_size_bytes"] > 0, profile.id
        assert len(profile.model_sha256) == 64 and len(profile.config_sha256) == 64, profile.id
        assert entry["review_status"] in ("approved", "unverified"), profile.id
        assert is_license_allowed(profile.license), profile.id
        assert not profile.requires_license_review, profile.id
        assert profile.credit, profile.id
        assert not REFUSED_LINEAGE_PATTERN.search(profile.lineage), profile.id
        is_pinned_to_a_reviewed_commit = any(
            f"/resolve/{commit}/" in profile.model_url for commit in CATALOGUE_COMMITS
        )
        assert is_pinned_to_a_reviewed_commit, profile.id
    defaults_per_language = Counter(
        profile.language for profile in registry.all() if profile.is_language_default
    )
    languages = {profile.language for profile in registry.all()}
    assert defaults_per_language == Counter({language: 1 for language in languages})
    for profile in registry.all():
        if profile.is_language_default:
            assert profile.is_shown_by_default, profile.id


def test_bundled_catalogue_holds_the_first_review_pass():
    # The 40 libritts-high speakers approved in the first review pass, 10 shown
    # by default; every other voice not yet reviewed.
    _, registry = _bundled_catalogue()
    libritts = [p for p in registry.all() if p.model == "en_US-libritts-high.onnx"]
    others = [p for p in registry.all() if p.model != "en_US-libritts-high.onnx"]
    assert len(libritts) == 40
    assert all(p.review_status == "approved" for p in libritts)
    assert sum(p.is_shown_by_default for p in libritts) == 10
    assert len({p.speaker_id for p in libritts}) == 40
    for profile in libritts:
        assert re.fullmatch(r"en_us_libritts_high_p\d+", profile.id), profile.id
    assert all(p.review_status == "unverified" for p in others)
    assert all(p.is_shown_by_default for p in others)
    assert {p.id for p in others} == {
        "en_us_kristin", "en_us_john", "en_us_norman_medium", "en_us_bryce_medium",
        "en_us_ljspeech_medium", "en_us_ljspeech_high", "en_gb_cori_medium", "en_gb_cori_high",
        "en_us_hifi_tts_92_medium", "en_us_kathleen_medium", "en_us_joe_medium",
        "en_us_mike_medium", "en_gb_alba_medium", "en_gb_jenny_dioco_medium",
        "es_es_sharvard_medium_m", "es_es_sharvard_medium_f", "es_es_davefx", "es_mx_ald",
        "es_es_carlfm", "zh_cn_chaowen_medium",
    }


def test_bundled_catalogue_language_defaults():
    _, registry = _bundled_catalogue()
    defaults = {p.language: p.id for p in registry.all() if p.is_language_default}
    assert defaults == {
        "en_US": "en_us_libritts_high_p1422",
        "en_GB": "en_gb_cori_high",
        "es_ES": "es_es_davefx",
        "es_MX": "es_mx_ald",
        "zh_CN": "zh_cn_chaowen_medium",
    }
    assert DEFAULT_VOICE == defaults["en_US"]


def test_no_two_catalogue_voices_share_a_display_name():
    # /voices has no quality field, so a name is all a site has to tell voices apart.
    _, registry = _bundled_catalogue()
    names = Counter(profile.name for profile in registry.all())
    assert [name for name, count in names.items() if count > 1] == []


def test_documented_voice_ids_are_catalogued():
    # HTTP_API.md is PlantStar's contract; an example naming a voice the
    # catalogue does not have misleads whoever programs against it.
    import syscon_tts.config as config_module

    _, registry = _bundled_catalogue()
    catalogued_ids = {profile.id for profile in registry.all()}
    http_api = (Path(__file__).resolve().parents[1] / "docs" / "HTTP_API.md").read_text(
        encoding="utf-8"
    )
    for text in (http_api, config_module.parse_default_voices.__doc__):
        documented_ids = set(re.findall(r"\b(?:en|es|zh)_[a-z]{2}_[a-z0-9_]+\b", text))
        assert documented_ids <= catalogued_ids, documented_ids - catalogued_ids


def test_bundled_catalogue_credits_and_licenses():
    _, registry = _bundled_catalogue()
    jenny = registry.get("en_gb_jenny_dioco_medium")
    assert "Jenny (Dioco)" in jenny.name
    assert jenny.license == JENNY_DIOCO_LICENSE
    assert "Jenny (Dioco)" in jenny.credit
    assert registry.get("es_es_sharvard_medium_m").license == "CC BY 3.0"
    for profile in registry.all():
        is_hifi_tts_based = "hifi_tts_92" in profile.lineage
        if is_hifi_tts_based:
            assert "Hi-Fi Multi-Speaker English TTS Dataset" in profile.credit, profile.id
    hifi_tts_based_ids = {p.id for p in registry.all() if "hifi_tts_92" in p.lineage}
    assert hifi_tts_based_ids == {
        "en_us_kathleen_medium", "en_gb_alba_medium", "en_gb_jenny_dioco_medium",
        "es_es_sharvard_medium_m", "es_es_sharvard_medium_f", "zh_cn_chaowen_medium",
    }


# -- language handling -----------------------------------------------------


@pytest.mark.parametrize(
    "given,expected",
    [
        ("en", "en_US"),
        ("en-us", "en_US"),
        ("en_US", "en_US"),
        ("EN-US", "en_US"),
        # The APU's UI locales for Chinese are script tags, and Piper publishes
        # one Mandarin voice set for both.
        ("zh-hans", "zh_CN"),
        ("zh-hant", "zh_CN"),
        ("zh-Hant-TW", "zh_CN"),
        ("zh", "zh_CN"),
        # PlantStar's Spanish is Mexican Spanish, so bare "es" resolves there
        # rather than to Castilian.
        ("es", "es_MX"),
        ("es-mx", "es_MX"),
        ("es_ES", "es_ES"),
        # Unknown languages pass through instead of raising: a site may add a
        # voice this package has never heard of.
        ("sw-ke", "sw_KE"),
        ("", ""),
        # Separators alone hold no language; this used to raise IndexError.
        ("-", ""),
        ("_-_", ""),
        # A script subtag is dropped unless an alias gives it meaning; the
        # region after it is kept.
        ("sr-Latn-RS", "sr_RS"),
        ("sr-Latn", "sr"),
        ("es-Latn-MX", "es_MX"),
        # POSIX locale names carry a codeset and a modifier.
        ("en_US.UTF-8", "en_US"),
        ("es_MX@euro", "es_MX"),
        ("de_DE.UTF-8@euro", "de_DE"),
        (".UTF-8", ""),
    ],
)
def test_normalize_language(given, expected):
    assert normalize_language(given) == expected


def test_for_language_prefers_the_exact_locale(tmp_path):
    reg = VoiceRegistry.from_manifest(default_manifest_path(), tmp_path)
    matches = reg.for_language("es-mx")
    assert matches[0].language == "es_MX"
    # Castilian still shows up, just after the Mexican voices -- better a
    # wrong accent than no announcement.
    assert any(p.language == "es_ES" for p in matches)


def test_re_pinned_voices_moved_to_their_clean_retrains():
    # es_mx_ald and es_es_davefx keep their ids; their lessac-lineage files are
    # no longer offered, so the catalogue points at the 2026 rdh retrains.
    reg = VoiceRegistry.from_manifest(default_manifest_path(), Path("."))
    for voice_id in ("es_mx_ald", "es_es_davefx"):
        profile = reg.get(voice_id)
        assert f"/resolve/{CATALOGUE_COMMITS[1]}/" in profile.model_url, voice_id
        assert "rdh" in profile.lineage, voice_id


def test_interim_castilian_substitute_is_clean():
    reg = VoiceRegistry.from_manifest(default_manifest_path(), Path("."))
    carlfm = reg.get("es_es_carlfm")
    assert not carlfm.requires_license_review
    assert is_license_allowed(carlfm.license)
    assert carlfm.language == "es_ES"


def test_license_review_override_wins_over_dataset_license():
    base = dict(
        id="x", name="x", language="en_US", gender="x",
        model="x.onnx", config="x.json",
    )
    # Default: the dataset license decides.
    assert not VoiceProfile(**base, license="CC0").requires_license_review
    # true forces review even though the dataset license is permissive.
    assert VoiceProfile(
        **base, license="CC0", license_review_required=True
    ).requires_license_review
    # false clears a voice a reviewer has signed off on.
    assert not VoiceProfile(
        **base, license="unknown", license_review_required=False
    ).requires_license_review


def _pinned_language_manifest(tmp_path, voices_dir):
    """Spanish voices pinned to the stand-in files :func:`_install` writes."""
    model_sha256 = hashlib.sha256(b"not-a-real-model").hexdigest()

    def entry(voice_id, language, stem, **overrides):
        config_bytes = json.dumps(
            {"language": {"code": language}, "dataset": stem.split("-")[1]}
        ).encode("utf-8")
        result = _entry(
            id=voice_id, language=language, model=f"{stem}.onnx", config=f"{stem}.onnx.json",
            license="CC0", model_sha256=model_sha256,
            config_sha256=hashlib.sha256(config_bytes).hexdigest(),
        )
        result.update(overrides)
        return result

    voices = [
        entry("es_mx_ald", "es_MX", "es_MX-ald-medium", is_language_default=True),
        entry("es_es_carlfm", "es_ES", "es_ES-carlfm-x_low"),
        entry("es_es_davefx", "es_ES", "es_ES-davefx-medium", is_language_default=True),
    ]
    return _write_manifest(tmp_path, voices=voices)


def test_default_for_language_prefers_installed_voices(tmp_path):
    voices_dir = tmp_path / "voices"
    _install(voices_dir, "es_ES-davefx-medium", "es_ES")
    reg = VoiceRegistry.from_manifest(_pinned_language_manifest(tmp_path, voices_dir), voices_dir)
    # es_MX is the closer match but is not on disk, so the installed Castilian
    # voice wins over a voice that cannot speak.
    assert reg.default_for_language("es").id == "es_es_davefx"


def test_default_for_language_falls_back_to_catalogue_order(tmp_path):
    reg = VoiceRegistry.from_manifest(default_manifest_path(), tmp_path)
    assert reg.default_for_language("es-mx").id == "es_mx_ald"


def test_language_default_wins_over_catalogue_order(tmp_path):
    # carlfm comes first in the catalogue, but davefx is es_ES's language default.
    voices_dir = tmp_path / "voices"
    reg = VoiceRegistry.from_manifest(_pinned_language_manifest(tmp_path, voices_dir), voices_dir)
    assert reg.default_for_language("es-es").id == "es_es_davefx"


def test_related_language_default_wins_when_the_exact_locale_is_not_installed(tmp_path):
    voices_dir = tmp_path / "voices"
    _install(voices_dir, "es_ES-carlfm-x_low", "es_ES")
    _install(voices_dir, "es_ES-davefx-medium", "es_ES")
    reg = VoiceRegistry.from_manifest(_pinned_language_manifest(tmp_path, voices_dir), voices_dir)
    assert reg.default_for_language("es-mx").id == "es_es_davefx"


def test_installed_voice_wins_over_an_uninstalled_language_default(tmp_path):
    voices_dir = tmp_path / "voices"
    _install(voices_dir, "es_ES-carlfm-x_low", "es_ES")
    reg = VoiceRegistry.from_manifest(_pinned_language_manifest(tmp_path, voices_dir), voices_dir)
    assert reg.default_for_language("es-es").id == "es_es_carlfm"


def test_default_for_unknown_language_raises(tmp_path):
    reg = VoiceRegistry.from_manifest(default_manifest_path(), tmp_path)
    with pytest.raises(UnknownVoiceError):
        reg.default_for_language("ja-jp")


# -- overlay manifests and disk discovery ----------------------------------


def test_extra_manifest_adds_and_replaces_entries(tmp_path):
    base = _write_manifest(tmp_path, "base.json")
    overlay = _write_manifest(
        tmp_path,
        "overlay.json",
        voices=[
            {
                "id": "test_voice",  # replaces the base entry
                "name": "Site Voice",
                "language": "es_MX",
                "gender": "male",
                "model": "site.onnx",
                "config": "site.onnx.json",
                "license": "CC0",
            },
            {
                "id": "extra_voice",  # and adds a new one
                "name": "Extra Voice",
                "language": "de_DE",
                "gender": "male",
                "model": "extra.onnx",
                "config": "extra.onnx.json",
            },
        ],
    )
    reg = VoiceRegistry.from_manifest(base, tmp_path, extra_manifest=overlay)
    assert reg.get("test_voice").name == "Site Voice"
    assert reg.get("test_voice").language == "es_MX"
    assert reg.has("extra_voice")


def test_models_on_disk_are_discovered(tmp_path):
    # The point of per-deployment voices: drop the files in, get a voice, with
    # no new release of this package.
    voices_dir = tmp_path / "voices"
    _install(voices_dir, "ko_KO-custom-medium", "ko_KO")
    reg = VoiceRegistry.from_manifest(_write_manifest(tmp_path), voices_dir)

    profile = reg.get("ko_ko_custom_medium")
    assert profile.source == "disk"
    assert profile.language == "ko_KO"
    assert profile.quality == "medium"
    assert reg.is_installed(profile)
    # A site that put the file there has already made the licensing call.
    assert not profile.requires_license_review
    assert reg.for_language("ko")


@pytest.mark.parametrize(
    "config_bytes",
    [b"null", b"[]", b'"text"', "{}".encode("utf-16"), b"{not json", b'{"dataset": 7}'],
)
def test_one_malformed_config_does_not_break_the_registry(tmp_path, config_bytes):
    # A stray file in the voices directory must cost at most its own metadata,
    # never every other voice: the registry backs all synthesis.
    voices_dir = tmp_path / "voices"
    voices_dir.mkdir()
    (voices_dir / "ko_KO-odd-medium.onnx").write_bytes(b"not-a-real-model")
    (voices_dir / "ko_KO-odd-medium.onnx.json").write_bytes(config_bytes)
    reg = VoiceRegistry.from_manifest(_write_manifest(tmp_path), voices_dir)

    assert reg.has("test_voice")
    profile = reg.get("ko_ko_odd_medium")
    assert profile.language == "ko_KO"  # from the file name
    assert isinstance(profile.name, str)


def test_discovery_does_not_shadow_catalogued_voices(tmp_path):
    voices_dir = tmp_path / "voices"
    _install(voices_dir, "es_MX-ald-medium", "es_MX")
    reg = VoiceRegistry.from_manifest(default_manifest_path(), voices_dir)
    assert reg.get("es_mx_ald").source == "manifest"
    assert not reg.has("es_mx_ald_medium")


def test_model_without_config_is_not_offered(tmp_path):
    # Offering a voice that cannot load is worse than not listing it.
    voices_dir = tmp_path / "voices"
    voices_dir.mkdir()
    (voices_dir / "en_US-orphan-medium.onnx").write_bytes(b"x")
    reg = VoiceRegistry.from_manifest(_write_manifest(tmp_path), voices_dir)
    assert not reg.has("en_us_orphan_medium")


def test_discovery_can_be_switched_off(tmp_path):
    voices_dir = tmp_path / "voices"
    _install(voices_dir, "en_US-custom-medium")
    reg = VoiceRegistry.from_manifest(
        _write_manifest(tmp_path), voices_dir, discover=False
    )
    assert not reg.has("en_us_custom_medium")


# -- basics ----------------------------------------------------------------


@pytest.mark.parametrize(
    "model,expected",
    [
        ("en_US-kristin-medium.onnx", "medium"),
        ("es_MX-ald-x_low.onnx", "x_low"),
        ("zh_CN-huayan-medium.onnx.json", "medium"),
        ("whatever.onnx", "unknown"),
    ],
)
def test_quality_from_model_name(model, expected):
    assert quality_from_model_name(model) == expected


def test_get_unknown_voice_raises(tmp_path):
    reg = VoiceRegistry.from_manifest(_write_manifest(tmp_path), tmp_path)
    with pytest.raises(UnknownVoiceError):
        reg.get("does_not_exist")


def test_is_installed_false_when_model_missing(tmp_path):
    reg = VoiceRegistry.from_manifest(_write_manifest(tmp_path), tmp_path)
    profile = reg.get("test_voice")
    assert reg.is_installed(profile) is False
    (tmp_path / "test.onnx").write_bytes(b"x")
    (tmp_path / "test.onnx.json").write_text("{}")
    assert reg.is_installed(profile) is True


def test_missing_manifest_raises(tmp_path):
    with pytest.raises(VoiceError):
        VoiceRegistry.from_manifest(tmp_path / "nope.json", tmp_path)


def test_public_dict_shape(tmp_path):
    reg = VoiceRegistry.from_manifest(_write_manifest(tmp_path), tmp_path)
    d = reg.get("test_voice").to_public_dict(installed=False)
    assert d == {
        "id": "test_voice",
        "name": "Test Voice",
        "language": "en_US",
        "gender": "female",
        "quality": "unknown",
        "license": "unknown",
        "requires_license_review": True,
        "source": "manifest",
        "installed": False,
    }


# -- licenses ----------------------------------------------------------------


@pytest.mark.parametrize(
    "spelling",
    ["CC-BY 4.0", "CC BY-4.0", "cc_by_4.0", "CC BY 4.0 ", "CC0-1.0", "Public-Domain",
     "https://unlicense.org/", "The Unlicense", "http://unlicense.org",
     "https://creativecommons.org/licenses/by/4.0/"],
)
def test_model_card_spellings_of_permissive_licenses_clear_review(spelling):
    assert is_license_allowed(spelling)


@pytest.mark.parametrize(
    "spelling",
    # The allow-list: CC BY of any version, 3.0 and its national ports
    # included, CC BY-SA and Apache-2.0.
    ["CC BY 3.0", "http://creativecommons.org/licenses/by/3.0/", "CC BY 2.0",
     "https://creativecommons.org/licenses/by/3.0/es/", "CC BY-SA 4.0", "CC-BY-SA 3.0",
     "https://creativecommons.org/licenses/by-sa/4.0/", "Apache-2.0", "Apache License 2.0",
     "https://www.apache.org/licenses/LICENSE-2.0"],
)
def test_allow_listed_licenses_clear_review(spelling):
    assert is_license_allowed(spelling)


def test_jenny_dioco_licence_is_a_named_exception():
    # The one custom license the catalogue accepts; no other custom license passes.
    assert is_license_allowed(JENNY_DIOCO_LICENSE)
    assert JENNY_DIOCO_LICENSE == "Jenny (Dioco) licence"
    for other in ("Jenny licence", "Dioco licence", "See URL", "custom licence"):
        assert not is_license_allowed(other), other


@pytest.mark.parametrize(
    "spelling",
    ["CC BY-NC-SA 4.0", "CC-BY-NC 4.0", "unknown", "", "see dataset URL", "CC BY-ND 4.0",
     "https://creativecommons.org/licenses/by-nc/4.0/", "CC BY", "GPL-3.0",
     "https://creativecommons.org/licenses/by-nc-sa/3.0/"],
)
def test_restrictive_or_unknown_licenses_still_need_review(spelling):
    assert not is_license_allowed(spelling)


def test_profile_quality_defaults_to_unknown():
    profile = VoiceProfile(
        id="x", name="x", language="en_US", gender="x", model="x.onnx",
        config="x.onnx.json",
    )
    assert profile.quality == "unknown"


# -- manifest validation -----------------------------------------------------


def _entry(**overrides):
    entry = {
        "id": "v", "name": "V", "language": "en_US",
        "model": "v.onnx", "config": "v.onnx.json",
    }
    entry.update(overrides)
    return entry


@pytest.mark.parametrize(
    "field,value",
    [("model", "../../etc/cron.d/x"), ("model", "/etc/x.onnx"),
     ("config", "sub/v.onnx.json"), ("config", "..\\v.onnx.json"),
     ("model", "C:v.onnx"), ("model", ".."), ("model", "")],
)
def test_manifest_file_names_must_not_be_paths(tmp_path, field, value):
    # download-voices runs as root and writes to voices_dir / name.
    manifest = _write_manifest(tmp_path, voices=[_entry(**{field: value})])
    with pytest.raises(VoiceError):
        VoiceRegistry.from_manifest(manifest, tmp_path)


def test_null_optional_fields_mean_not_given(tmp_path):
    manifest = _write_manifest(tmp_path, voices=[_entry(
        model_sha256=None, license=None, notes=None, quality=None, gender=None,
    )])
    profile = VoiceRegistry.from_manifest(manifest, tmp_path).get("v")
    assert profile.model_sha256 == ""
    assert profile.license == "unknown"
    assert profile.gender == "unspecified"


@pytest.mark.parametrize("digest", ["abc", "z" * 64, "a" * 63, 12])
def test_malformed_digests_are_rejected(tmp_path, digest):
    manifest = _write_manifest(tmp_path, voices=[_entry(model_sha256=digest)])
    with pytest.raises(VoiceError):
        VoiceRegistry.from_manifest(manifest, tmp_path)


def test_digest_is_normalized_to_lower_case(tmp_path):
    manifest = _write_manifest(tmp_path, voices=[_entry(model_sha256="AB" * 32)])
    assert VoiceRegistry.from_manifest(manifest, tmp_path).get("v").model_sha256 == "ab" * 32


@pytest.mark.parametrize("missing", ["id", "name", "language", "model", "config"])
def test_missing_required_field_is_a_voice_error(tmp_path, missing):
    entry = _entry()
    del entry[missing]
    manifest = _write_manifest(tmp_path, voices=[entry])
    with pytest.raises(VoiceError, match=missing):
        VoiceRegistry.from_manifest(manifest, tmp_path)


@pytest.mark.parametrize(
    "content",
    [b"[]", b"null", b'"voices"', b'{"voices": {}}', b'{"voices": ["v"]}',
     b'{"voices": [null]}', b"\xff\xfe\x00garbage", b"{not json"],
)
def test_malformed_manifests_are_voice_errors(tmp_path, content):
    manifest = tmp_path / "voices.json"
    manifest.write_bytes(content)
    with pytest.raises(VoiceError):
        VoiceRegistry.from_manifest(manifest, tmp_path)


def test_manifest_that_is_a_directory_is_a_voice_error(tmp_path):
    (tmp_path / "voices.json").mkdir()
    with pytest.raises(VoiceError):
        VoiceRegistry.from_manifest(tmp_path / "voices.json", tmp_path)


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])
def test_manifest_with_a_bom_or_in_utf16_is_read(tmp_path, encoding):
    # Windows editors add a BOM; it must not reject an otherwise good file.
    manifest = tmp_path / "voices.json"
    manifest.write_text(json.dumps({"voices": [_entry()]}), encoding=encoding)
    assert VoiceRegistry.from_manifest(manifest, tmp_path).has("v")


def test_duplicate_ids_in_one_manifest_are_an_error(tmp_path):
    manifest = _write_manifest(
        tmp_path, voices=[_entry(), _entry(name="Second", model="w.onnx")]
    )
    with pytest.raises(VoiceError, match="twice"):
        VoiceRegistry.from_manifest(manifest, tmp_path)


# -- discovery ---------------------------------------------------------------


def _drop_in(voices_dir: Path, stem: str, config) -> None:
    voices_dir.mkdir(parents=True, exist_ok=True)
    (voices_dir / f"{stem}.onnx").write_bytes(b"model")
    (voices_dir / f"{stem}.onnx.json").write_text(json.dumps(config), encoding="utf-8")


def test_file_name_region_beats_a_bare_config_language(tmp_path):
    # Bare "es" would resolve to es_MX; the file name says Castilian.
    voices = tmp_path / "voices"
    _drop_in(voices, "es_ES-custom-medium", {"language": {"code": "es"}})
    reg = VoiceRegistry.from_manifest(_write_manifest(tmp_path), voices)
    assert reg.get("es_es_custom_medium").language == "es_ES"


def test_config_region_beats_an_unconventional_file_name(tmp_path):
    voices = tmp_path / "voices"
    _drop_in(voices, "plant_voice", {"language": {"code": "es_ES"}})
    reg = VoiceRegistry.from_manifest(_write_manifest(tmp_path), voices)
    assert reg.get("plant_voice").language == "es_ES"


def test_bare_config_language_beats_an_unconventional_file_name(tmp_path):
    voices = tmp_path / "voices"
    _drop_in(voices, "plant_voice", {"espeak": {"voice": "de"}})
    reg = VoiceRegistry.from_manifest(_write_manifest(tmp_path), voices)
    assert reg.get("plant_voice").language == "de_DE"


@pytest.mark.skipif(os.name != "posix", reason="file modes are POSIX-only")
def test_world_writable_models_are_not_discovered(tmp_path):
    # Anyone could have replaced it, and it would load into a root process.
    voices = tmp_path / "voices"
    _drop_in(voices, "ko_KO-odd-medium", {})
    os.chmod(voices / "ko_KO-odd-medium.onnx", 0o666)
    reg = VoiceRegistry.from_manifest(_write_manifest(tmp_path), voices)
    assert not reg.has("ko_ko_odd_medium")


def test_registry_refuses_duplicate_ids(tmp_path):
    profile = VoiceProfile(
        id="x", name="x", language="en_US", gender="x", model="x.onnx",
        config="x.onnx.json",
    )
    with pytest.raises(VoiceError):
        VoiceRegistry([profile, profile], tmp_path)


# -- install state -----------------------------------------------------------


def test_empty_model_file_is_not_installed(tmp_path):
    # An interrupted copy leaves a 0-byte file that would only fail at synthesis.
    reg = VoiceRegistry.from_manifest(_write_manifest(tmp_path), tmp_path)
    (tmp_path / "test.onnx").write_bytes(b"")
    (tmp_path / "test.onnx.json").write_text("{}", encoding="utf-8")
    assert reg.is_installed(reg.get("test_voice")) is False


def test_directory_named_like_a_model_is_not_installed(tmp_path):
    reg = VoiceRegistry.from_manifest(_write_manifest(tmp_path), tmp_path)
    (tmp_path / "test.onnx").mkdir()
    (tmp_path / "test.onnx.json").write_text("{}", encoding="utf-8")
    assert reg.is_installed(reg.get("test_voice")) is False


def test_voice_with_mismatched_hash_is_not_installed(tmp_path):
    # An old lessac-lineage es_mx_ald left on disk under the re-pinned file name
    # must not be spoken under the new entry.
    voices_dir = tmp_path / "voices"
    voices_dir.mkdir()
    (voices_dir / "es_MX-ald-medium.onnx").write_bytes(b"old lessac-lineage model")
    (voices_dir / "es_MX-ald-medium.onnx.json").write_bytes(b"{}")
    entry = _entry(
        id="es_mx_ald", model="es_MX-ald-medium.onnx", config="es_MX-ald-medium.onnx.json",
        model_sha256=hashlib.sha256(b"rdh retrain").hexdigest(),
        config_sha256=hashlib.sha256(b"{}").hexdigest(),
    )
    reg = VoiceRegistry.from_manifest(_write_manifest(tmp_path, voices=[entry]), voices_dir)
    profile = reg.get("es_mx_ald")

    assert reg.files_present(profile)
    assert not reg.is_installed(profile)
    assert reg.installed() == []
    assert "does not match its catalogue checksum" in reg.not_installed_reason(profile)

    (voices_dir / "es_MX-ald-medium.onnx").write_bytes(b"rdh retrain")
    assert reg.is_installed(profile)
    assert reg.not_installed_reason(profile) is None


def test_a_file_replaced_under_the_same_size_and_mtime_is_hashed_again(tmp_path):
    # An import or a copy can keep the old size and modification time; the new
    # file is still a different file, with its own inode and change time.
    model_path = tmp_path / "m.onnx"
    model_path.write_bytes(b"original model")
    hashing.cached_file_sha256(model_path)
    replacement_path = tmp_path / "replacement.part"
    replacement_path.write_bytes(b"replaced model")
    original_status = model_path.stat()
    os.utime(replacement_path, ns=(original_status.st_atime_ns, original_status.st_mtime_ns))
    os.replace(replacement_path, model_path)
    replaced_status = model_path.stat()
    assert replaced_status.st_size == original_status.st_size
    assert replaced_status.st_mtime_ns == original_status.st_mtime_ns
    expected_sha256 = hashlib.sha256(b"replaced model").hexdigest()
    assert hashing.cached_file_sha256(model_path) == expected_sha256


def test_concurrent_checks_of_an_unhashed_file_read_it_once(tmp_path, monkeypatch):
    # /health and /voices pollers arriving together after an import must not each hash the models.
    model_path = tmp_path / "m.onnx"
    model_path.write_bytes(b"imported model")
    real_file_sha256 = hashing.file_sha256
    hashed_paths = []
    first_hash_started = threading.Event()
    release_first_hash = threading.Event()

    def slow_file_sha256(path):
        hashed_paths.append(path)
        first_hash_started.set()
        release_first_hash.wait(10)
        return real_file_sha256(path)

    monkeypatch.setattr(hashing, "file_sha256", slow_file_sha256)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(hashing.cached_file_sha256, model_path) for _ in range(4)]
        assert first_hash_started.wait(10)
        release_first_hash.set()
        digests = [future.result(10) for future in futures]

    assert digests == [hashlib.sha256(b"imported model").hexdigest()] * 4
    assert len(hashed_paths) == 1


def test_an_unpinned_voice_is_installed_when_its_files_are_present(tmp_path):
    reg = VoiceRegistry.from_manifest(_write_manifest(tmp_path), tmp_path)
    (tmp_path / "test.onnx").write_bytes(b"anything")
    (tmp_path / "test.onnx.json").write_text("{}", encoding="utf-8")
    assert reg.is_installed(reg.get("test_voice"))


def test_size_and_credit_fields_are_read(tmp_path):
    entry = _entry(model_size_bytes=63221984, config_size_bytes=5460, credit="Ald: Unlicense.")
    profile = VoiceRegistry.from_manifest(
        _write_manifest(tmp_path, voices=[entry]), tmp_path
    ).get("v")
    assert profile.model_size_bytes == 63221984
    assert profile.config_size_bytes == 5460
    assert profile.credit == "Ald: Unlicense."


@pytest.mark.parametrize(
    "field,value",
    [("model_size_bytes", -1), ("model_size_bytes", "60"), ("config_size_bytes", True),
     ("config_size_bytes", 1.5), ("credit", 7)],
)
def test_bad_size_and_credit_fields_are_voice_errors(tmp_path, field, value):
    manifest = _write_manifest(tmp_path, voices=[_entry(**{field: value})])
    with pytest.raises(VoiceError):
        VoiceRegistry.from_manifest(manifest, tmp_path)


# -- catalogue fields of HTTP API version 1 -----------------------------------


def test_catalogue_fields_default_when_absent(tmp_path):
    profile = VoiceRegistry.from_manifest(
        _write_manifest(tmp_path, voices=[_entry()]), tmp_path
    ).get("v")
    assert profile.speaker_id is None
    assert profile.review_status == "unverified"
    assert profile.is_shown_by_default is True
    assert profile.is_language_default is False


def test_catalogue_fields_are_read(tmp_path):
    entry = _entry(
        speaker_id=7, review_status="approved", is_shown_by_default=False,
        is_language_default=True,
    )
    profile = VoiceRegistry.from_manifest(
        _write_manifest(tmp_path, voices=[entry]), tmp_path
    ).get("v")
    assert profile.speaker_id == 7
    assert profile.review_status == "approved"
    assert profile.is_shown_by_default is False
    assert profile.is_language_default is True


@pytest.mark.parametrize(
    "field,value",
    [("speaker_id", -1), ("speaker_id", True), ("speaker_id", "3"), ("speaker_id", 1.5),
     ("review_status", "rejected"), ("review_status", "maybe"),
     ("is_shown_by_default", "yes"), ("is_language_default", 1)],
)
def test_bad_catalogue_fields_are_voice_errors(tmp_path, field, value):
    # A rejected voice is never catalogued, so "rejected" is refused too.
    manifest = _write_manifest(tmp_path, voices=[_entry(**{field: value})])
    with pytest.raises(VoiceError):
        VoiceRegistry.from_manifest(manifest, tmp_path)


# -- Chinese support files ----------------------------------------------------


def _chinese_files(data_dir: Path) -> dict:
    """Write stand-in g2pW and tokenizer files; return their recorded checksums."""
    import hashlib

    contents = {
        "g2pW/g2pw.onnx": b"model",
        "g2pW/config.py": b"model_source = 'bert-base-chinese'\n",
        "huggingface/hub/models--bert-base-chinese/snapshots/abc/vocab.txt": b"[PAD]\n",
        "huggingface/hub/models--bert-base-chinese/refs/main": b"abc",
    }
    for relative_path, data in contents.items():
        path = data_dir / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()}


def _chinese_manifest(tmp_path: Path, file_sha256s) -> Path:
    manifest = tmp_path / "voices.json"
    content = {"voices": [_entry()], "chinese_support": {"file_sha256s": file_sha256s}}
    manifest.write_text(json.dumps(content), encoding="utf-8")
    return manifest


def test_bundled_manifest_carries_the_chinese_support_block(tmp_path):
    registry = VoiceRegistry.from_manifest(default_manifest_path(), tmp_path)
    assert registry.chinese_support is not None
    raw = json.loads(default_manifest_path().read_text(encoding="utf-8"))
    assert raw["chinese_support"]["g2pw_archive_sha256"] == (
        "252c6f561c11014fbb243d70aec993a816d82109887b91edcda0261ab9967060"
    )
    assert "_placeholder" not in raw["chinese_support"]


def test_bundled_chinese_support_records_every_g2pw_and_tokenizer_file(tmp_path):
    # Every file of the g2pW archive at piper-checkpoints 0d8f505 (its members
    # sit at the archive root, unpacked into g2pW/) and of the bert-base-chinese
    # tokenizer at 8f23c25, in the Hugging Face cache layout the add-on ships.
    registry = VoiceRegistry.from_manifest(default_manifest_path(), tmp_path)
    snapshot = (
        "huggingface/hub/models--bert-base-chinese/snapshots/"
        "8f23c25b06e129b6c986331a13d8d025a92cf0ea"
    )
    assert set(registry.chinese_support.file_sha256s) == {
        "g2pW/g2pw.onnx", "g2pW/config.py", "g2pW/POLYPHONIC_CHARS.txt",
        "g2pW/MONOPHONIC_CHARS.txt", "g2pW/version",
        "huggingface/hub/models--bert-base-chinese/refs/main",
        f"{snapshot}/config.json", f"{snapshot}/tokenizer.json",
        f"{snapshot}/tokenizer_config.json", f"{snapshot}/vocab.txt",
    }
    refs_main_sha256 = hashlib.sha256(b"8f23c25b06e129b6c986331a13d8d025a92cf0ea").hexdigest()
    assert registry.chinese_support.file_sha256s[
        "huggingface/hub/models--bert-base-chinese/refs/main"
    ] == refs_main_sha256


def test_chinese_support_matching_files_pass(tmp_path):
    data_dir = tmp_path / "data"
    sha256s = _chinese_files(data_dir)
    registry = VoiceRegistry.from_manifest(_chinese_manifest(tmp_path, sha256s), tmp_path)
    assert chinese_support_problem(registry.chinese_support, data_dir) is None


def test_chinese_support_changed_file_is_a_problem(tmp_path):
    data_dir = tmp_path / "data"
    sha256s = _chinese_files(data_dir)
    registry = VoiceRegistry.from_manifest(_chinese_manifest(tmp_path, sha256s), tmp_path)
    (data_dir / "g2pW" / "config.py").write_bytes(b"import os\n")
    problem = chinese_support_problem(registry.chinese_support, data_dir)
    assert "g2pW/config.py" in problem
    assert "checksum" in problem


def test_chinese_support_missing_file_is_a_problem(tmp_path):
    data_dir = tmp_path / "data"
    sha256s = _chinese_files(data_dir)
    registry = VoiceRegistry.from_manifest(_chinese_manifest(tmp_path, sha256s), tmp_path)
    (data_dir / "huggingface/hub/models--bert-base-chinese/snapshots/abc/vocab.txt").unlink()
    assert "missing" in chinese_support_problem(registry.chinese_support, data_dir)


def test_chinese_support_unrecorded_g2pw_file_is_a_problem(tmp_path):
    # Every file in g2pW/ must be accounted for, not just the recorded ones.
    data_dir = tmp_path / "data"
    sha256s = _chinese_files(data_dir)
    registry = VoiceRegistry.from_manifest(_chinese_manifest(tmp_path, sha256s), tmp_path)
    (data_dir / "g2pW" / "extra.py").write_bytes(b"print('hi')\n")
    assert "extra.py" in chinese_support_problem(registry.chinese_support, data_dir)


def test_chinese_support_unrecorded_tokenizer_file_is_a_problem(tmp_path):
    # The whole tokenizer tree is checked too, refs/main included.
    data_dir = tmp_path / "data"
    sha256s = _chinese_files(data_dir)
    registry = VoiceRegistry.from_manifest(_chinese_manifest(tmp_path, sha256s), tmp_path)
    tokenizer = data_dir / "huggingface/hub/models--bert-base-chinese"
    (tokenizer / "snapshots" / "abc" / "tokenizer.json").write_bytes(b"{}")
    assert "tokenizer.json" in chinese_support_problem(registry.chinese_support, data_dir)


def test_chinese_support_changed_tokenizer_ref_is_a_problem(tmp_path):
    data_dir = tmp_path / "data"
    sha256s = _chinese_files(data_dir)
    registry = VoiceRegistry.from_manifest(_chinese_manifest(tmp_path, sha256s), tmp_path)
    (data_dir / "huggingface/hub/models--bert-base-chinese/refs/main").write_bytes(b"other")
    assert "refs/main" in chinese_support_problem(registry.chinese_support, data_dir)


def test_chinese_support_missing_tokenizer_tree_is_a_problem(tmp_path):
    import shutil

    data_dir = tmp_path / "data"
    sha256s = _chinese_files(data_dir)
    registry = VoiceRegistry.from_manifest(_chinese_manifest(tmp_path, sha256s), tmp_path)
    shutil.rmtree(data_dir / "huggingface")
    problem = chinese_support_problem(registry.chinese_support, data_dir)
    assert "models--bert-base-chinese" in problem


def test_chinese_support_without_recorded_checksums_is_a_problem(tmp_path):
    data_dir = tmp_path / "data"
    _chinese_files(data_dir)
    registry = VoiceRegistry.from_manifest(_chinese_manifest(tmp_path, {}), tmp_path)
    assert "not recorded" in chinese_support_problem(registry.chinese_support, data_dir)
    bare = VoiceRegistry.from_manifest(_write_manifest(tmp_path), tmp_path)
    assert bare.chinese_support is None
    assert "not recorded" in chinese_support_problem(bare.chinese_support, data_dir)


@pytest.mark.parametrize(
    "file_sha256s",
    [{"../g2pW/x": "a" * 64}, {"/abs/x": "a" * 64}, {"g2pW/x": "short"}, ["g2pW/x"],
     {"g2pW/../../x": "a" * 64}, {"g2pW\\x": "a" * 64}, {"C:g2pW/x": "a" * 64},
     {"": "a" * 64}],
)
def test_bad_chinese_support_entries_are_voice_errors(tmp_path, file_sha256s):
    with pytest.raises(VoiceError):
        VoiceRegistry.from_manifest(_chinese_manifest(tmp_path, file_sha256s), tmp_path)
