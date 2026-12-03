"""Voice-profile registry: the bundled catalogue, an optional overlay, and models found on disk.

Voice ids are a durable contract (PlantStar stores them), so a released id is never renamed.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Tuple

from .errors import SysconTTSError
from .hashing import cached_file_sha256

if TYPE_CHECKING:  # config imports this module, so only for annotations
    from .config import Settings

logger = logging.getLogger(__name__)

#: Locale spellings that should collapse onto one voice language. The Spanish
#: and Chinese entries are product decisions, not linguistics: PlantStar offers
#: Mexican Spanish and both Chinese scripts, while Piper publishes one Mandarin
#: voice set (``zh_CN``) that serves Simplified and Traditional sites alike --
#: the spoken language is the same, only the written script differs.
_LANGUAGE_ALIASES = {
    "en": "en_US",
    "es": "es_MX",
    "fr": "fr_FR",
    "de": "de_DE",
    "zh": "zh_CN",
    "zh_hans": "zh_CN",
    "zh_hant": "zh_CN",
    "zh_tw": "zh_CN",
    "zh_hk": "zh_CN",
    "zh_sg": "zh_CN",
    "cmn": "zh_CN",
}

#: Piper's quality tiers, largest first.
QUALITY_ORDER = ("high", "medium", "low", "x_low")

#: The one custom license the catalogue accepts: the Jenny dataset's, which
#: requires the voice to be named "Jenny (Dioco)" where it is listed.
JENNY_DIOCO_LICENSE = "Jenny (Dioco) licence"

#: Upstream license strings that clear a voice for use in a product we sell,
#: in the form :func:`license_key` produces. ``site supplied`` covers voices
#: discovered on disk: whoever put the file there made that call, and
#: second-guessing it would only produce warnings nobody can act on. Model
#: cards spell these many ways (``CC-BY 4.0``, ``CC BY-4.0``, a license URL),
#: which is why they are compared normalized rather than verbatim.
PERMISSIVE_LICENSES = frozenset(
    {
        "public domain",
        "cc0",
        "cc0 1.0",
        "creativecommons.org/publicdomain/zero/1.0",
        "unlicense",
        "the unlicense",
        "unlicense.org",
        "apache 2.0",
        "apache license 2.0",
        "jenny (dioco) licence",
        "site supplied",
    }
)

#: CC BY and CC BY-SA of any version, as words or as a license URL (a national port included).
#: NC and ND never match, so they stay held.
_ALLOWED_LICENSE_PATTERNS = (
    re.compile(r"cc by( sa)? \d(\.\d)?"),
    re.compile(r"creativecommons\.org/licenses/by(-sa)?/\d\.\d(/[a-z]{2})?"),
    re.compile(r"apache\.org/licenses/license-2\.0"),
)


def license_key(text: str) -> str:
    """Normalize a license string for comparison with :data:`PERMISSIVE_LICENSES`.

    Lower-cases, drops a URL's scheme, ``www.`` and trailing slash, and treats
    ``-`` and ``_`` as spaces: ``"CC-BY 4.0"``, ``"cc_by_4.0"`` and
    ``"CC BY 4.0"`` all become ``"cc by 4.0"``.
    """
    key = str(text or "").strip().lower()
    key = re.sub(r"^https?://", "", key)
    key = re.sub(r"^www\.", "", key).rstrip("/")
    if "/" not in key:  # leave URL paths alone; they use '-' meaningfully
        key = re.sub(r"[-_\s]+", " ", key)
    return key


def is_license_allowed(text: str) -> bool:
    """True for a license on the allow-list, which clears a voice for a product we sell."""
    key = license_key(text)
    is_listed = key in PERMISSIVE_LICENSES
    return is_listed or any(pattern.fullmatch(key) for pattern in _ALLOWED_LICENSE_PATTERNS)


def _is_script(subtag: str) -> bool:
    """BCP-47 script subtags are exactly four letters (``Latn``, ``Hant``)."""
    return len(subtag) == 4 and subtag.isalpha()


def _locale_parts(code: Any) -> List[str]:
    """Lower-cased subtags of a locale, minus POSIX codeset and modifier.

    ``"en_US.UTF-8"`` and ``"es_MX@euro"`` lose ``.UTF-8`` and ``@euro``.
    """
    text = str(code or "").strip().split("@", 1)[0].split(".", 1)[0]
    return [part for part in text.lower().replace("-", "_").split("_") if part]


def _has_region(code: Any) -> bool:
    """True when a locale names a region (``es-ES``, ``sr-Latn-RS``), not just a language."""
    parts = _locale_parts(code)
    if len(parts) >= 2 and _is_script(parts[1]):
        parts = parts[:1] + parts[2:]
    # BCP-47 shapes, so a file stem like "plant_voice" is not read as one.
    return (
        len(parts) >= 2
        and 2 <= len(parts[0]) <= 3 and parts[0].isalpha()
        and (
            (len(parts[1]) == 2 and parts[1].isalpha())
            or (len(parts[1]) == 3 and parts[1].isdigit())
        )
    )


class VoiceError(SysconTTSError):
    """Base class for voice-related errors."""


class UnknownVoiceError(VoiceError):
    """Requested a voice id that is not in the manifest."""


class VoiceNotInstalledError(VoiceError):
    """Voice is in the manifest but its model files are not on disk."""


class VoiceUnavailableError(VoiceError):
    """Voice is installed but cannot be spoken on this host; the message says why."""


#: Review states a catalogued voice may carry. A rejected voice is never
#: catalogued, so "rejected" is refused when the manifest is read.
REVIEW_STATUSES = ("approved", "unverified")

#: Directory under the data directory holding Piper's g2pW model for Chinese.
G2PW_DIRECTORY_NAME = "g2pW"

#: Hugging Face home under the data directory, and the tokenizer's cache tree in it.
HUGGINGFACE_DIRECTORY_NAME = "huggingface"
TOKENIZER_DIRECTORY_NAME = f"{HUGGINGFACE_DIRECTORY_NAME}/hub/models--bert-base-chinese"

#: Every file under these data-directory trees must be recorded in the catalogue.
CHINESE_SUPPORT_DIRECTORIES = (G2PW_DIRECTORY_NAME, TOKENIZER_DIRECTORY_NAME)


def normalize_language(code: str) -> str:
    """Canonicalize a locale into the catalogue's spelling.

    ``"en-us"``, ``"en_US"`` and ``"en"`` all become ``"en_US"``; ``"zh-hans"``
    and ``"zh-Hant-TW"`` both become ``"zh_CN"``. A script subtag is dropped
    unless an alias gives it meaning (``sr-Latn-RS`` -> ``sr_RS``), and so are
    a POSIX codeset and modifier (``en_US.UTF-8``, ``es_MX@euro``).
    Unrecognized codes are returned in ``lang_REGION`` form rather than
    rejected, so a site can add a voice for a language this package has never
    heard of.
    """
    parts = _locale_parts(code)
    if not parts:
        # Empty, or separators only ("-", "_"): there is no language in it.
        return ""

    key = "_".join(parts)
    if key in _LANGUAGE_ALIASES:
        return _LANGUAGE_ALIASES[key]

    language, rest = parts[0], parts[1:]
    if rest and _is_script(rest[0]):
        scripted = f"{language}_{rest[0]}"
        if scripted in _LANGUAGE_ALIASES:
            return _LANGUAGE_ALIASES[scripted]
        rest = rest[1:]

    if not rest:
        return _LANGUAGE_ALIASES.get(language, language)
    region = rest[0]
    return _LANGUAGE_ALIASES.get(f"{language}_{region}", f"{language}_{region.upper()}")


def primary_language(code: str) -> str:
    """The language part of a locale: ``"es_MX"`` -> ``"es"``."""
    return normalize_language(code).split("_")[0]


def quality_from_model_name(model: str) -> str:
    """Read Piper's quality tier out of a model file name.

    ``en_US-amy-medium.onnx`` -> ``medium``. Returns ``"unknown"`` for files
    that do not follow the convention, which is only cosmetic.
    """
    stem = Path(model).name
    for suffix in (".onnx.json", ".onnx"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    tail = stem.rsplit("-", 1)[-1] if "-" in stem else ""
    return tail if tail in QUALITY_ORDER else "unknown"


@dataclass(frozen=True)
class VoiceProfile:
    id: str
    name: str
    language: str          # BCP-47-ish locale, e.g. "en_US"
    gender: str
    model: str             # filename of the .onnx model
    config: str            # filename of the .onnx.json config
    model_url: str = ""    # download source (used by `syscon-tts download-voices`)
    config_url: str = ""
    # Expected SHA-256 of each downloaded file. Empty means "not pinned",
    # which is the case for voices discovered on disk.
    model_sha256: str = ""
    config_sha256: str = ""
    quality: str = "unknown"  # x_low | low | medium | high | unknown
    # What the upstream model card states. Piper's catalogue mixes public
    # domain voices with non-commercial ones, and PlantStar ships to paying
    # customers, so this is tracked per voice rather than assumed.
    license: str = "unknown"
    license_url: str = ""
    notes: str = ""
    # Model provenance, when it matters to licensing. ``license`` records the
    # *dataset* terms, but a Piper voice is often fine-tuned from another
    # checkpoint, and that base can carry its own restriction a permissive
    # dataset license does not clear (e.g. a voice fine-tuned from the
    # research-only en_US-lessac). Recorded here so a reviewer can see why a
    # voice is flagged.
    lineage: str = ""
    # Override for :attr:`requires_license_review`. ``None`` means "decide from
    # the dataset license" (the default). ``True`` forces review even though
    # the dataset license is permissive -- the lever for a lineage concern like
    # the one above. ``False`` records that a reviewer has cleared it.
    license_review_required: Optional[bool] = None
    # "manifest" for catalogued voices, "disk" for ones found in the voices
    # directory. Discovered voices have no download URL -- whoever put the file
    # there is responsible for it surviving a rebuild.
    source: str = "manifest"
    # Speaker within a multi-speaker model (libritts-high has 904). None for a
    # single-speaker model. Several entries may share one model file.
    speaker_id: Optional[int] = None
    # "approved" (recommended) or "unverified" ("Not yet reviewed").
    review_status: str = "unverified"
    # Listed for a site without being turned on.
    is_shown_by_default: bool = True
    # Spoken for its language when the site has not chosen a voice.
    is_language_default: bool = False
    # Download sizes, for the free-space check. None when not recorded.
    model_size_bytes: Optional[int] = None
    config_size_bytes: Optional[int] = None
    # Attribution line for the licenses page: the dataset, its license, and any
    # credit inherited from the base model the voice was fine-tuned from.
    credit: str = ""

    @property
    def requires_license_review(self) -> bool:
        """True when this voice must not ship to a customer unreviewed.

        An explicit ``license_review_required`` in the manifest wins, so a
        voice whose *dataset* is permissive but whose model lineage is not can
        still be held back (and, once cleared, released by flipping that one
        field). Absent the override, the dataset license decides.
        """
        if self.license_review_required is not None:
            return self.license_review_required
        return not is_license_allowed(self.license)

    def to_public_dict(self, installed: bool) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "language": self.language,
            "gender": self.gender,
            "quality": self.quality,
            "license": self.license,
            "requires_license_review": self.requires_license_review,
            "source": self.source,
            "installed": installed,
        }


_SHA256 = re.compile(r"[0-9a-f]{64}")


def _required(entry: dict, key: str) -> str:
    value = entry.get(key)
    if not isinstance(value, str) or not value.strip():
        raise VoiceError(
            f"Voice manifest entry needs a non-empty string {key!r}: {entry!r}"
        )
    return value


def _optional(entry: dict, key: str, default: str = "") -> str:
    """A string field; JSON ``null`` means "not given"."""
    value = entry.get(key)
    if value is None:
        return default
    if not isinstance(value, str):
        raise VoiceError(f"Voice manifest field {key!r} must be a string: {entry!r}")
    return value


def _file_name(entry: dict, key: str) -> str:
    """A model/config name: one plain file name inside the voices directory.

    ``download-voices`` runs as root and writes to ``voices_dir / name``, so
    ``../x`` or an absolute path would let a manifest write anywhere.
    """
    name = _required(entry, key)
    if (
        name in (".", "..")
        or PurePosixPath(name).name != name
        or PureWindowsPath(name).name != name
    ):
        raise VoiceError(
            f"Voice manifest field {key!r} must be a plain file name, not a "
            f"path: {name!r}"
        )
    return name


def _optional_bool(entry: dict, key: str) -> Optional[bool]:
    """A tri-state flag: JSON ``true``/``false``, or ``null``/absent for "unset"."""
    value = entry.get(key)
    if value is None:
        return None
    if not isinstance(value, bool):
        raise VoiceError(
            f"Voice manifest field {key!r} must be true or false: {entry!r}"
        )
    return value


def _sha256(entry: dict, key: str) -> str:
    value = _optional(entry, key).strip().lower()
    if value and not _SHA256.fullmatch(value):
        raise VoiceError(
            f"Voice manifest field {key!r} is not a SHA-256 hex digest: {value!r}"
        )
    return value


def _speaker_id(entry: dict) -> Optional[int]:
    """An optional speaker index: a JSON integer of 0 or more."""
    value = entry.get("speaker_id")
    if value is None:
        return None
    is_integer = isinstance(value, int) and not isinstance(value, bool)
    if not is_integer or value < 0:
        raise VoiceError(
            f"Voice manifest field 'speaker_id' must be an integer of 0 or more: {entry!r}"
        )
    return value


def _size_in_bytes(entry: dict, key: str) -> Optional[int]:
    """An optional file size: a JSON integer of 0 or more."""
    value = entry.get(key)
    if value is None:
        return None
    is_integer = isinstance(value, int) and not isinstance(value, bool)
    if not is_integer or value < 0:
        raise VoiceError(
            f"Voice manifest field {key!r} must be an integer of 0 or more: {entry!r}"
        )
    return value


def _review_status(entry: dict) -> str:
    value = _optional(entry, "review_status", "unverified")
    if value not in REVIEW_STATUSES:
        raise VoiceError(
            f"Voice manifest field 'review_status' must be one of "
            f"{', '.join(REVIEW_STATUSES)} (a rejected voice is never catalogued): {entry!r}"
        )
    return value


def _flag(entry: dict, key: str, default: bool) -> bool:
    """A JSON true/false that defaults when absent or null."""
    value = _optional_bool(entry, key)
    if value is None:
        return default
    return value


def _profile_from_entry(entry: Any) -> VoiceProfile:
    if not isinstance(entry, dict):
        raise VoiceError(f"Voice manifest entry is not a JSON object: {entry!r}")
    model = _file_name(entry, "model")
    return VoiceProfile(
        id=_required(entry, "id"),
        name=_required(entry, "name"),
        language=normalize_language(_required(entry, "language")),
        gender=_optional(entry, "gender", "unspecified"),
        model=model,
        config=_file_name(entry, "config"),
        model_url=_optional(entry, "model_url"),
        config_url=_optional(entry, "config_url"),
        model_sha256=_sha256(entry, "model_sha256"),
        config_sha256=_sha256(entry, "config_sha256"),
        quality=_optional(entry, "quality") or quality_from_model_name(model),
        license=_optional(entry, "license", "unknown"),
        license_url=_optional(entry, "license_url"),
        notes=_optional(entry, "notes"),
        lineage=_optional(entry, "lineage"),
        license_review_required=_optional_bool(entry, "license_review_required"),
        speaker_id=_speaker_id(entry),
        review_status=_review_status(entry),
        is_shown_by_default=_flag(entry, "is_shown_by_default", True),
        is_language_default=_flag(entry, "is_language_default", False),
        model_size_bytes=_size_in_bytes(entry, "model_size_bytes"),
        config_size_bytes=_size_in_bytes(entry, "config_size_bytes"),
        credit=_optional(entry, "credit"),
    )


def _read_json(path: Path) -> Any:
    """Parse a JSON file in UTF-8 (with or without a BOM), UTF-16 or UTF-32.

    ``json.loads`` on bytes detects the encoding itself; reading as UTF-8 text
    first would reject a BOM, which Windows editors like to add.
    """
    return json.loads(Path(path).read_bytes())


@dataclass(frozen=True)
class ChineseSupport:
    """Recorded SHA-256 of each g2pW and tokenizer file Chinese voices read.

    Paths are relative to the data directory, with forward slashes.
    """

    file_sha256s: Dict[str, str]


def _relative_data_path(path_string: Any) -> str:
    """A path inside the data directory: relative, with no ``..`` component."""
    is_inside = False
    if isinstance(path_string, str) and path_string:
        posix_path = PurePosixPath(path_string)
        is_relative = not posix_path.is_absolute() and not PureWindowsPath(path_string).drive
        has_no_parent_step = ".." not in posix_path.parts
        has_no_backslash = "\\" not in path_string
        is_plain = has_no_parent_step and has_no_backslash
        is_inside = is_relative and is_plain
    if not is_inside:
        raise VoiceError(
            f"Chinese support file {path_string!r} must be a relative path inside "
            "the data directory."
        )
    return path_string


def _chinese_support(data: dict, manifest_path: Path) -> Optional[ChineseSupport]:
    """The manifest's ``chinese_support`` block, if it has one."""
    block = data.get("chinese_support")
    if block is None:
        return None
    file_sha256s = block.get("file_sha256s") if isinstance(block, dict) else None
    if not isinstance(file_sha256s, dict):
        raise VoiceError(
            f"Voice manifest {manifest_path}: 'chinese_support' needs a "
            "'file_sha256s' object."
        )
    checked: Dict[str, str] = {}
    for path_string, digest in file_sha256s.items():
        entry = {"sha256": digest}
        checked[_relative_data_path(path_string)] = _sha256(entry, "sha256")
    return ChineseSupport(file_sha256s=checked)


def chinese_support_problem(
    chinese_support: Optional[ChineseSupport], data_dir: Path
) -> Optional[str]:
    """Why Chinese voices cannot be built from ``data_dir``, or None when they can.

    Every file in the g2pW and tokenizer trees must be recorded, present and matching.
    """
    if chinese_support is None or not chinese_support.file_sha256s:
        return (
            "Chinese support file checksums are not recorded in the voice catalogue, "
            "so the g2pW model cannot be verified."
        )
    data_dir = Path(data_dir)
    for directory_name in CHINESE_SUPPORT_DIRECTORIES:
        directory = data_dir / directory_name
        if not directory.is_dir():
            return f"Chinese support is not installed: {directory} is missing."
        for path in sorted(directory.rglob("*")):
            relative_path = path.relative_to(data_dir).as_posix()
            is_unrecorded = path.is_file() and relative_path not in chinese_support.file_sha256s
            if is_unrecorded:
                return (
                    f"Chinese support file {relative_path} is not in the voice catalogue; "
                    f"{directory_name} has been changed."
                )
    for relative_path, expected in chinese_support.file_sha256s.items():
        path = data_dir / relative_path
        if not path.is_file():
            return f"Chinese support file {relative_path} is missing from {data_dir}."
        try:
            actual = cached_file_sha256(path)
        except OSError as error:
            return f"Chinese support file {relative_path} cannot be read: {error}."
        if actual != expected:
            return (
                f"Chinese support file {relative_path} does not match its catalogue "
                "checksum; it has been changed or replaced."
            )
    return None


def _read_manifest(
    manifest_path: Path,
) -> Tuple[List[VoiceProfile], Optional[ChineseSupport]]:
    """Profiles and Chinese support of one manifest. Any problem is a :class:`VoiceError`."""
    manifest_path = Path(manifest_path)
    if not manifest_path.exists():
        raise VoiceError(f"Voice manifest not found: {manifest_path}")
    try:
        data = _read_json(manifest_path)
    except OSError as exc:  # a directory, unreadable, ...
        raise VoiceError(f"Cannot read voice manifest {manifest_path}: {exc}") from exc
    except ValueError as exc:  # bad JSON or undecodable bytes
        raise VoiceError(f"Voice manifest {manifest_path} is not valid JSON: {exc}") from exc
    voices = data.get("voices", []) if isinstance(data, dict) else None
    if not isinstance(voices, list):
        raise VoiceError(
            f"Voice manifest {manifest_path} must be a JSON object with a "
            "'voices' list."
        )

    profiles: List[VoiceProfile] = []
    seen = set()
    for entry in voices:
        profile = _profile_from_entry(entry)
        if profile.id in seen:
            # Last-wins would make whichever entry happens to be lower the
            # real one, silently. Replacing an id is what an overlay is for.
            raise VoiceError(
                f"Voice manifest {manifest_path} lists id {profile.id!r} twice."
            )
        seen.add(profile.id)
        profiles.append(profile)
    return profiles, _chinese_support(data, manifest_path)


def _discover_profiles(voices_dir: Path, claimed: Iterable[str]) -> List[VoiceProfile]:
    """Build profiles for model files no manifest entry accounts for."""
    voices_dir = Path(voices_dir)
    if not voices_dir.is_dir():
        return []

    claimed_names = {name.lower() for name in claimed}
    found: List[VoiceProfile] = []
    ids = set()
    for model_path in sorted(voices_dir.glob("*.onnx")):
        if model_path.name.lower() in claimed_names:
            continue
        config_path = model_path.with_name(model_path.name + ".json")
        if not config_path.is_file():
            # A model without its config cannot be loaded; leaving it out of
            # the listing is friendlier than offering a voice that will fail.
            continue
        if _world_writable(model_path) or _world_writable(config_path):
            # Anyone on the host could have swapped it, and it would be loaded
            # into a root process. Downloads are installed 0644.
            logger.warning(
                "Ignoring %s: it or its config is world-writable", model_path
            )
            continue
        profile = _profile_from_files(model_path, config_path)
        if profile.id in ids:
            # Two files differing only in case map to one id; the first wins
            # rather than whichever the dict happens to keep.
            logger.warning(
                "Ignoring %s: voice id %s is already taken", model_path, profile.id
            )
            continue
        ids.add(profile.id)
        found.append(profile)
    return found


def _world_writable(path: Path) -> bool:
    """True on POSIX when anyone may write ``path``. Always False on Windows."""
    if os.name != "posix":
        return False
    try:
        return bool(path.stat().st_mode & stat.S_IWOTH)
    except OSError:
        return False


def _profile_from_files(model_path: Path, config_path: Path) -> VoiceProfile:
    stem = model_path.name[: -len(".onnx")]
    try:
        config = _read_json(config_path)
    except (OSError, ValueError):  # ValueError covers bad JSON and bad bytes
        config = {}
    if not isinstance(config, dict):
        # One stray file (null, a list) must not take down the whole registry;
        # the file name below still identifies the voice.
        config = {}

    language_block = config.get("language")
    espeak = config.get("espeak")
    code = language_block.get("code") if isinstance(language_block, dict) else None
    espeak_voice = espeak.get("voice") if isinstance(espeak, dict) else None
    # The file-name convention: <locale>-<speaker>-<quality>.
    file_locale = stem.split("-")[0]
    # The most specific source wins. A config can say just "es" for a voice
    # whose file name says es_ES, and "es" alone would resolve to es_MX.
    sources = [code, file_locale, espeak_voice]
    language = next(
        (src for src in sources if src and _has_region(src)),
        next((src for src in (code, espeak_voice, file_locale) if src), ""),
    )
    dataset = config.get("dataset")
    speaker = dataset if isinstance(dataset, str) and dataset else (
        stem.split("-")[1] if "-" in stem else stem
    )

    quality = quality_from_model_name(model_path.name)
    language = normalize_language(language)
    return VoiceProfile(
        id=stem.lower().replace("-", "_"),
        name=f"{speaker} ({language}, {quality})",
        language=language,
        gender="unspecified",
        model=model_path.name,
        config=config_path.name,
        quality=quality,
        license="site-supplied",
        source="disk",
    )


class VoiceRegistry:
    """Loads voice profiles from manifests and disk, and reports install state."""

    def __init__(
        self,
        profiles: List[VoiceProfile],
        voices_dir: Path,
        chinese_support: Optional[ChineseSupport] = None,
    ):
        self._profiles: Dict[str, VoiceProfile] = {}
        for profile in profiles:
            if profile.id in self._profiles:
                raise VoiceError(f"Voice id {profile.id!r} appears twice.")
            self._profiles[profile.id] = profile
        self._voices_dir = Path(voices_dir)
        self.chinese_support = chinese_support

    @classmethod
    def from_manifest(
        cls,
        manifest_path: Path,
        voices_dir: Path,
        extra_manifest: Optional[Path] = None,
        discover: bool = True,
    ) -> VoiceRegistry:
        """Build a registry from the manifest, an optional overlay, and disk.

        An overlay replaces bundled entries and ``chinese_support``; discovery never overrides.
        """
        profiles, chinese_support = _read_manifest(manifest_path)
        if extra_manifest:
            overlay, overlay_chinese_support = _read_manifest(extra_manifest)
            by_id = {p.id: p for p in profiles}
            for profile in overlay:
                by_id[profile.id] = profile
            profiles = list(by_id.values())
            if overlay_chinese_support is not None:
                chinese_support = overlay_chinese_support

        if not profiles:
            raise VoiceError(f"Voice manifest has no voices: {manifest_path}")

        if discover:
            claimed = {p.model for p in profiles}
            known_ids = {p.id for p in profiles}
            profiles += [
                p for p in _discover_profiles(voices_dir, claimed)
                if p.id not in known_ids
            ]

        return cls(profiles, voices_dir, chinese_support)

    @classmethod
    def from_settings(cls, settings: Settings) -> VoiceRegistry:
        """Build the registry a :class:`~syscon_tts.config.Settings` describes."""
        return cls.from_manifest(
            settings.voices_manifest,
            settings.voices_dir,
            extra_manifest=settings.extra_manifest,
            discover=settings.voice_discovery,
        )

    # -- listing -----------------------------------------------------------

    def all(self) -> List[VoiceProfile]:
        return list(self._profiles.values())

    def installed(self) -> List[VoiceProfile]:
        return [p for p in self._profiles.values() if self.is_installed(p)]

    def languages(self) -> List[str]:
        """Every language with at least one profile, in catalogue order."""
        seen: List[str] = []
        for profile in self._profiles.values():
            if profile.language not in seen:
                seen.append(profile.language)
        return seen

    # -- lookup ------------------------------------------------------------

    def get(self, voice_id: str) -> VoiceProfile:
        try:
            return self._profiles[voice_id]
        except KeyError:
            known = ", ".join(sorted(self._profiles)) or "(none)"
            raise UnknownVoiceError(
                f"Unknown voice '{voice_id}'. Available: {known}"
            ) from None

    def has(self, voice_id: str) -> bool:
        return voice_id in self._profiles

    def for_language(
        self, language: str, installed_only: bool = False
    ) -> List[VoiceProfile]:
        """Profiles for a locale, closest match first.

        Exact locale matches (``es_MX``) come before same-language matches
        (``es_ES``), so a Mexican-Spanish site gets its own voice when one is
        installed and still gets speech when only Castilian is.
        """
        wanted = normalize_language(language)
        if not wanted:
            return []
        base = wanted.split("_")[0]

        exact, related = [], []
        for profile in self._profiles.values():
            if installed_only and not self.is_installed(profile):
                continue
            if profile.language == wanted:
                exact.append(profile)
            elif profile.language.split("_")[0] == base:
                related.append(profile)
        return exact + related

    def default_for_language(self, language: str) -> VoiceProfile:
        """Best voice for a locale: installed first, then the closest locale's language default.

        Raises :class:`UnknownVoiceError` when the catalogue has nothing for the language.
        """
        # An installed voice beats an uninstalled language default, so a site
        # speaks with what it has. Ties fall to catalogue order: the bundled
        # manifest's, then new overlay entries in theirs. A site that wants
        # another voice names it in SYSCON_TTS_DEFAULT_VOICES, which
        # resolve_voice_id checks first. Quality does not decide: a high model
        # is several times slower on APU-class hardware.
        candidates = self.for_language(language, installed_only=True)
        if not candidates:
            candidates = self.for_language(language)
        if not candidates:
            known = ", ".join(self.languages()) or "(none)"
            raise UnknownVoiceError(
                f"No voice for language '{language}'. Available languages: {known}"
            )
        closest_language = candidates[0].language
        closest = [profile for profile in candidates if profile.language == closest_language]
        language_defaults = [profile for profile in closest if profile.is_language_default]
        return (language_defaults or closest)[0]

    # -- install state -----------------------------------------------------

    def model_path(self, profile: VoiceProfile) -> Path:
        return self._voices_dir / profile.model

    def config_path(self, profile: VoiceProfile) -> Path:
        return self._voices_dir / profile.config

    def files_present(self, profile: VoiceProfile) -> bool:
        """True when both files are non-empty regular files, whatever their content.

        A 0-byte file (an interrupted copy) or a directory of the same name is not present.
        """
        return _nonempty_file(self.model_path(profile)) and _nonempty_file(
            self.config_path(profile)
        )

    def not_installed_reason(self, profile: VoiceProfile) -> Optional[str]:
        """Why ``profile`` is not installed, or None when it is.

        A pinned file must match its SHA-256, checked through the hash cache of :mod:`.hashing`.
        """
        pinned_files = (
            (self.model_path(profile), profile.model_sha256),
            (self.config_path(profile), profile.config_sha256),
        )
        for path, expected_sha256 in pinned_files:
            if not _nonempty_file(path):
                return f"Voice '{profile.id}' is not installed: {path} is missing."
            if not expected_sha256:
                continue
            try:
                actual_sha256 = cached_file_sha256(path)
            except OSError as error:
                return f"Voice '{profile.id}' is not installed: {path} cannot be read ({error})."
            if actual_sha256 != expected_sha256:
                return (
                    f"Voice '{profile.id}' is not installed: {path.name} does not match its "
                    "catalogue checksum, so it is an older or different file."
                )
        return None

    def is_installed(self, profile: VoiceProfile) -> bool:
        """True when both files are present and every pinned one matches its catalogue SHA-256."""
        return self.not_installed_reason(profile) is None


def _nonempty_file(path: Path) -> bool:
    try:
        info = path.stat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size > 0
