"""A small voice catalogue for tests, so they stay put when the bundled one changes."""

import copy
import hashlib
import json

#: A made-up piper-voices commit, so fixture URLs are pinned like real ones.
FIXTURE_COMMIT = "0123456789abcdef0123456789abcdef01234567"

#: The model and config bytes tests write as placeholder voice files.
PLACEHOLDER_MODEL_BYTES = b"model"
PLACEHOLDER_CONFIG_BYTES = b"{}"


def fixture_entry(voice_id, language, model_stem, **overrides):
    """One pinned catalogue entry whose files no test has on disk unless it writes them."""
    base_url = f"https://huggingface.co/rhasspy/piper-voices/resolve/{FIXTURE_COMMIT}"
    entry = {
        "id": voice_id,
        "name": voice_id,
        "language": language,
        "gender": "unspecified",
        "quality": "medium",
        "license": "public domain",
        "model": f"{model_stem}.onnx",
        "config": f"{model_stem}.onnx.json",
        "model_url": f"{base_url}/{model_stem}.onnx",
        "config_url": f"{base_url}/{model_stem}.onnx.json",
        "model_sha256": "a" * 64,
        "config_sha256": "b" * 64,
        "model_size_bytes": 1000,
        "config_size_bytes": 100,
    }
    entry.update(overrides)
    return entry


#: The shape the bundled catalogue had before 1.0.0: two US English voices, a
#: Mexican and two Castilian Spanish voices, a German voice and a held Mandarin one.
FIXTURE_VOICES = [
    fixture_entry(
        "en_us_kristin", "en_US", "en_US-kristin-medium", is_language_default=True
    ),
    fixture_entry("en_us_john", "en_US", "en_US-john-medium"),
    fixture_entry(
        "es_mx_ald", "es_MX", "es_MX-ald-medium", license="Unlicense", is_language_default=True
    ),
    fixture_entry(
        "es_es_davefx", "es_ES", "es_ES-davefx-medium", license="CC0", is_language_default=True
    ),
    fixture_entry("es_es_carlfm", "es_ES", "es_ES-carlfm-x_low", quality="x_low"),
    fixture_entry(
        "de_de_thorsten", "de_DE", "de_DE-thorsten-medium", license="CC0",
        is_language_default=True,
    ),
    fixture_entry(
        "zh_cn_huayan", "zh_CN", "zh_CN-huayan-medium", license="unknown",
        license_review_required=True,
        notes="HELD FOR LICENSE REVIEW: the dataset license is Unknown.",
    ),
]


def placeholder_voices():
    """:data:`FIXTURE_VOICES`, each pinned to the placeholder files tests write."""
    voices = copy.deepcopy(FIXTURE_VOICES)
    for entry in voices:
        entry["model_sha256"] = hashlib.sha256(PLACEHOLDER_MODEL_BYTES).hexdigest()
        entry["config_sha256"] = hashlib.sha256(PLACEHOLDER_CONFIG_BYTES).hexdigest()
        entry["model_size_bytes"] = len(PLACEHOLDER_MODEL_BYTES)
        entry["config_size_bytes"] = len(PLACEHOLDER_CONFIG_BYTES)
    return voices


def write_catalogue(path, voices, **top_level):
    """Write a catalogue file holding ``voices`` and any other top-level keys."""
    content = dict(top_level)
    content["voices"] = voices
    path.write_text(json.dumps(content), encoding="utf-8")
    return path


def placeholder_catalogue(directory):
    """Write :func:`placeholder_voices` into ``directory``; return its path."""
    directory.mkdir(parents=True, exist_ok=True)
    return write_catalogue(directory / "placeholder_voices.json", placeholder_voices())
