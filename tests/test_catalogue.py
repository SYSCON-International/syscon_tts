"""catalogue-add tests against a stand-in piper-voices repository; nothing touches the network."""

import hashlib
import json

import pytest

from syscon_tts import catalogue
from syscon_tts.catalogue import (
    CatalogueError,
    add_voice,
    canonical_license,
    parse_model_card,
)
from syscon_tts.voices import JENNY_DIOCO_LICENSE, VoiceRegistry

REVISION = "4a409e3cbfd0a189930b38f127a38e107677e8ac"

RDH_LINEAGE = (
    "Finetuned from the rdh base model (medium quality; nl_BE, one Flemish speaker, CC0), "
    "with MRD and SDP."
)
HIFI_TTS_LINEAGE = (
    "Finetuned from the U.S. English hifi_tts_92 base model (medium quality; the voice of "
    "Cori Samuel, Hi-Fi TTS reader 92), with MRD and SDP."
)


def model_card(
    name, quality="medium", language="en_US (English, United States)", speakers=1,
    license_line="CC0", url="https://github.com/OHF-Voice/voice-datasets",
    training=RDH_LINEAGE, requires="Requires Piper 1.5 or higher.",
):
    """A model card in piper-voices' format."""
    return (
        f"# Model card for {name} ({quality})\n\n"
        f"* Language: {language}\n* Speakers: {speakers}\n* Quality: {quality}\n"
        "* Samplerate: 22,050Hz\n\n## Dataset\n\n"
        f"* URL: {url}\n* License: {license_line}\n\n## Training\n\n"
        f"{training}\n\nDefault inference settings are noise_scale 0.5.\n\n{requires}\n"
    )


REVISION_URL = f"https://huggingface.co/rhasspy/piper-voices/resolve/{REVISION}"


class FakePiperVoices:
    """piper-voices at one revision: URL -> file bytes, with its voices.json index."""

    def __init__(self):
        self.files = {}
        self.index = {}

    def add(self, key, card_text, config=None, model_bytes=None):
        locale, name, quality = key.split("-")
        directory = f"{locale.split('_')[0]}/{locale}/{name}/{quality}"
        base_url = f"{REVISION_URL}/{directory}"
        config = config or {"num_speakers": 1, "speaker_id_map": {}}
        self.files[f"{base_url}/MODEL_CARD"] = card_text.encode("utf-8")
        self.files[f"{base_url}/{key}.onnx"] = model_bytes or f"model of {key}".encode()
        self.files[f"{base_url}/{key}.onnx.json"] = json.dumps(config).encode("utf-8")
        self.index[key] = {"name": name, "language": {"code": locale}, "quality": quality}
        self.files[f"{REVISION_URL}/voices.json"] = json.dumps(self.index).encode("utf-8")
        return base_url

    def add_clean_bases(self):
        """The two clean base models the 2026 retrains were fine-tuned from."""
        self.add(
            "nl_BE-rdh-medium",
            model_card("rdh", language="nl_BE (Dutch, Belgium)", license_line="CC0 1.0 Universal",
                       url="https://github.com/r-dh/dutch-vl-tts",
                       training="Trained from scratch, with MRD and SDP."),
        )
        self.add(
            "en_US-hifi_tts_92-medium",
            model_card("hifi_tts_92",
                       license_line="CC BY 4.0 (Hi-Fi Multi-Speaker English TTS Dataset, NVIDIA)",
                       url="https://www.openslr.org/109/",
                       training="Trained from scratch (MRD and SDP). Base model for finetuning, "
                                "replacing lessac."),
        )


@pytest.fixture
def piper_voices(monkeypatch):
    repository = FakePiperVoices()
    repository.add_clean_bases()

    def fake_read_text(url):
        if url not in repository.files:
            raise CatalogueError(f"HTTP 404 fetching {url}")
        return repository.files[url].decode("utf-8")

    def fake_download(url, destination):
        if url not in repository.files:
            raise CatalogueError(f"HTTP 404 fetching {url}")
        destination.write_bytes(repository.files[url])

    monkeypatch.setattr(catalogue, "_read_text", fake_read_text)
    monkeypatch.setattr(catalogue, "_download", fake_download)
    return repository


@pytest.fixture
def catalogue_path(tmp_path):
    path = tmp_path / "voices.json"
    path.write_text(json.dumps({"_comment": "kept as it is", "voices": []}), encoding="utf-8")
    return path


def _voices(catalogue_path):
    return json.loads(catalogue_path.read_text(encoding="utf-8"))["voices"]


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


# -- model cards -------------------------------------------------------------------


def test_model_card_fields_are_read():
    card = parse_model_card(
        model_card("hifi_tts_92", license_line="CC BY 4.0 (Hi-Fi TTS Dataset, NVIDIA Corporation)",
                   url="https://www.openslr.org/109/",
                   training="Trained from scratch (MRD and SDP). Base model for finetuning, "
                            "replacing lessac.")
    )
    assert card.language_code == "en_US"
    assert card.speaker_count == 1
    assert card.dataset_url == "https://www.openslr.org/109/"
    assert card.license_text == "CC BY 4.0 (Hi-Fi TTS Dataset, NVIDIA Corporation)"
    # Only the sentence that says what it was trained from is its lineage, so
    # "replacing lessac" in the next sentence is not read as lessac lineage.
    assert card.lineage == "Trained from scratch (MRD and SDP)."
    assert card.required_piper_version == "1.5"


def test_model_card_spellings_seen_in_piper_voices_are_read():
    kristin = model_card("kristin", language="en_US(English, United States)",
                         license_line="public domain", requires="",
                         training="US English female voice. Single Speaker. Trained from "
                                  "scratch on medium quality settings for 2000 epochs.")
    card = parse_model_card(kristin)
    assert card.language_code == "en_US"
    assert card.lineage == "Trained from scratch on medium quality settings for 2000 epochs."
    assert card.required_piper_version is None
    chaowen = parse_model_card(model_card("chaowen", license_line=" CC0"))
    assert chaowen.license_text == "CC0"
    kathleen = parse_model_card(model_card("kathleen", training=HIFI_TTS_LINEAGE))
    assert kathleen.lineage == HIFI_TTS_LINEAGE


@pytest.mark.parametrize(
    "license_text,dataset_url,expected",
    [
        ("public domain", "https://librivox.org", "public domain"),
        ("CC0", "", "CC0"),
        ("http://unlicense.org", "", "Unlicense"),
        ("CC BY 4.0", "", "CC BY 4.0"),
        ("CC BY 4.0 (Hi-Fi TTS Dataset, NVIDIA Corporation)", "", "CC BY 4.0"),
        ("https://creativecommons.org/licenses/by/4.0/", "", "CC BY 4.0"),
        ("http://creativecommons.org/licenses/by/3.0/", "", "CC BY 3.0"),
        ("https://creativecommons.org/licenses/by-sa/4.0/", "", "CC BY-SA 4.0"),
        ("Apache-2.0", "", "Apache-2.0"),
        ("See URL", "https://github.com/dioco-group/jenny-tts-dataset", JENNY_DIOCO_LICENSE),
        ("See URL", "https://example.com/other-dataset", None),
        ("CC BY-NC-SA 4.0", "", None),
        ("https://creativecommons.org/licenses/by-nc/4.0/", "", None),
        ("Unknown", "", None),
    ],
)
def test_licenses_are_read_into_their_catalogue_names(license_text, dataset_url, expected):
    assert canonical_license(license_text, dataset_url) == expected


# -- catalogue-add -----------------------------------------------------------------


def test_catalogue_add_writes_a_pinned_entry(piper_voices, catalogue_path):
    base_url = piper_voices.add("en_US-joe-medium", model_card("joe"))
    addition = add_voice(
        "en_US-joe-medium", REVISION, catalogue_path, is_language_default=True, gender="male"
    )

    content = json.loads(catalogue_path.read_text(encoding="utf-8"))
    assert content["_comment"] == "kept as it is"
    (entry,) = content["voices"]
    model_bytes = piper_voices.files[f"{base_url}/en_US-joe-medium.onnx"]
    config_bytes = piper_voices.files[f"{base_url}/en_US-joe-medium.onnx.json"]
    assert entry["id"] == "en_us_joe_medium"
    assert entry["name"] == "Joe - US English, male"
    assert entry["language"] == "en_US"
    assert entry["model_url"] == f"{base_url}/en_US-joe-medium.onnx"
    assert entry["config_url"] == f"{base_url}/en_US-joe-medium.onnx.json"
    assert entry["model_sha256"] == _sha256(model_bytes)
    assert entry["config_sha256"] == _sha256(config_bytes)
    assert entry["model_size_bytes"] == len(model_bytes)
    assert entry["config_size_bytes"] == len(config_bytes)
    assert entry["license"] == "CC0"
    assert entry["lineage"] == RDH_LINEAGE
    assert entry["review_status"] == "unverified"
    assert entry["is_shown_by_default"] is True
    assert entry["is_language_default"] is True
    assert "en_US-joe-medium" in entry["credit"] and "CC0" in entry["credit"]
    assert "license_review_required" not in entry
    assert [written["id"] for written in addition.entries] == ["en_us_joe_medium"]
    assert REVISION in addition.summary and "CC0" in addition.summary
    # What it wrote is a valid catalogue that does not hold the voice.
    profile = VoiceRegistry.from_manifest(catalogue_path, catalogue_path.parent).get(entry["id"])
    assert not profile.requires_license_review


def test_catalogue_add_refuses_rejected_review_status(piper_voices, catalogue_path):
    piper_voices.add("en_US-joe-medium", model_card("joe"))
    with pytest.raises(CatalogueError, match="rejected voice is never catalogued"):
        add_voice("en_US-joe-medium", REVISION, catalogue_path, review_status="rejected")
    assert _voices(catalogue_path) == []


def test_catalogue_add_refuses_a_branch_name_for_a_revision(piper_voices, catalogue_path):
    with pytest.raises(CatalogueError, match="full 40-character commit"):
        add_voice("en_US-joe-medium", "main", catalogue_path)


def test_catalogue_add_refuses_a_non_commercial_license(piper_voices, catalogue_path):
    piper_voices.add("en_US-amy-medium", model_card("amy", license_line="CC BY-NC-SA 4.0"))
    with pytest.raises(CatalogueError, match="--license-review-required"):
        add_voice("en_US-amy-medium", REVISION, catalogue_path)
    assert _voices(catalogue_path) == []


def test_license_review_required_writes_a_held_entry(piper_voices, catalogue_path):
    piper_voices.add("en_US-amy-medium", model_card("amy", license_line="CC BY-NC-SA 4.0"))
    add_voice(
        "en_US-amy-medium", REVISION, catalogue_path, is_license_review_required=True,
        is_language_default=True,
    )
    (entry,) = _voices(catalogue_path)
    assert entry["license"] == "CC BY-NC-SA 4.0"
    assert entry["license_review_required"] is True
    profile = VoiceRegistry.from_manifest(catalogue_path, catalogue_path.parent).get(entry["id"])
    assert profile.requires_license_review


@pytest.mark.parametrize(
    "training",
    [
        "Finetuned from U.S. English lessac (medium) for 1000 epochs.",
        "Finetuned from the LibriTTS-R base model.",
        "Fine-tuned from ryan (high).",
        "Finetuned from xiao_ya (medium).",
    ],
)
def test_catalogue_add_refuses_a_refused_lineage(piper_voices, catalogue_path, training):
    # Held is not enough for these: they are never catalogued, licence review or not.
    piper_voices.add(
        "es_ES-old-medium",
        model_card("old", language="es_ES (Spanish, Spain)", training=training),
    )
    with pytest.raises(CatalogueError, match="lineage"):
        add_voice(
            "es_ES-old-medium", REVISION, catalogue_path, is_license_review_required=True
        )
    assert _voices(catalogue_path) == []


def test_catalogue_add_refuses_a_piper_newer_than_the_engine(piper_voices, catalogue_path):
    piper_voices.add(
        "en_US-new-medium", model_card("new", requires="Requires Piper 1.9 or higher.")
    )
    with pytest.raises(CatalogueError, match="1.8.0"):
        add_voice("en_US-new-medium", REVISION, catalogue_path)
    assert _voices(catalogue_path) == []


def test_catalogue_add_accepts_the_jenny_dioco_licence(piper_voices, catalogue_path):
    piper_voices.add(
        "en_GB-jenny_dioco-medium",
        model_card("jenny_dioco", language="en_GB (English, Great Britain)",
                   license_line="See URL",
                   url="https://github.com/dioco-group/jenny-tts-dataset",
                   training=HIFI_TTS_LINEAGE),
    )
    add_voice(
        "en_GB-jenny_dioco-medium", REVISION, catalogue_path, gender="female",
        is_language_default=True,
    )
    (entry,) = _voices(catalogue_path)
    assert entry["license"] == JENNY_DIOCO_LICENSE
    assert entry["name"] == "Jenny (Dioco) - UK English, female"
    assert "Jenny (Dioco)" in entry["credit"]
    assert "Hi-Fi Multi-Speaker English TTS Dataset" in entry["credit"]


def test_jenny_dioco_must_keep_its_name(piper_voices, catalogue_path):
    piper_voices.add(
        "en_GB-jenny_dioco-medium",
        model_card("jenny_dioco", language="en_GB (English, Great Britain)",
                   license_line="See URL",
                   url="https://github.com/dioco-group/jenny-tts-dataset"),
    )
    with pytest.raises(CatalogueError, match="Jenny \\(Dioco\\)"):
        add_voice("en_GB-jenny_dioco-medium", REVISION, catalogue_path, name="Jenny")


def test_another_custom_license_is_refused(piper_voices, catalogue_path):
    piper_voices.add(
        "en_GB-other-medium",
        model_card("other", language="en_GB (English, Great Britain)",
                   license_line="See URL", url="https://example.com/dataset"),
    )
    with pytest.raises(CatalogueError, match="not on the allow-list"):
        add_voice("en_GB-other-medium", REVISION, catalogue_path)


def test_a_voice_built_on_hifi_tts_92_credits_its_dataset(piper_voices, catalogue_path):
    piper_voices.add("en_US-kathleen-medium", model_card("kathleen", training=HIFI_TTS_LINEAGE))
    add_voice("en_US-kathleen-medium", REVISION, catalogue_path, is_language_default=True)
    (entry,) = _voices(catalogue_path)
    assert entry["license"] == "CC0"
    assert "Hi-Fi Multi-Speaker English TTS Dataset" in entry["credit"]
    assert "CC BY 4.0" in entry["credit"]


LIBRITTS_CONFIG = {
    "num_speakers": 4,
    "speaker_id_map": {"p3922": 0, "p1422": 1, "p8699": 2, "p70": 3},
}


def _libritts(piper_voices):
    card = model_card("libritts", quality="high", speakers=4, license_line="CC BY 4.0",
                      url="http://www.openslr.org/60/", requires="",
                      training="Trained from scratch on train-clean-360.")
    piper_voices.add("en_US-libritts-high", card, config=LIBRITTS_CONFIG)


def _review(tmp_path, offered, default_speaker_name):
    path = tmp_path / "voice_selection.json"
    content = {"default_speaker_name": default_speaker_name, "offered": offered}
    path.write_text(json.dumps(content), encoding="utf-8")
    return path


def _offered(speaker_name, speaker_id, review_status="approved", is_shown_by_default=True):
    return {
        "speaker_id": speaker_id, "speaker_name": speaker_name, "review_status": review_status,
        "is_shown_by_default": is_shown_by_default, "pitch_band_name": "Higher",
    }


def test_catalogue_add_from_review_writes_one_entry_per_speaker(
    piper_voices, catalogue_path, tmp_path
):
    _libritts(piper_voices)
    review = _review(
        tmp_path,
        [_offered("p1422", 1), _offered("p8699", 2, is_shown_by_default=False),
         _offered("p70", 3, review_status="unverified")],
        "p1422",
    )
    add_voice(
        "en_US-libritts-high", REVISION, catalogue_path, review_path=review,
        is_language_default=True, name="LibriTTS",
    )

    entries = _voices(catalogue_path)
    assert [entry["id"] for entry in entries] == [
        "en_us_libritts_high_p1422", "en_us_libritts_high_p8699", "en_us_libritts_high_p70",
    ]
    assert [entry["speaker_id"] for entry in entries] == [1, 2, 3]
    assert [entry["review_status"] for entry in entries] == ["approved", "approved", "unverified"]
    assert [entry["is_shown_by_default"] for entry in entries] == [True, False, True]
    assert [entry["is_language_default"] for entry in entries] == [True, False, False]
    assert {entry["model"] for entry in entries} == {"en_US-libritts-high.onnx"}
    assert entries[0]["name"] == "LibriTTS p1422 - US English"
    registry = VoiceRegistry.from_manifest(catalogue_path, catalogue_path.parent)
    assert registry.get("en_us_libritts_high_p8699").speaker_id == 2

    # A later review pass replaces the model's whole set: dropped speakers go.
    smaller = _review(tmp_path, [_offered("p1422", 1)], "p1422")
    add_voice(
        "en_US-libritts-high", REVISION, catalogue_path, review_path=smaller,
        is_language_default=True, name="LibriTTS",
    )
    assert [entry["id"] for entry in _voices(catalogue_path)] == ["en_us_libritts_high_p1422"]


def test_from_review_refuses_a_speaker_the_model_does_not_have(
    piper_voices, catalogue_path, tmp_path
):
    _libritts(piper_voices)
    review = _review(tmp_path, [_offered("p1422", 2)], "p1422")
    with pytest.raises(CatalogueError, match="p1422"):
        add_voice("en_US-libritts-high", REVISION, catalogue_path, review_path=review)
    assert _voices(catalogue_path) == []


def test_from_review_refuses_a_rejected_speaker(piper_voices, catalogue_path, tmp_path):
    _libritts(piper_voices)
    review = _review(tmp_path, [_offered("p1422", 1, review_status="rejected")], "p1422")
    with pytest.raises(CatalogueError, match="rejected"):
        add_voice("en_US-libritts-high", REVISION, catalogue_path, review_path=review)


def test_a_multi_speaker_model_needs_speaker_ids(piper_voices, catalogue_path):
    _libritts(piper_voices)
    with pytest.raises(CatalogueError, match="--speaker-id"):
        add_voice("en_US-libritts-high", REVISION, catalogue_path)


def test_one_speaker_entry_per_speaker_id(piper_voices, catalogue_path):
    piper_voices.add(
        "es_ES-sharvard-medium",
        model_card("sharvard", language="es_ES (Spanish, Spain)", speakers=2,
                   license_line="http://creativecommons.org/licenses/by/3.0/",
                   training=HIFI_TTS_LINEAGE),
        config={"num_speakers": 2, "speaker_id_map": {"M": 0, "F": 1}},
    )
    add_voice(
        "es_ES-sharvard-medium", REVISION, catalogue_path, speaker_ids=[0], gender="male",
        is_language_default=True,
    )
    add_voice("es_ES-sharvard-medium", REVISION, catalogue_path, speaker_ids=[1], gender="female")
    entries = _voices(catalogue_path)
    assert [entry["id"] for entry in entries] == [
        "es_es_sharvard_medium_m", "es_es_sharvard_medium_f",
    ]
    assert [entry["name"] for entry in entries] == [
        "Sharvard M - Spanish (Spain), male", "Sharvard F - Spanish (Spain), female",
    ]
    assert all(entry["license"] == "CC BY 3.0" for entry in entries)


def test_a_new_language_default_replaces_the_old_one(piper_voices, catalogue_path):
    piper_voices.add("en_US-joe-medium", model_card("joe"))
    piper_voices.add("en_US-mike-medium", model_card("mike"))
    add_voice("en_US-joe-medium", REVISION, catalogue_path, is_shown_by_default=True,
              is_language_default=True)
    add_voice("en_US-mike-medium", REVISION, catalogue_path, is_shown_by_default=True,
              is_language_default=True)
    defaults = [entry["id"] for entry in _voices(catalogue_path) if entry["is_language_default"]]
    assert defaults == ["en_us_mike_medium"]


def test_a_language_default_must_be_shown_by_default(piper_voices, catalogue_path):
    piper_voices.add("en_US-joe-medium", model_card("joe"))
    with pytest.raises(CatalogueError, match="shown by default"):
        add_voice(
            "en_US-joe-medium", REVISION, catalogue_path, is_language_default=True,
            is_shown_by_default=False,
        )


def _insert_entries(catalogue_path, *entries):
    """Put hand-made entries at the top of the catalogue, as an earlier release left them."""
    content = json.loads(catalogue_path.read_text(encoding="utf-8"))
    content["voices"][0:0] = list(entries)
    catalogue_path.write_text(json.dumps(content), encoding="utf-8")


def _old_entry(voice_id, model_stem, language="es_ES", **overrides):
    entry = {
        "id": voice_id, "name": "Old", "language": language,
        "model": f"{model_stem}.onnx", "config": f"{model_stem}.onnx.json",
        "model_sha256": "a" * 64, "config_sha256": "b" * 64,
    }
    entry.update(overrides)
    return entry


def test_an_id_re_pins_its_entry_in_place(piper_voices, catalogue_path):
    # es_es_davefx keeps its id, its place and its listing, and moves to its retrain.
    piper_voices.add("en_US-joe-medium", model_card("joe"))
    add_voice("en_US-joe-medium", REVISION, catalogue_path, is_language_default=True)
    _insert_entries(catalogue_path, _old_entry(
        "es_es_davefx", "es_ES-davefx-medium", review_status="approved",
        is_shown_by_default=True, is_language_default=True,
    ))
    piper_voices.add(
        "es_ES-davefx-medium", model_card("davefx", language="es_ES (Spanish, Spain)")
    )

    add_voice("es_ES-davefx-medium", REVISION, catalogue_path, voice_id="es_es_davefx")

    entries = _voices(catalogue_path)
    assert [entry["id"] for entry in entries] == ["es_es_davefx", "en_us_joe_medium"]
    assert entries[0]["model_sha256"] != "a" * 64
    # Inherited from the entry it replaces, since none of them was given.
    assert entries[0]["review_status"] == "approved"
    assert entries[0]["is_shown_by_default"] is True
    assert entries[0]["is_language_default"] is True


def test_a_re_pin_keeps_a_hidden_voice_hidden(piper_voices, catalogue_path):
    _insert_entries(
        catalogue_path,
        _old_entry("es_es_carlfm", "es_ES-carlfm-x_low", is_language_default=True),
        _old_entry("es_es_davefx", "es_ES-davefx-medium", review_status="approved",
                   is_shown_by_default=False, is_language_default=False),
    )
    piper_voices.add(
        "es_ES-davefx-medium", model_card("davefx", language="es_ES (Spanish, Spain)")
    )
    add_voice("es_ES-davefx-medium", REVISION, catalogue_path, voice_id="es_es_davefx")
    davefx = {entry["id"]: entry for entry in _voices(catalogue_path)}["es_es_davefx"]
    assert davefx["review_status"] == "approved"
    assert davefx["is_shown_by_default"] is False
    assert davefx["is_language_default"] is False


def test_given_flags_win_over_the_re_pinned_entry(piper_voices, catalogue_path):
    _insert_entries(
        catalogue_path,
        _old_entry("es_es_carlfm", "es_ES-carlfm-x_low", is_language_default=True),
        _old_entry("es_es_davefx", "es_ES-davefx-medium", review_status="approved",
                   is_shown_by_default=False),
    )
    piper_voices.add(
        "es_ES-davefx-medium", model_card("davefx", language="es_ES (Spanish, Spain)")
    )
    add_voice(
        "es_ES-davefx-medium", REVISION, catalogue_path, voice_id="es_es_davefx",
        review_status="unverified", is_shown_by_default=True,
    )
    davefx = {entry["id"]: entry for entry in _voices(catalogue_path)}["es_es_davefx"]
    assert davefx["review_status"] == "unverified"
    assert davefx["is_shown_by_default"] is True


def test_a_new_single_voice_is_shown_by_default(piper_voices, catalogue_path):
    # Every voice that is not a reviewed libritts-high speaker is shown by default.
    piper_voices.add("en_US-joe-medium", model_card("joe"))
    piper_voices.add("en_US-mike-medium", model_card("mike"))
    add_voice("en_US-joe-medium", REVISION, catalogue_path, is_language_default=True)
    add_voice("en_US-mike-medium", REVISION, catalogue_path)
    mike = {entry["id"]: entry for entry in _voices(catalogue_path)}["en_us_mike_medium"]
    assert mike["is_shown_by_default"] is True
    assert mike["is_language_default"] is False
    assert mike["review_status"] == "unverified"


def test_a_write_that_leaves_a_language_without_a_default_is_refused(
    piper_voices, catalogue_path
):
    piper_voices.add("en_US-joe-medium", model_card("joe"))
    with pytest.raises(CatalogueError, match="exactly one language default"):
        add_voice("en_US-joe-medium", REVISION, catalogue_path)
    assert _voices(catalogue_path) == []


def test_re_pinning_a_default_without_its_flag_is_refused(piper_voices, catalogue_path):
    piper_voices.add("en_US-joe-medium", model_card("joe"))
    add_voice("en_US-joe-medium", REVISION, catalogue_path, is_language_default=True)
    with pytest.raises(CatalogueError, match="exactly one language default"):
        add_voice("en_US-joe-medium", REVISION, catalogue_path, is_language_default=False)
    assert _voices(catalogue_path)[0]["is_language_default"] is True


# -- lineage traced through every voice it names ----------------------------------------

OLD_DAVEFX_TRAINING = "Finetuned from U.S. English lessac voice (medium quality)."
OLD_ALD_TRAINING = "Finetuned from Spanish davefx voice (medium quality)."
BRYCE_TRAINING = (
    "US English male voice. Single Speaker. Finetuned for an additional 1000 epochs from an "
    "unreleased voice which had 2500 epochs. This is my voice."
)


def _old_spanish_voices(piper_voices):
    """The c10ece1 cards: ald fine-tuned from davefx, davefx from lessac."""
    piper_voices.add(
        "en_US-lessac-medium",
        model_card("lessac", license_line="https://www.cstr.ed.ac.uk/license.html",
                   training="Trained from scratch.", requires=""),
    )
    piper_voices.add(
        "es_ES-davefx-medium",
        model_card("davefx", language="es_ES (Spanish, Spain)", training=OLD_DAVEFX_TRAINING,
                   requires=""),
    )
    piper_voices.add(
        "es_MX-ald-medium",
        model_card("ald", language="es_MX (Spanish, Mexico)", license_line="http://unlicense.org",
                   url="https://huggingface.co/datasets/rmcpantoja/Ald_Mexican_Spanish_speech_dataset",
                   training=OLD_ALD_TRAINING, requires=""),
    )


def test_a_lessac_lineage_one_step_removed_is_refused(piper_voices, catalogue_path):
    # The c10ece1 es_MX-ald-medium card names only davefx; davefx's card names lessac.
    _old_spanish_voices(piper_voices)
    with pytest.raises(CatalogueError, match="es_ES-davefx-medium") as excinfo:
        add_voice(
            "es_MX-ald-medium", REVISION, catalogue_path, is_language_default=True,
            is_license_review_required=True,
        )
    assert "lessac" in str(excinfo.value)
    assert _voices(catalogue_path) == []


def test_a_refused_lineage_cannot_be_cleared_by_hand(piper_voices, catalogue_path):
    _old_spanish_voices(piper_voices)
    with pytest.raises(CatalogueError, match="lessac"):
        add_voice(
            "es_MX-ald-medium", REVISION, catalogue_path, is_language_default=True,
            lineage_cleared="Reviewed by hand.",
        )


def test_a_lineage_traced_to_a_clean_base_passes(piper_voices, catalogue_path):
    # A voice fine-tuned from kathleen, which is fine-tuned from hifi_tts_92 (from scratch).
    piper_voices.add("en_US-kathleen-medium", model_card("kathleen", training=HIFI_TTS_LINEAGE))
    piper_voices.add(
        "en_US-grandchild-medium",
        model_card("grandchild",
                   training="Finetuned from the U.S. English kathleen voice (medium quality)."),
    )
    addition = add_voice(
        "en_US-grandchild-medium", REVISION, catalogue_path, is_language_default=True
    )
    (entry,) = _voices(catalogue_path)
    assert "license_review_required" not in entry
    # The Hi-Fi TTS credit is inherited through kathleen.
    assert "Hi-Fi Multi-Speaker English TTS Dataset" in entry["credit"]
    assert (
        "en_US-grandchild-medium -> en_US-kathleen-medium -> en_US-hifi_tts_92-medium"
        in addition.summary
    )


def test_an_rdh_retrain_traces_to_its_clean_base(piper_voices, catalogue_path):
    piper_voices.add("es_MX-ald-medium", model_card("ald", language="es_MX (Spanish, Mexico)"))
    addition = add_voice("es_MX-ald-medium", REVISION, catalogue_path, is_language_default=True)
    (entry,) = _voices(catalogue_path)
    assert "license_review_required" not in entry
    assert "es_MX-ald-medium -> nl_BE-rdh-medium" in addition.summary


@pytest.mark.parametrize(
    "training", ["US English male voice. Single Speaker.", BRYCE_TRAINING],
    ids=["no_lineage", "unreleased_base"],
)
def test_an_untraceable_lineage_is_held(piper_voices, catalogue_path, training):
    piper_voices.add(
        "en_US-bryce-medium",
        model_card("bryce", license_line="public domain", training=training, requires=""),
    )
    addition = add_voice("en_US-bryce-medium", REVISION, catalogue_path, is_language_default=True)
    (entry,) = _voices(catalogue_path)
    assert entry["license_review_required"] is True
    assert "lineage cannot be traced" in entry["notes"]
    assert "held for license review" in addition.summary


def test_a_person_can_clear_an_untraceable_lineage(piper_voices, catalogue_path):
    piper_voices.add(
        "en_US-bryce-medium",
        model_card("bryce", license_line="public domain", training=BRYCE_TRAINING, requires=""),
    )
    add_voice(
        "en_US-bryce-medium", REVISION, catalogue_path, is_language_default=True,
        lineage_cleared="Fine-tuned from the author's own earlier voice; reviewed.",
    )
    (entry,) = _voices(catalogue_path)
    assert "license_review_required" not in entry
    assert "Fine-tuned from the author's own earlier voice; reviewed." in entry["notes"]


# -- display names ---------------------------------------------------------------------------


def _cori_card(quality):
    return model_card(
        "cori", quality=quality, language="en_GB (English, Great Britain)",
        license_line="public domain", training="Trained from scratch.", requires="",
    )


def test_a_voice_shipped_in_two_qualities_names_its_quality(piper_voices, catalogue_path):
    piper_voices.add("en_GB-cori-high", _cori_card("high"))
    piper_voices.add("en_GB-cori-medium", _cori_card("medium"))
    add_voice(
        "en_GB-cori-high", REVISION, catalogue_path, name="Cori", gender="female",
        is_language_default=True,
    )
    (only_quality,) = _voices(catalogue_path)
    assert only_quality["name"] == "Cori - UK English, female"

    add_voice("en_GB-cori-medium", REVISION, catalogue_path, name="Cori", gender="female")

    entries = {entry["id"]: entry for entry in _voices(catalogue_path)}
    assert entries["en_gb_cori_high"]["name"] == "Cori (high) - UK English, female"
    assert entries["en_gb_cori_medium"]["name"] == "Cori (medium) - UK English, female"
    for entry in entries.values():
        assert entry["credit"].startswith(f"{entry['name']}: "), entry["credit"]


def test_another_entry_for_the_same_file_with_another_hash_is_refused(
    piper_voices, catalogue_path
):
    content = json.loads(catalogue_path.read_text(encoding="utf-8"))
    content["voices"].append({
        "id": "es_es_davefx", "name": "Old", "language": "es_ES",
        "model": "es_ES-davefx-medium.onnx", "config": "es_ES-davefx-medium.onnx.json",
        "model_sha256": "a" * 64, "config_sha256": "b" * 64,
    })
    catalogue_path.write_text(json.dumps(content), encoding="utf-8")
    piper_voices.add(
        "es_ES-davefx-medium", model_card("davefx", language="es_ES (Spanish, Spain)")
    )
    with pytest.raises(CatalogueError, match="es_es_davefx"):
        add_voice("es_ES-davefx-medium", REVISION, catalogue_path)


def test_pinned_piper_version_matches_the_dependency():
    from pathlib import Path

    tomllib = pytest.importorskip("tomllib")
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    dependencies = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["dependencies"]
    assert f"piper-tts=={catalogue.PINNED_PIPER_VERSION}" in dependencies
