"""``syscon-tts catalogue-add``: vets a piper-voices voice's license and lineage, writes its entry.

A developer tool: it needs the network and writes the source tree's ``voices.json``.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import download
from .config import default_manifest_path
from .errors import SysconTTSError
from .hashing import file_sha256
from .voices import (
    JENNY_DIOCO_LICENSE,
    REVIEW_STATUSES,
    license_key,
    normalize_language,
)

#: The piper-tts version syscon-tts pins; a voice that needs a newer Piper is refused.
PINNED_PIPER_VERSION = "1.8.0"

#: Where piper-voices files are downloaded from, at a pinned commit.
PIPER_VOICES_DOWNLOAD_URL = "https://huggingface.co/rhasspy/piper-voices/resolve"

#: The review status a voice can be given that is never catalogued.
REJECTED_REVIEW_STATUS = "rejected"

#: The name the Jenny dataset's license requires wherever the voice is listed.
JENNY_DIOCO_NAME = "Jenny (Dioco)"

#: The Jenny dataset; its model card states the license only as "See URL".
_JENNY_DIOCO_DATASET = "github.com/dioco-group/jenny-tts-dataset"

#: Display names of the locales PlantStar offers; others use the model card's wording.
LANGUAGE_LABELS = {
    "en_US": "US English",
    "en_GB": "UK English",
    "es_ES": "Spanish (Spain)",
    "es_MX": "Mexican Spanish",
    "zh_CN": "Mandarin Chinese",
}

#: Lineages refused whatever the dataset license, and why.
_REFUSED_LINEAGES = (
    (re.compile(r"lessac", re.IGNORECASE), "en_US-lessac, whose training data is research-only"),
    (re.compile(r"libritts[-_ ]?r\b|openslr\.org/141", re.IGNORECASE), "LibriTTS-R"),
    (re.compile(r"\bryan\b", re.IGNORECASE), "en_US-ryan, whose dataset is non-commercial"),
    (re.compile(r"xiao[_ ]?ya", re.IGNORECASE), "zh_CN-xiao_ya, whose dataset is non-commercial"),
)

#: Base models whose CC BY dataset a voice fine-tuned from them must also credit.
_INHERITED_CREDITS = (
    (
        re.compile(r"\bhifi_tts_92\b"),
        "Fine-tuned from Piper's hifi_tts_92 base model, trained on the Hi-Fi Multi-Speaker "
        "English TTS Dataset (NVIDIA Corporation; reader 92, Cori Samuel), CC BY 4.0, "
        "https://www.openslr.org/109/.",
    ),
)

_FULL_COMMIT = re.compile(r"[0-9a-f]{40}")
_PIPER_KEY = re.compile(r"([a-z]{2,3}_[A-Z]{2})-([A-Za-z0-9_]+)-(x_low|low|medium|high)")
_LANGUAGE_LINE = re.compile(
    r"^\*\s*Language:\s*([A-Za-z]{2,3}_[A-Za-z]{2,3})\s*(?:\((.*)\))?", re.MULTILINE
)
_SPEAKERS_LINE = re.compile(r"^\*\s*Speakers:\s*(\d+)", re.MULTILINE)
_QUALITY_LINE = re.compile(r"^\*\s*Quality:\s*(\S+)", re.MULTILINE)
_URL_LINE = re.compile(r"^\*\s*URL:\s*(\S+)", re.MULTILINE)
_LICENSE_LINE = re.compile(r"^\*\s*License:\s*(.+?)\s*$", re.MULTILINE)
_REQUIRES_PIPER = re.compile(
    r"Requires Piper (\d+(?:\.\d+)*) or (?:higher|later|newer)", re.IGNORECASE
)
# A sentence ends at a period after a lower-case word, a digit, a ")" or an
# acronym ("SDP."), never inside "U.S.".
_SENTENCE_END = re.compile(r"(?:(?<=[a-z0-9)]\.)|(?<=[A-Z]{2}\.))\s+(?=[A-Z])")
_LINEAGE_SENTENCE = re.compile(r"\b(fine-?tuned|trained)\b", re.IGNORECASE)
_TRAILING_PARENTHETICAL = re.compile(r"^(.*?)\s*\((.*)\)\s*$")

#: How many "fine-tuned from" steps catalogue-add follows before calling a lineage untraceable.
_MAXIMUM_LINEAGE_STEPS = 8
_TRAINED_FROM_SCRATCH = re.compile(r"\btrained from scratch\b", re.IGNORECASE)
_FROM_PHRASE = re.compile(r"\bfrom\b(.*)", re.IGNORECASE | re.DOTALL)
_NAME_TOKEN = re.compile(r"[A-Za-z0-9_]+")
_QUALITY_WORD = re.compile(r"\b(x_low|low|medium|high)\b")
_LOCALE_WORD = re.compile(r"\b([a-z]{2,3}_[A-Z]{2})\b")


class CatalogueError(SysconTTSError):
    """A voice cannot be catalogued as asked; the message says why."""


@dataclass(frozen=True)
class ModelCard:
    """The fields of a piper-voices ``MODEL_CARD`` that decide whether a voice is catalogued."""

    language_code: str
    language_description: str
    speaker_count: Optional[int]
    quality: str
    dataset_url: str
    license_text: str
    lineage: str
    required_piper_version: Optional[str]


@dataclass(frozen=True)
class PiperVoiceKey:
    """A piper-voices voice key such as ``en_US-libritts-high``."""

    locale: str
    name: str
    quality: str

    @property
    def key(self) -> str:
        return f"{self.locale}-{self.name}-{self.quality}"

    @property
    def directory(self) -> str:
        """Its folder in piper-voices, e.g. ``en/en_US/libritts/high``."""
        return f"{self.locale.split('_')[0]}/{self.locale}/{self.name}/{self.quality}"

    @property
    def base_id(self) -> str:
        """The catalogue id derived from the key, e.g. ``en_us_libritts_high``."""
        return self.key.lower().replace("-", "_")


@dataclass(frozen=True)
class CatalogueAddition:
    """What ``catalogue-add`` wrote, and the summary to paste into the pull request."""

    entries: List[Dict[str, Any]]
    summary: str


@dataclass(frozen=True)
class _Speaker:
    """One entry to write; a None flag was not given and comes from the entry it replaces."""

    speaker_id: Optional[int]
    speaker_name: Optional[str]
    review_status: Optional[str]
    is_shown_by_default: Optional[bool]
    is_language_default: Optional[bool]


@dataclass(frozen=True)
class _VoiceFiles:
    model_name: str
    config_name: str
    model_sha256: str
    config_sha256: str
    model_size_bytes: int
    config_size_bytes: int
    config: Dict[str, Any]


def _section(text: str, heading: str) -> str:
    """The body of a ``## heading`` section, or empty when the card has none."""
    match = re.search(rf"^##\s+{heading}\s*$(.*?)(?=^##\s|\Z)", text, re.MULTILINE | re.DOTALL)
    return match.group(1) if match else ""


def _lineage(training_text: str) -> str:
    """The first sentence of the training section that says what the model was trained from."""
    for line in training_text.splitlines():
        for sentence in _SENTENCE_END.split(line.strip()):
            if _LINEAGE_SENTENCE.search(sentence):
                return sentence.strip()
    return ""


def parse_model_card(text: str) -> ModelCard:
    """Read a piper-voices ``MODEL_CARD``; a card with no language line is refused."""
    language_match = _LANGUAGE_LINE.search(text)
    if not language_match:
        raise CatalogueError("The model card has no '* Language:' line, so it cannot be vetted.")
    dataset_text = _section(text, "Dataset")
    speakers_match = _SPEAKERS_LINE.search(text)
    quality_match = _QUALITY_LINE.search(text)
    url_match = _URL_LINE.search(dataset_text)
    license_match = _LICENSE_LINE.search(dataset_text)
    requires_match = _REQUIRES_PIPER.search(text)
    return ModelCard(
        language_code=language_match.group(1),
        language_description=(language_match.group(2) or "").strip(),
        speaker_count=int(speakers_match.group(1)) if speakers_match else None,
        quality=quality_match.group(1) if quality_match else "",
        dataset_url=url_match.group(1) if url_match else "",
        license_text=license_match.group(1).strip() if license_match else "",
        lineage=_lineage(_section(text, "Training")),
        required_piper_version=requires_match.group(1) if requires_match else None,
    )


def _split_license(license_text: str) -> Tuple[str, str]:
    """A license line's license and the attribution in its trailing parentheses, if any."""
    match = _TRAILING_PARENTHETICAL.match(license_text.strip())
    if match:
        return match.group(1), match.group(2).strip()
    return license_text.strip(), ""


def canonical_license(license_text: str, dataset_url: str) -> Optional[str]:
    """The catalogue name of a license on the allow-list, or None when it is not on it."""
    key = license_key(_split_license(license_text)[0])
    is_see_url = key in ("see url", "see dataset url")
    if is_see_url:
        if _JENNY_DIOCO_DATASET in dataset_url.lower():
            return JENNY_DIOCO_LICENSE
        return None
    named_licenses = {
        "public domain": "public domain",
        "cc0": "CC0",
        "cc0 1.0": "CC0",
        "creativecommons.org/publicdomain/zero/1.0": "CC0",
        "unlicense": "Unlicense",
        "the unlicense": "Unlicense",
        "unlicense.org": "Unlicense",
        "apache 2.0": "Apache-2.0",
        "apache license 2.0": "Apache-2.0",
        "apache.org/licenses/license-2.0": "Apache-2.0",
        license_key(JENNY_DIOCO_LICENSE): JENNY_DIOCO_LICENSE,
    }
    if key in named_licenses:
        return named_licenses[key]
    words_match = re.fullmatch(r"cc by( sa)? (\d(?:\.\d)?)", key)
    url_match = re.fullmatch(r"creativecommons\.org/licenses/by(-sa)?/(\d\.\d)(?:/[a-z]{2})?", key)
    match = words_match or url_match
    if match:
        share_alike = "-SA" if match.group(1) else ""
        return f"CC BY{share_alike} {match.group(2)}"
    return None


def _version_numbers(version: str) -> Tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def parse_piper_key(key: str) -> PiperVoiceKey:
    """Split ``en_US-libritts-high`` into its locale, voice name and quality."""
    match = _PIPER_KEY.fullmatch(key)
    if not match:
        raise CatalogueError(
            f"'{key}' is not a piper-voices key; expected <locale>-<name>-<quality>, "
            "e.g. en_US-libritts-high."
        )
    return PiperVoiceKey(*match.groups())


def source_tree_catalogue_path() -> Path:
    """The ``voices.json`` of the source checkout this package runs from."""
    path = default_manifest_path()
    project_root = path.parents[3]
    if not (project_root / "pyproject.toml").is_file():
        raise CatalogueError(
            f"{path} is not in a syscon-tts source checkout; run catalogue-add from an "
            "editable install, or name the file with --catalogue."
        )
    return path


def _read_text(url: str) -> str:
    try:
        with urllib.request.urlopen(url, timeout=download.DEFAULT_TIMEOUT) as response:
            return response.read().decode("utf-8")
    except (urllib.error.URLError, OSError, UnicodeDecodeError) as error:
        raise CatalogueError(f"Cannot read {url}: {error}") from error


def _download(url: str, destination: Path) -> None:
    try:
        download._fetch(url, destination)
    except download.DownloadError as error:
        raise CatalogueError(str(error)) from error


def _vetted_license(card: ModelCard, is_license_review_required: bool) -> Tuple[str, bool]:
    """The voice's catalogue license and whether it is held; one off the allow-list must be held."""
    license_name = canonical_license(card.license_text, card.dataset_url)
    if license_name:
        return license_name, is_license_review_required
    if is_license_review_required:
        return card.license_text or "unknown", True
    raise CatalogueError(
        f"License '{card.license_text}' (dataset {card.dataset_url or 'not stated'}) is not on "
        "the allow-list: public domain, CC0, Unlicense, CC BY, CC BY-SA, Apache-2.0 and the "
        f"{JENNY_DIOCO_LICENSE}. Add it with --license-review-required to catalogue it held "
        "until legal clears it."
    )


@dataclass(frozen=True)
class LineageTrace:
    """The piper-voices keys a lineage was traced through, child first, and their lineages.

    ``untraceable_reason`` is empty when the chain ends in a voice trained from scratch.
    """

    keys: Tuple[str, ...]
    lineages: Tuple[str, ...]
    untraceable_reason: str


def _refuse_lineage(voice_key: PiperVoiceKey, card: ModelCard, chain: Sequence[str]) -> None:
    """Refuse a voice whose own card, anywhere in its traced chain, names a refused lineage."""
    lineage_text = f"{voice_key.name} {card.lineage} {card.dataset_url}"
    for pattern, origin in _REFUSED_LINEAGES:
        if pattern.search(lineage_text):
            raise CatalogueError(
                f"{chain[0]} has a refused lineage ({origin}), traced through "
                f"{' -> '.join(chain)}: {card.lineage or voice_key.name}. Such voices are "
                "never catalogued."
            )


def _voice_index(revision: str) -> List[PiperVoiceKey]:
    """Every voice in piper-voices' own ``voices.json`` at ``revision``."""
    text = _read_text(f"{PIPER_VOICES_DOWNLOAD_URL}/{revision}/voices.json")
    try:
        index = json.loads(text)
    except ValueError as error:
        raise CatalogueError(f"piper-voices' voices.json is not valid JSON: {error}") from error
    voice_keys = []
    for key in index if isinstance(index, dict) else ():
        try:
            voice_keys.append(parse_piper_key(key))
        except CatalogueError:
            continue
    return voice_keys


def _parent_key(
    lineage: str, child_key: PiperVoiceKey, voice_keys: Sequence[PiperVoiceKey]
) -> Optional[PiperVoiceKey]:
    """The piper-voices voice a lineage says the model was fine-tuned from, or None."""
    from_match = _FROM_PHRASE.search(lineage)
    if not from_match:
        return None
    after_from = from_match.group(1)
    # The parent is named before any parenthesis or clause: "the rdh base model (...)".
    named_part = re.split(r"[(,;]", after_from, maxsplit=1)[0]
    names = {voice_key.name.lower() for voice_key in voice_keys}
    tokens = [token.lower() for token in _NAME_TOKEN.findall(named_part)]
    parent_name = next((token for token in tokens if token in names), None)
    if parent_name is None:
        return None
    quality_match = _QUALITY_WORD.search(after_from)
    locale_match = _LOCALE_WORD.search(after_from)
    wanted_quality = quality_match.group(1) if quality_match else child_key.quality
    wanted_locale = locale_match.group(1) if locale_match else child_key.locale
    candidates = [voice_key for voice_key in voice_keys if voice_key.name.lower() == parent_name]

    def preference(voice_key: PiperVoiceKey) -> Tuple[bool, bool, bool, str]:
        is_other_language = voice_key.locale.split("_")[0] != wanted_locale.split("_")[0]
        return (
            voice_key.locale != wanted_locale, is_other_language,
            voice_key.quality != wanted_quality, voice_key.key,
        )

    return min(candidates, key=preference)


def trace_lineage(voice_key: PiperVoiceKey, card: ModelCard, revision: str) -> LineageTrace:
    """Follow the "fine-tuned from" chain through piper-voices at ``revision``.

    A refused lineage anywhere refuses; the chain ends trained from scratch or is untraceable.
    """
    chain = [voice_key.key]
    lineages = [card.lineage]
    voice_keys: Optional[List[PiperVoiceKey]] = None
    current_key, current_card = voice_key, card
    for _ in range(_MAXIMUM_LINEAGE_STEPS):
        _refuse_lineage(current_key, current_card, chain)
        lineage = current_card.lineage
        if not lineage:
            reason = f"the model card of {current_key.key} states no lineage"
            return LineageTrace(tuple(chain), tuple(lineages), reason)
        if _TRAINED_FROM_SCRATCH.search(lineage):
            return LineageTrace(tuple(chain), tuple(lineages), "")
        if voice_keys is None:
            voice_keys = _voice_index(revision)
        parent_key = _parent_key(lineage, current_key, voice_keys)
        if parent_key is None:
            reason = (
                f"{current_key.key} names no piper-voices voice it was fine-tuned from "
                f"({lineage})"
            )
            return LineageTrace(tuple(chain), tuple(lineages), reason)
        if parent_key.key in chain:
            reason = f"its lineage loops back to {parent_key.key}"
            return LineageTrace(tuple(chain), tuple(lineages), reason)
        parent_url = f"{PIPER_VOICES_DOWNLOAD_URL}/{revision}/{parent_key.directory}/MODEL_CARD"
        parent_card = parse_model_card(_read_text(parent_url))
        chain.append(parent_key.key)
        lineages.append(parent_card.lineage)
        current_key, current_card = parent_key, parent_card
    reason = f"it takes more than {_MAXIMUM_LINEAGE_STEPS} fine-tuning steps"
    return LineageTrace(tuple(chain), tuple(lineages), reason)


def _check_voice(voice_key: PiperVoiceKey, card: ModelCard) -> None:
    """Refuse a card for another locale, or a voice that needs a Piper newer than the engine."""
    if card.language_code != voice_key.locale:
        raise CatalogueError(
            f"The model card is for {card.language_code}, not {voice_key.locale}."
        )
    required_version = card.required_piper_version
    is_too_new = required_version is not None and _version_numbers(
        required_version
    ) > _version_numbers(PINNED_PIPER_VERSION)
    if is_too_new:
        raise CatalogueError(
            f"{voice_key.key} requires Piper {required_version}, newer than the pinned "
            f"engine, piper-tts {PINNED_PIPER_VERSION}."
        )


def _check_review_status(review_status: str) -> None:
    if review_status == REJECTED_REVIEW_STATUS:
        raise CatalogueError(
            "--review-status rejected is refused: a rejected voice is never catalogued."
        )
    if review_status not in REVIEW_STATUSES:
        raise CatalogueError(
            f"Review status '{review_status}' must be one of {', '.join(REVIEW_STATUSES)}."
        )


def _fetch_voice_files(voice_key: PiperVoiceKey, base_url: str, directory: Path) -> _VoiceFiles:
    """Download the model and config, and record their checksums and sizes."""
    model_name = f"{voice_key.key}.onnx"
    config_name = f"{voice_key.key}.onnx.json"
    model_path = directory / model_name
    config_path = directory / config_name
    _download(f"{base_url}/{model_name}", model_path)
    _download(f"{base_url}/{config_name}", config_path)
    try:
        config = json.loads(config_path.read_bytes())
    except ValueError as error:
        raise CatalogueError(f"{config_name} is not valid JSON: {error}") from error
    if not isinstance(config, dict):
        raise CatalogueError(f"{config_name} is not a JSON object.")
    return _VoiceFiles(
        model_name=model_name,
        config_name=config_name,
        model_sha256=file_sha256(model_path),
        config_sha256=file_sha256(config_path),
        model_size_bytes=model_path.stat().st_size,
        config_size_bytes=config_path.stat().st_size,
        config=config,
    )


def _read_review(review_path: Path) -> Dict[str, Any]:
    """The voice review's ``voice_selection.json``: its offered speakers and default speaker."""
    try:
        review = json.loads(Path(review_path).read_bytes())
    except (OSError, ValueError) as error:
        raise CatalogueError(f"Cannot read the voice review {review_path}: {error}") from error
    offered = review.get("offered") if isinstance(review, dict) else None
    if not isinstance(offered, list) or not offered:
        raise CatalogueError(f"The voice review {review_path} has no 'offered' speakers.")
    return review


def _review_speakers(
    review: Dict[str, Any], speaker_id_map: Dict[str, int], is_language_default: Optional[bool]
) -> List[_Speaker]:
    """One speaker per offered entry, each checked against the model's own speaker map."""
    speakers = []
    for offered in review["offered"]:
        speaker_name = offered.get("speaker_name")
        speaker_id = offered.get("speaker_id")
        review_status = offered.get("review_status")
        if review_status == REJECTED_REVIEW_STATUS:
            raise CatalogueError(
                f"The review offers {speaker_name} as rejected; a rejected voice is never "
                "catalogued."
            )
        _check_review_status(review_status)
        if speaker_id_map.get(speaker_name) != speaker_id or isinstance(speaker_id, bool):
            raise CatalogueError(
                f"The review names speaker {speaker_name} as {speaker_id}, but the model's "
                f"speaker map says {speaker_id_map.get(speaker_name)}."
            )
        is_default_speaker = speaker_name == review.get("default_speaker_name")
        speaker_is_language_default = None
        if is_language_default is not None:
            speaker_is_language_default = is_language_default and is_default_speaker
        speakers.append(
            _Speaker(
                speaker_id=speaker_id,
                speaker_name=speaker_name,
                review_status=review_status,
                is_shown_by_default=offered.get("is_shown_by_default") is True,
                is_language_default=speaker_is_language_default,
            )
        )
    return speakers


def _speakers(
    config: Dict[str, Any],
    speaker_ids: Sequence[int],
    review: Optional[Dict[str, Any]],
    review_status: Optional[str],
    is_shown_by_default: Optional[bool],
    is_language_default: Optional[bool],
) -> List[_Speaker]:
    """The speakers to catalogue: the only one of a single-speaker model, else those named."""
    speaker_id_map = config.get("speaker_id_map") or {}
    is_multi_speaker = int(config.get("num_speakers") or 1) > 1
    if not is_multi_speaker:
        if speaker_ids or review:
            raise CatalogueError("--speaker-id and --from-review need a multi-speaker model.")
        return [_Speaker(None, None, review_status, is_shown_by_default, is_language_default)]
    if review:
        return _review_speakers(review, speaker_id_map, is_language_default)
    if not speaker_ids:
        raise CatalogueError(
            "This model has several speakers; name each with --speaker-id, or pass "
            "--from-review."
        )
    if is_language_default and len(speaker_ids) > 1:
        raise CatalogueError("--language-default names one voice; pass one --speaker-id with it.")
    name_by_speaker_id = {speaker_id: name for name, speaker_id in speaker_id_map.items()}
    speakers = []
    for speaker_id in speaker_ids:
        if speaker_id not in name_by_speaker_id:
            raise CatalogueError(f"The model has no speaker {speaker_id}.")
        speakers.append(
            _Speaker(
                speaker_id, name_by_speaker_id[speaker_id], review_status,
                is_shown_by_default, is_language_default,
            )
        )
    return speakers


def _display_name(
    title: str, speaker: _Speaker, language_label: str, gender: Optional[str],
    quality: Optional[str],
) -> str:
    """``Cori (high) - UK English, female``; the quality only when the voice ships in several."""
    speaker_text = f" {speaker.speaker_name}" if speaker.speaker_name else ""
    quality_text = f" ({quality})" if quality else ""
    gender_text = f", {gender}" if gender in ("female", "male") else ""
    return f"{title}{speaker_text}{quality_text} - {language_label}{gender_text}"


def _model_family(model_file_name: Any) -> Optional[Tuple[str, str, str]]:
    """The locale, voice name and quality of a ``<locale>-<name>-<quality>.onnx`` model, or None."""
    stem = str(model_file_name or "")
    if not stem.endswith(".onnx"):
        return None
    match = _PIPER_KEY.fullmatch(stem[: -len(".onnx")])
    return match.groups() if match else None


def _add_quality_to_name(entry: Dict[str, Any], quality: str) -> None:
    """Rename an earlier entry, and its credit, once its voice ships in a second quality."""
    name = str(entry.get("name", ""))
    quality_text = f"({quality})"
    is_renamable = " - " in name and quality_text not in name
    if not is_renamable:
        return
    renamed = name.replace(" - ", f" {quality_text} - ", 1)
    credit = str(entry.get("credit", ""))
    if credit.startswith(f"{name}:"):
        entry["credit"] = renamed + credit[len(name):]
    entry["name"] = renamed


def _credit(
    display_name: str, voice_key: PiperVoiceKey, license_name: str, card: ModelCard,
    dataset_credit: Optional[str], lineages: Sequence[str],
) -> str:
    """The credit line: the voice, its dataset and license, and credits its lineage carries."""
    attribution = _split_license(card.license_text)[1]
    dataset_parts = [part for part in (dataset_credit or attribution, card.dataset_url) if part]
    dataset_text = ", ".join(dataset_parts)
    sentences = [
        f"{display_name}: Piper voice {voice_key.key} from rhasspy/piper-voices, used unmodified."
    ]
    if dataset_text:
        sentences.append(f"Dataset: {dataset_text}; license {license_name}.")
    else:
        sentences.append(f"License: {license_name}.")
    for pattern, inherited_credit in _INHERITED_CREDITS:
        if any(pattern.search(lineage) for lineage in lineages):
            sentences.append(inherited_credit)
    return " ".join(sentences)


def _entry_id(voice_key: PiperVoiceKey, voice_id: Optional[str], speaker: _Speaker) -> str:
    """The key in lower case (or ``--id``), plus the speaker's name for a multi-speaker model."""
    base_id = voice_id or voice_key.base_id
    if not speaker.speaker_name:
        return base_id
    speaker_suffix = re.sub(r"[^a-z0-9]+", "_", speaker.speaker_name.lower()).strip("_")
    return f"{base_id}_{speaker_suffix}"


def _resolved_speaker(speaker: _Speaker, existing: Optional[Dict[str, Any]]) -> _Speaker:
    """Fill each flag not given from the re-pinned entry, else unverified, shown, no default."""
    existing = existing or {}
    review_status = speaker.review_status
    if review_status is None:
        review_status = existing.get("review_status") or "unverified"
    is_shown_by_default = speaker.is_shown_by_default
    if is_shown_by_default is None:
        is_shown_by_default = existing.get("is_shown_by_default") is not False
    is_language_default = speaker.is_language_default
    if is_language_default is None:
        is_language_default = existing.get("is_language_default") is True
    return _Speaker(
        speaker.speaker_id, speaker.speaker_name, review_status, is_shown_by_default,
        is_language_default,
    )


def _entry(
    voice_key: PiperVoiceKey, revision: str, base_url: str, card: ModelCard, files: _VoiceFiles,
    speaker: _Speaker, *, entry_id: str, license_name: str, is_held: bool, title: str,
    gender: Optional[str], dataset_credit: Optional[str], notes: str, lineages: Sequence[str],
    is_quality_named: bool,
) -> Dict[str, Any]:
    """One catalogue entry, its keys in the order the bundled catalogue uses."""
    language_label = LANGUAGE_LABELS.get(
        voice_key.locale, card.language_description or voice_key.locale
    )
    quality = voice_key.quality if is_quality_named else None
    display_name = _display_name(title, speaker, language_label, gender, quality)
    entry: Dict[str, Any] = {
        "id": entry_id,
        "name": display_name,
        "language": voice_key.locale,
        "gender": gender or "unspecified",
        "quality": voice_key.quality,
    }
    if speaker.speaker_id is not None:
        entry["speaker_id"] = speaker.speaker_id
    entry.update({
        "review_status": speaker.review_status,
        "is_shown_by_default": speaker.is_shown_by_default,
        "is_language_default": speaker.is_language_default,
        "license": license_name,
        "license_url": card.dataset_url,
        "credit": _credit(display_name, voice_key, license_name, card, dataset_credit, lineages),
        "lineage": card.lineage,
    })
    if is_held:
        entry["license_review_required"] = True
    entry.update({
        "model": files.model_name,
        "config": files.config_name,
        "model_url": f"{base_url}/{files.model_name}",
        "config_url": f"{base_url}/{files.config_name}",
        "model_sha256": files.model_sha256,
        "config_sha256": files.config_sha256,
        "model_size_bytes": files.model_size_bytes,
        "config_size_bytes": files.config_size_bytes,
    })
    if notes:
        entry["notes"] = notes
    return entry


def _check_file_collisions(
    kept_entries: List[Dict[str, Any]], new_entries: List[Dict[str, Any]]
) -> None:
    """Refuse a new entry whose file another entry pins to a different checksum."""
    pinned_files = {}
    for entry in kept_entries:
        pinned_files[entry.get("model")] = (entry["id"], entry.get("model_sha256"))
        pinned_files[entry.get("config")] = (entry["id"], entry.get("config_sha256"))
    for entry in new_entries:
        for file_key, sha256_key in (("model", "model_sha256"), ("config", "config_sha256")):
            other_id, other_sha256 = pinned_files.get(entry[file_key], (None, None))
            is_conflict = other_id is not None and other_sha256 != entry[sha256_key]
            if is_conflict:
                raise CatalogueError(
                    f"{entry[file_key]} is already catalogued as {other_id} with another "
                    f"checksum. Re-pin that entry with --id {other_id}, or remove it first."
                )


def _merged_voices(
    voices: List[Dict[str, Any]], new_entries: List[Dict[str, Any]],
    replaced_model: Optional[str],
) -> List[Dict[str, Any]]:
    """The catalogue's voices with ``new_entries`` in place; ``replaced_model``'s old entries go."""
    new_by_id = {entry["id"]: entry for entry in new_entries}
    merged: List[Dict[str, Any]] = []
    insert_index = None
    for entry in voices:
        is_replaced_model = replaced_model is not None and entry.get("model") == replaced_model
        if is_replaced_model:
            insert_index = len(merged) if insert_index is None else insert_index
            continue
        if entry.get("id") in new_by_id:
            merged.append(new_by_id.pop(entry["id"]))
            continue
        merged.append(entry)
    remaining = [entry for entry in new_entries if entry["id"] in new_by_id]
    if insert_index is None:
        same_model_indexes = [
            index for index, entry in enumerate(merged)
            if entry.get("model") == new_entries[0]["model"]
        ]
        insert_index = same_model_indexes[-1] + 1 if same_model_indexes else len(merged)
    merged[insert_index:insert_index] = remaining
    new_defaults = {
        normalize_language(entry["language"])
        for entry in new_entries
        if entry["is_language_default"]
    }
    new_ids = {entry["id"] for entry in new_entries}
    for entry in merged:
        is_other_entry = entry["id"] not in new_ids
        is_replaced_default = entry.get("is_language_default") is True and (
            normalize_language(entry.get("language", "")) in new_defaults
        )
        if is_other_entry and is_replaced_default:
            entry["is_language_default"] = False
    return merged


def _write_catalogue(catalogue_path: Path, content: Dict[str, Any]) -> None:
    """Replace ``catalogue_path`` atomically with ``content``, LF line endings."""
    text = json.dumps(content, indent=2) + "\n"
    file_descriptor, temporary_name = tempfile.mkstemp(
        dir=str(catalogue_path.parent), prefix=".voices-", suffix=".json"
    )
    try:
        with open(file_descriptor, "wb") as handle:
            handle.write(text.encode("utf-8"))
        os.replace(temporary_name, catalogue_path)
    except BaseException:
        Path(temporary_name).unlink(missing_ok=True)
        raise


def _check_language_defaults(
    merged: List[Dict[str, Any]], affected_languages: Iterable[str]
) -> None:
    """Refuse a write that leaves a language it touches with no language default, or several."""
    for language in sorted(affected_languages):
        default_ids = [
            entry.get("id") for entry in merged
            if normalize_language(entry.get("language", "")) == language
            and entry.get("is_language_default") is True
        ]
        if len(default_ids) != 1:
            raise CatalogueError(
                f"This would leave {language} with {len(default_ids)} language defaults; a "
                "language needs exactly one language default. Pass --language-default for the "
                "voice that should be its default."
            )


def _summary(
    voice_key: PiperVoiceKey, revision: str, card: ModelCard, files: _VoiceFiles,
    license_name: str, is_held: bool, entries: List[Dict[str, Any]], catalogue_path: Path,
    trace: LineageTrace,
) -> str:
    """The text to paste into the pull request."""
    held_text = " (held for license review)" if is_held else ""
    if trace.untraceable_reason:
        trace_text = f"cannot be traced: {trace.untraceable_reason}"
    else:
        trace_text = f"{' -> '.join(trace.keys)} (trained from scratch)"
    lines = [
        f"catalogue-add {voice_key.key} at rhasspy/piper-voices {revision}",
        f"  license   {license_name}{held_text}",
        f"  lineage   {card.lineage or '(not stated)'}",
        f"  traced    {trace_text}",
        f"  requires  Piper {card.required_piper_version or '(not stated)'}; "
        f"the engine is piper-tts {PINNED_PIPER_VERSION}",
        f"  model     {files.model_name}  {files.model_size_bytes} bytes  "
        f"sha256 {files.model_sha256}",
        f"  config    {files.config_name}  {files.config_size_bytes} bytes  "
        f"sha256 {files.config_sha256}",
        f"  written   {len(entries)} entr{'y' if len(entries) == 1 else 'ies'} to {catalogue_path}",
    ]
    for entry in entries:
        speaker_text = f"speaker {entry['speaker_id']}  " if "speaker_id" in entry else ""
        shown_text = "shown" if entry["is_shown_by_default"] else "hidden"
        default_text = "  language default" if entry["is_language_default"] else ""
        lines.append(
            f"    {entry['id']}  {speaker_text}{entry['review_status']}  {shown_text}"
            f"{default_text}"
        )
    return "\n".join(lines)


def add_voice(
    key: str,
    revision: str,
    catalogue_path: Optional[Path] = None,
    *,
    speaker_ids: Sequence[int] = (),
    review_status: Optional[str] = None,
    is_shown_by_default: Optional[bool] = None,
    is_language_default: Optional[bool] = None,
    is_license_review_required: bool = False,
    review_path: Optional[Path] = None,
    voice_id: Optional[str] = None,
    name: Optional[str] = None,
    gender: Optional[str] = None,
    dataset_credit: Optional[str] = None,
    notes: Optional[str] = None,
    lineage_cleared: Optional[str] = None,
    download_dir: Optional[Path] = None,
) -> CatalogueAddition:
    """Vet ``key`` at ``revision``'s license and lineage and write its entries into the catalogue.

    A flag left as None comes from the entry being re-pinned, else unverified, shown, no default.
    """
    catalogue_path = Path(catalogue_path) if catalogue_path else source_tree_catalogue_path()
    if review_status is not None:
        _check_review_status(review_status)
    if not _FULL_COMMIT.fullmatch(revision):
        raise CatalogueError(
            f"Revision '{revision}' must be a full 40-character commit of rhasspy/piper-voices, "
            "so the files it names can never change."
        )
    voice_key = parse_piper_key(key)
    base_url = f"{PIPER_VOICES_DOWNLOAD_URL}/{revision}/{voice_key.directory}"
    card = parse_model_card(_read_text(f"{base_url}/MODEL_CARD"))
    _check_voice(voice_key, card)
    trace = trace_lineage(voice_key, card, revision)
    license_name, is_held = _vetted_license(card, is_license_review_required)
    note_parts = [notes] if notes else []
    if trace.untraceable_reason and lineage_cleared:
        note_parts.append(f"Lineage reviewed by hand: {lineage_cleared}")
    elif trace.untraceable_reason:
        # Fail closed: an origin nobody can trace is held until a person clears it.
        is_held = True
        note_parts.append(
            f"HELD: the lineage cannot be traced, because {trace.untraceable_reason}. Clear it "
            "with catalogue-add --lineage-cleared once someone has reviewed it."
        )
    title = name or voice_key.name.replace("_", " ").title()
    if license_name == JENNY_DIOCO_LICENSE:
        title = name or JENNY_DIOCO_NAME
        if JENNY_DIOCO_NAME not in title:
            raise CatalogueError(
                f"The {JENNY_DIOCO_LICENSE} requires the voice to be listed as "
                f"'{JENNY_DIOCO_NAME}'; --name '{title}' does not say so."
            )
    review = _read_review(review_path) if review_path else None

    with contextlib.ExitStack() as stack:
        if download_dir:
            directory = Path(download_dir)
            directory.mkdir(parents=True, exist_ok=True)
        else:
            directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        files = _fetch_voice_files(voice_key, base_url, directory)

    content = json.loads(catalogue_path.read_bytes())
    voices = content.get("voices", [])
    existing_by_id = {entry.get("id"): entry for entry in voices}
    replaced_model = files.model_name if review else None
    speakers = _speakers(
        files.config, speaker_ids, review, review_status, is_shown_by_default,
        is_language_default,
    )
    speakers_by_id = {
        _entry_id(voice_key, voice_id, speaker): speaker for speaker in speakers
    }
    kept_entries = [
        entry for entry in voices
        if entry.get("id") not in speakers_by_id and entry.get("model") != replaced_model
    ]
    # A voice shipped in several qualities says which one it is in its name.
    family = (voice_key.locale, voice_key.name)
    family_qualities = {voice_key.quality}
    for entry in kept_entries:
        entry_family = _model_family(entry.get("model"))
        if entry_family and entry_family[:2] == family:
            family_qualities.add(entry_family[2])
    is_quality_named = len(family_qualities) > 1
    entries = []
    for entry_id, speaker in speakers_by_id.items():
        resolved = _resolved_speaker(speaker, existing_by_id.get(entry_id))
        is_hidden_default = resolved.is_language_default and not resolved.is_shown_by_default
        if is_hidden_default:
            raise CatalogueError(
                f"Language default {entry_id} must be shown by default; add --shown-by-default."
            )
        entries.append(_entry(
            voice_key, revision, base_url, card, files, resolved, entry_id=entry_id,
            license_name=license_name, is_held=is_held, title=title, gender=gender,
            dataset_credit=dataset_credit, notes=" ".join(note_parts), lineages=trace.lineages,
            is_quality_named=is_quality_named,
        ))

    _check_file_collisions(kept_entries, entries)
    merged = _merged_voices(voices, entries, replaced_model)
    if is_quality_named:
        for entry in kept_entries:
            entry_family = _model_family(entry.get("model"))
            if entry_family and entry_family[:2] == family:
                _add_quality_to_name(entry, entry_family[2])
    affected_languages = {normalize_language(entry["language"]) for entry in entries} | {
        normalize_language(entry.get("language", ""))
        for entry in voices if replaced_model and entry.get("model") == replaced_model
    }
    _check_language_defaults(merged, affected_languages)
    content["voices"] = merged
    _write_catalogue(catalogue_path, content)
    summary = _summary(
        voice_key, revision, card, files, license_name, is_held, entries, catalogue_path, trace
    )
    return CatalogueAddition(entries=entries, summary=summary)
