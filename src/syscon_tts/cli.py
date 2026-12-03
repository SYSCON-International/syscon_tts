"""Command-line interface (``syscon-tts``); downloads, exports and catalogue-add use the network.

Exit codes: 0 success, 1 failure, 2 usage error or a refused ``serve`` host, 69 cannot synthesize.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import logging
import platform
import shutil
import sys
from pathlib import Path
from typing import Optional

from . import __version__, tempfiles
from .alerts import AlertSynthesizer, InvalidAlertNameError, resolve_voice_id
from .catalogue import REJECTED_REVIEW_STATUS, add_voice
from .config import data_dir_reason, load_settings
from .download import DownloadError, download_voices, verify_voice
from .engine import (
    SynthesisError,
    SynthesisUnavailableError,
    TTSEngine,
    piper_available,
    piper_unavailable_reason,
)
from .errors import SysconTTSError
from .voice_archive import export_voices, import_voices
from .voices import (
    REVIEW_STATUSES,
    UnknownVoiceError,
    VoiceError,
    VoiceRegistry,
    chinese_support_problem,
    normalize_language,
    primary_language,
)

#: ``alert`` could not synthesize because this host cannot run Piper.
#: sysexits.h's EX_UNAVAILABLE; argparse already owns 2, and a provisioning
#: script must tell a typo from a broken install.
EXIT_UNAVAILABLE = 69

#: What ``doctor`` speaks to probe a Chinese voice: "Hello." in Mandarin.
CHINESE_PROBE_TEXT = "你好。"


def _build_registry_and_engine(threads=None):
    settings = load_settings(threads=threads)
    registry = VoiceRegistry.from_settings(settings)
    engine = TTSEngine(
        registry,
        settings.max_loaded_voices,
        threads=settings.threads,
        data_dir=settings.data_dir,
    )
    return settings, registry, engine


def _installed_voice(registry: VoiceRegistry, voice_id: str) -> bool:
    """True for a catalogued voice whose model files are on disk."""
    return registry.has(voice_id) and registry.is_installed(registry.get(voice_id))


def _check_worker(settings, voice_id: str, text: Optional[str] = None) -> list:
    """Load one voice through a real worker, or speak ``text`` with it; return any problem.

    Catches what a cheaper check misses, such as a worker account that cannot read the voices.
    """
    from .worker import WorkerEngine

    engine = WorkerEngine(settings)
    try:
        if text:
            engine.synthesize_wav(text, voice_id)
        else:
            engine.preload(voice_id)
        return []
    except Exception as exc:  # noqa: BLE001 - any worker failure is a problem
        who = settings.worker_user or "the current user"
        action = "speak with" if text else "load"
        return [
            f"The synthesis worker (running as {who}) could not {action} installed "
            f"voice '{voice_id}': {exc}. Check that SYSCON_TTS_WORKER_USER names "
            f"an account that exists and can read {settings.voices_dir} (models "
            "must be group- or world-readable for it)."
        ]
    finally:
        engine.close()


def _is_chinese_voice(registry: VoiceRegistry, voice_id: str) -> bool:
    """True for a catalogued voice that speaks Chinese."""
    return registry.has(voice_id) and primary_language(registry.get(voice_id).language) == "zh"


def _cmd_list_voices(args: argparse.Namespace) -> int:
    settings, registry, _ = _build_registry_and_engine()
    profiles = registry.all()
    if args.language:
        profiles = registry.for_language(args.language)
        if not profiles:
            print(
                f"No voice for language '{args.language}'. "
                f"Known languages: {', '.join(registry.languages())}.",
                file=sys.stderr,
            )
            return 1

    print(f"Default voice: {settings.default_voice}")
    for language, voice_id in sorted(settings.default_voices.items()):
        print(f"  {language:<8} {voice_id}")
    print(f"Voices dir:    {settings.voices_dir}\n")

    header = (
        f"{'ID':<22} {'LANGUAGE':<8} {'QUALITY':<8} {'GENDER':<12} "
        f"{'INSTALLED':<10} {'LICENSE':<16} NAME"
    )
    print(header)
    print("-" * len(header))
    for p in profiles:
        installed = "yes" if registry.is_installed(p) else "no"
        license_note = p.license + (" (review)" if p.requires_license_review else "")
        print(
            f"{p.id:<22} {p.language:<8} {p.quality:<8} {p.gender:<12} "
            f"{installed:<10} {license_note:<16} {p.name}"
        )
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    """Report whether the HTTP service can speak on this machine, and why not if it can't."""
    settings = load_settings()
    print(f"syscon-tts {__version__}")
    print(f"  platform          {platform.system()} {platform.machine()}")
    print(f"  python            {platform.python_version()}")
    print(f"  manifest          {settings.voices_manifest}")
    if settings.extra_manifest:
        print(f"  extra manifest    {settings.extra_manifest} (the HTTP service ignores it)")
    print(f"  data dir          {settings.data_dir} ({data_dir_reason()})")
    print(f"  voices dir        {settings.voices_dir}")
    print(f"  alerts dir        {settings.alerts_dir}")
    print(f"  audio file mode   {settings.file_mode:04o}")
    print(f"  models in memory  up to {settings.max_loaded_voices}")
    print(f"  synthesis threads {settings.threads or 'default (all cores)'}")
    print(f"  ffmpeg (mp3)      {'yes' if shutil.which('ffmpeg') else 'no'}")

    has_piper = piper_available()
    print(f"  piper (synthesis) {'yes' if has_piper else 'no'}")
    print(f"  worker isolation  {'on' if settings.worker_isolation else 'off'}")
    if settings.worker_isolation:
        print(f"  worker user       {settings.worker_user or '(current user)'}")
        print(f"  worker timeout    {settings.worker_timeout:g}s")

    try:
        # The catalogue alone, as the HTTP service offers it: no overlay, no dropped-in models.
        registry = _service_registry(settings)
    except VoiceError as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        return 1

    installed = registry.installed()
    print(f"  voices installed  {len(installed)}/{len(registry.all())}")
    print(f"  default voice     {settings.default_voice}")
    for language, voice_id in sorted(settings.default_voices.items()):
        print(f"    {language:<8} {voice_id}")

    problems = []

    unreviewed = [p for p in installed if p.requires_license_review]
    if unreviewed:
        # Not a "problem" in the exit-code sense -- the models work fine. It is
        # a shipping question, and the operator is the one who can answer it.
        print(
            "\nLicense review needed before these go to a customer:\n"
            + "\n".join(
                f"  - {p.id}: {p.license}"
                + (f" ({p.license_url})" if p.license_url else "")
                + (f"\n      lineage: {p.lineage}" if p.lineage else "")
                for p in unreviewed
            )
        )

    orphans = tempfiles.find_stale(settings.voices_dir)
    if orphans:
        # Also not a failure: they waste disk but break nothing. Reported
        # rather than removed, because doctor usually runs unprivileged.
        size_mb = sum(size for _, size in orphans) / 1e6
        print(
            f"\n{len(orphans)} partial download(s) ({size_mb:.0f} MB) left in "
            f"{settings.voices_dir} by an interrupted download-voices. Rerun "
            "'syscon-tts download-voices' as a user that can write there to "
            "remove them."
        )

    # The service checks the Chinese support files before it lists or speaks a
    # Chinese voice; a site that never announces in Chinese only needs telling.
    configured_voice_ids = [settings.default_voice, *settings.default_voices.values()]
    requested_languages = getattr(args, "language", None) or []
    is_chinese_requested = any(primary_language(code) == "zh" for code in requested_languages)
    is_chinese_configured = any(
        _is_chinese_voice(registry, voice_id) for voice_id in configured_voice_ids
    )
    is_chinese_spoken = is_chinese_requested or is_chinese_configured
    chinese_problem = chinese_support_problem(registry.chinese_support, settings.data_dir)
    if chinese_problem and is_chinese_spoken:
        problems.append(f"Chinese voices are unavailable: {chinese_problem}")
    elif chinese_problem and any(_is_chinese_voice(registry, p.id) for p in registry.all()):
        print(
            f"\nNote: Chinese voices are unavailable: {chinese_problem} Only a site "
            "that announces in Chinese needs the Chinese support files."
        )

    for voice_id in configured_voice_ids:
        if not registry.has(voice_id):
            problems.append(
                f"Configured voice '{voice_id}' is not in the catalogue. "
                "Check SYSCON_TTS_DEFAULT_VOICE / SYSCON_TTS_DEFAULT_VOICES."
            )
        elif not registry.is_installed(registry.get(voice_id)):
            # Catalogued but not on disk. A per-language voice that is missing
            # silently falls back to the English default, so a Spanish or
            # Chinese site would go live announcing in English. The gate must
            # fail here, not print "Ready."
            problems.append(
                f"Configured voice '{voice_id}' is not installed. Run "
                f"'syscon-tts download-voices {voice_id}'. Until then the site "
                "falls back to the default voice -- likely announcing in the "
                "wrong language."
            )

    # Each --language a site actually announces in must resolve to an INSTALLED
    # voice, not merely a catalogued one. This mirrors the runtime resolution
    # (resolve_voice_id): a configured per-language default wins over the
    # catalogue, so a site on the interim es-MX voice is checked against that
    # voice, not the catalogue's native one.
    chinese_probe_ids = []
    for language in requested_languages:
        wanted = normalize_language(language)
        intended = settings.default_voices.get(wanted)
        if not intended:
            try:
                intended = registry.default_for_language(wanted).id
            except UnknownVoiceError:
                problems.append(
                    f"No voice in the catalogue for --language '{language}'; it "
                    "would announce in the default voice."
                )
                continue
        if not registry.has(intended):
            problems.append(
                f"Language '{language}' is configured to use voice '{intended}', "
                "which is not in the catalogue (check SYSCON_TTS_DEFAULT_VOICES)."
            )
        elif not registry.is_installed(registry.get(intended)):
            problems.append(
                f"Language '{language}' resolves to voice '{intended}', which is "
                f"not installed. Run 'syscon-tts download-voices {intended}' -- "
                "otherwise this locale announces in the fallback voice."
            )
        elif _is_chinese_voice(registry, intended):
            chinese_probe_ids.append(intended)
    if not has_piper:
        problems.append(piper_unavailable_reason())
    if not args.quick:
        # A present file that differs from the pinned one counts as not
        # installed; say which file, so the operator knows to re-fetch it.
        # Speakers sharing one model (libritts-high) are reported once.
        checked_file_pairs = set()
        for profile in registry.all():
            file_pair = (profile.model, profile.config)
            is_unchecked = file_pair not in checked_file_pairs
            checked_file_pairs.add(file_pair)
            is_mismatched = registry.files_present(profile) and not registry.is_installed(profile)
            if is_unchecked and is_mismatched:
                problems.extend(verify_voice(profile, settings.voices_dir))
    if not installed:
        problems.append(
            "No voice models on disk that match the catalogue. Run 'syscon-tts download-voices'."
        )

    # Exercise the real worker. A typo in worker_user, or an account that
    # cannot read the voices directory, makes every announcement fail even
    # though doctor would otherwise print "Ready." -- the models ARE installed,
    # the worker just cannot reach them. Only meaningful with Piper, an
    # installed voice to load, and isolation on; and the drop to worker_user is
    # only exercised when doctor itself runs as root (as it does on the APU).
    # A Chinese voice builds its g2pW model and tokenizer only to speak, so a
    # requested Chinese language is probed by speaking.
    can_check_worker = settings.worker_isolation and has_piper
    is_ready_to_check = bool(installed) and not problems
    is_worker_check_due = not args.quick and is_ready_to_check
    if can_check_worker and is_worker_check_due:
        probe = (
            settings.default_voice
            if _installed_voice(registry, settings.default_voice)
            else installed[0].id
        )
        problems.extend(_check_worker(settings, probe))
        for voice_id in chinese_probe_ids:
            problems.extend(_check_worker(settings, voice_id, CHINESE_PROBE_TEXT))

    if problems:
        # stdout is block-buffered when piped while stderr is not, so the
        # report would otherwise appear after the problems it refers to.
        sys.stdout.flush()
        print("\nProblems:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1

    print("\nReady.")
    return 0


def _cmd_download_voices(args: argparse.Namespace) -> int:
    settings, registry, _ = _build_registry_and_engine()
    print(f"Downloading into {settings.voices_dir}")
    try:
        results = download_voices(
            registry,
            settings.voices_dir,
            voice_ids=args.voice_ids,
            force=args.force,
            on_progress=print,
            language=args.language,
            accept_license=args.accept_license,
        )
    except (DownloadError, VoiceError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    fetched = sum(1 for r in results if not r.skipped)
    total_mb = sum(r.size for r in results if not r.skipped) / (1024 * 1024)
    print(f"Done. {fetched} file(s) downloaded ({total_mb:.1f} MB).")
    return 0


def _service_registry(settings) -> VoiceRegistry:
    """The catalogue the HTTP service offers: no overlay and no discovered voices."""
    return VoiceRegistry.from_manifest(
        settings.voices_manifest, settings.voices_dir, discover=False
    )


def _cmd_catalogue_add(args: argparse.Namespace) -> int:
    addition = add_voice(
        args.key,
        args.revision,
        Path(args.catalogue) if args.catalogue else None,
        speaker_ids=args.speaker_ids or (),
        review_status=args.review_status,
        is_shown_by_default=args.shown_by_default,
        is_language_default=args.language_default,
        is_license_review_required=args.license_review_required,
        review_path=Path(args.from_review) if args.from_review else None,
        voice_id=args.voice_id,
        name=args.name,
        gender=args.gender,
        dataset_credit=args.dataset_credit,
        notes=args.notes,
        lineage_cleared=args.lineage_cleared,
        download_dir=Path(args.download_dir) if args.download_dir else None,
    )
    print(addition.summary)
    return 0


def _cmd_export_voices(args: argparse.Namespace) -> int:
    settings = load_settings()
    file_names = export_voices(
        _service_registry(settings),
        args.voice_ids,
        Path(args.output),
        accept_license=args.accept_license,
        on_progress=print,
    )
    print(f"Wrote {len(file_names)} file(s) to {args.output}.")
    return 0


def _cmd_import_voices(args: argparse.Namespace) -> int:
    settings = load_settings()
    print(f"Importing into {settings.voices_dir}")
    imported_ids = import_voices(
        _service_registry(settings),
        Path(args.archive),
        settings.voices_dir,
        accept_license=args.accept_license,
        on_progress=print,
    )
    print(
        f"Installed {len(imported_ids)} voice(s): {', '.join(imported_ids) or 'none'}. "
        "The running service lists them at once and reloads a replaced model on its next use."
    )
    return 0


def _read_text(args: argparse.Namespace) -> str:
    if args.text_file:
        return Path(args.text_file).read_text(encoding="utf-8")
    if args.text:
        return args.text
    # Fall back to stdin (allows piping: `echo hi | syscon-tts speak ...`).
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise SystemExit("No text provided. Pass TEXT, --text-file, or pipe via stdin.")


def _cmd_speak(args: argparse.Namespace) -> int:
    settings, registry, engine = _build_registry_and_engine()
    text = _read_text(args)
    voice_id = resolve_voice_id(registry, settings, args.voice, args.language)
    fmt = args.format or ("mp3" if args.output.lower().endswith(".mp3") else "wav")
    try:
        audio, _ = engine.synthesize(
            text,
            voice_id,
            fmt=fmt,
            speed=args.speed,
            sentence_silence=args.sentence_silence,
        )
    except (VoiceError, SynthesisError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    Path(args.output).write_bytes(audio)
    print(f"Wrote {len(audio)} bytes to {args.output} (voice={voice_id}, format={fmt})")
    return 0


def _cmd_alert(args: argparse.Namespace) -> int:
    """Resolve alert text the same way the APU does: cache first, then synthesize."""
    try:
        synth = AlertSynthesizer()
        result = synth.ensure(
            args.text,
            file_name=args.file_name,
            voice=args.voice,
            language=args.language,
            alerts_dir=Path(args.alerts_dir) if args.alerts_dir else None,
            force=args.force,
        )
    except InvalidAlertNameError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except SynthesisUnavailableError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_UNAVAILABLE
    except (VoiceError, SynthesisError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    state = "cached" if result.cached else f"generated (voice={result.voice})"
    print(f"{result.path}  [{state}]")
    return 0


def _is_loopback_host(host: str) -> bool:
    """True for ``localhost`` and any loopback address (127.0.0.0/8, ::1)."""
    if host.strip().lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip()).is_loopback
    except ValueError:
        return False


def _cmd_serve(args: argparse.Namespace) -> int:
    settings = load_settings()
    host = args.host or settings.host
    port = args.port or settings.port
    is_refused_host = not _is_loopback_host(host) and not args.allow_remote
    if is_refused_host:
        # The service has no authentication, so off loopback anyone on the
        # network could synthesize and start voice downloads.
        print(
            f"error: refusing to bind {host}: it is not a loopback address and "
            "the HTTP service has no authentication. Pass --allow-remote to "
            "bind it anyway.",
            file=sys.stderr,
        )
        return 2
    if args.workers != 1:
        print(
            f"error: --workers {args.workers} is not supported: the service runs as a "
            "single process, because voice download progress lives in that process.",
            file=sys.stderr,
        )
        return 2
    try:
        import uvicorn
    except ImportError:
        print(
            "error: the HTTP server needs extra dependencies. "
            "Install them with: pip install 'syscon-tts[server]'",
            file=sys.stderr,
        )
        return 1
    print(f"Starting Syscon TTS on http://{host}:{port}")
    # A factory rather than a module-level app: importing syscon_tts.api must
    # not read the environment or touch the voices directory.
    uvicorn.run(
        "syscon_tts.api:create_app",
        factory=True,
        host=host,
        port=port,
        workers=args.workers,
    )
    return 0


def _cmd_benchmark(args: argparse.Namespace) -> int:
    from . import benchmark

    settings = load_settings(threads=args.threads)
    registry = VoiceRegistry.from_settings(settings)
    requested = args.voices or [p.id for p in registry.installed()]
    if not requested:
        print(
            "No installed voices to benchmark. Run 'syscon-tts download-voices' "
            "first.",
            file=sys.stderr,
        )
        return 1

    # Keep every benchmarked voice resident. With the default cache of 3, a
    # fourth voice evicts the first, so its measured memory growth reads near
    # zero and sites size the APU for a fraction of the real footprint. The
    # whole point of this command is the per-voice cost, so nothing may evict.
    engine = TTSEngine(
        registry, max_loaded_voices=max(len(requested), settings.max_loaded_voices),
        threads=settings.threads, data_dir=settings.data_dir,
    )

    results = []
    try:
        for voice_id in requested:
            if not registry.is_installed(registry.get(voice_id)):
                print(f"skip {voice_id}: not installed", file=sys.stderr)
                continue
            results.append(benchmark.benchmark_voice(engine, voice_id, args.runs))
    except (VoiceError, SynthesisError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(
            {"version": __version__, "host_platform": sys.platform,
             "threads": settings.threads, "runs": args.runs, "results": results},
            indent=2,
        ))
    else:
        benchmark.print_table(results, args.runs, settings.threads)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="syscon-tts",
        description="Offline text-to-speech for the PlantStar APU.",
    )
    parser.add_argument("--version", action="version",
                        version=f"syscon-tts {__version__}")
    parser.add_argument("-V", "--verbose", action="count", default=0,
                        help="Log model loads and timings (-VV adds cache "
                             "decisions).")
    sub = parser.add_subparsers(dest="command", required=True)

    p_doctor = sub.add_parser(
        "doctor", help="Report platform, Piper, and voice-model status."
    )
    p_doctor.add_argument("--quick", action="store_true",
                          help="Skip the per-file report on models that do not match "
                               "their pinned SHA-256, and the worker check.")
    p_doctor.add_argument("-l", "--language", action="append", metavar="CODE",
                          help="Also require an installed voice for this locale "
                               "(e.g. es-mx). Repeatable. A site that announces "
                               "in Spanish should pass --language es-mx so the "
                               "gate fails if only English is provisioned.")
    p_doctor.set_defaults(func=_cmd_doctor)

    p_list = sub.add_parser("list-voices", help="List available voice profiles.")
    p_list.add_argument("-l", "--language",
                        help="Only voices for this locale, e.g. es-mx, zh-hans.")
    p_list.set_defaults(func=_cmd_list_voices)

    p_dl = sub.add_parser(
        "download-voices", help="Download voice models (needs internet)."
    )
    p_dl.add_argument("voice_ids", nargs="*",
                      help="Voice ids to fetch (default: all in the manifest).")
    p_dl.add_argument("-l", "--language",
                      help="Fetch only this locale's voices, e.g. es-mx.")
    p_dl.add_argument("--force", action="store_true",
                      help="Re-download even if the file is already present.")
    p_dl.add_argument("--accept-license", action="store_true",
                      help="Also fetch voices whose license needs review "
                           "(see 'doctor'); confirms someone has cleared it.")
    p_dl.set_defaults(func=_cmd_download_voices)

    p_export = sub.add_parser(
        "export-voices",
        help="Download catalogued voices, check them and pack them for an offline site.",
    )
    p_export.add_argument("voice_ids", nargs="+", help="Voice ids to export.")
    p_export.add_argument("-o", "--output", required=True, help="The .tar file to write.")
    p_export.add_argument("--accept-license", action="store_true",
                          help="Also export voices held for license review.")
    p_export.set_defaults(func=_cmd_export_voices)

    p_import = sub.add_parser(
        "import-voices",
        help="Install the voices in an export-voices archive, checking every file first.",
    )
    p_import.add_argument("archive", help="The .tar file export-voices wrote.")
    p_import.add_argument("--accept-license", action="store_true",
                          help="Also install voices held for license review.")
    p_import.set_defaults(func=_cmd_import_voices)

    p_catalogue = sub.add_parser(
        "catalogue-add",
        help="Developers: vet a piper-voices voice and write its entry into voices.json.",
    )
    p_catalogue.add_argument("key", help="piper-voices key, e.g. en_US-libritts-high.")
    p_catalogue.add_argument("--revision", required=True,
                             help="Full 40-character piper-voices commit to pin.")
    p_catalogue.add_argument("--speaker-id", dest="speaker_ids", type=int, action="append",
                             help="Speaker of a multi-speaker model; one entry each. "
                                  "Repeatable.")
    p_catalogue.add_argument("--from-review", metavar="VOICE_SELECTION_JSON",
                             help="One entry per speaker the voice review offers; replaces "
                                  "the model's earlier entries.")
    p_catalogue.add_argument("--review-status",
                             choices=[*REVIEW_STATUSES, REJECTED_REVIEW_STATUS],
                             help="approved or unverified (rejected is refused). Default: the "
                                  "re-pinned entry's, else unverified.")
    p_catalogue.add_argument("--shown-by-default", action=argparse.BooleanOptionalAction,
                             help="List the voice for every site without turning it on. "
                                  "Default: the re-pinned entry's, else shown.")
    p_catalogue.add_argument("--language-default", action=argparse.BooleanOptionalAction,
                             help="Make it its language's default voice (with --from-review, "
                                  "the review's default speaker). Each language needs exactly "
                                  "one. Default: the re-pinned entry's, else no.")
    p_catalogue.add_argument("--license-review-required", action="store_true",
                             help="Write the entry held: never downloaded or spoken until "
                                  "legal clears it.")
    p_catalogue.add_argument("--lineage-cleared", metavar="REASON",
                             help="A person reviewed a lineage that cannot be traced to a voice "
                                  "trained from scratch; recorded in the entry. Never clears a "
                                  "refused lineage.")
    p_catalogue.add_argument("--id", dest="voice_id",
                             help="Catalogue id (default: from the key). Reuse an id to "
                                  "re-pin its entry.")
    p_catalogue.add_argument("--name", help="The voice's name, without the language.")
    p_catalogue.add_argument("--gender", choices=["female", "male", "unspecified"])
    p_catalogue.add_argument("--dataset-credit",
                             help="How the credit line names the dataset.")
    p_catalogue.add_argument("--notes", help="Notes for reviewers, kept in the entry.")
    p_catalogue.add_argument("--catalogue",
                             help="voices.json to write (default: the source tree's).")
    p_catalogue.add_argument("--download-dir",
                             help="Keep the downloaded files here (default: a temporary "
                                  "directory).")
    p_catalogue.set_defaults(func=_cmd_catalogue_add)

    p_speak = sub.add_parser("speak", help="Synthesize text to an audio file.")
    p_speak.add_argument("text", nargs="?", help="Text to speak.")
    p_speak.add_argument("-v", "--voice", help="Voice id (see list-voices).")
    p_speak.add_argument("-l", "--language",
                         help="Pick a voice by locale instead, e.g. zh-hans.")
    p_speak.add_argument("-o", "--output", required=True, help="Output file path.")
    p_speak.add_argument("-f", "--format", choices=["wav", "mp3"],
                         help="Output format (default: inferred from --output).")
    p_speak.add_argument("--text-file", help="Read text from a file instead of arg.")
    p_speak.add_argument("--speed", type=float, default=1.0,
                         help="Speed multiplier (1.0 = normal).")
    p_speak.add_argument("--sentence-silence", type=float, default=0.2,
                         help="Seconds of silence between sentences.")
    p_speak.set_defaults(func=_cmd_speak)

    p_alert = sub.add_parser(
        "alert",
        help="Resolve alert text to a WAV in the alerts dir (cache first).",
    )
    p_alert.add_argument("text", help="Alert message text.")
    p_alert.add_argument("-v", "--voice", help="Voice id (see list-voices).")
    p_alert.add_argument("-l", "--language",
                         help="Pick a voice by locale instead, e.g. es-mx.")
    p_alert.add_argument("--file-name",
                         help="Override the derived file name (no extension).")
    p_alert.add_argument("--alerts-dir",
                         help="Override the configured alerts directory.")
    p_alert.add_argument("--force", action="store_true",
                         help="Regenerate even if the WAV already exists.")
    p_alert.set_defaults(func=_cmd_alert)

    p_serve = sub.add_parser("serve", help="Run the HTTP API server.")
    p_serve.add_argument("--host", help="Bind host (default from config); must be loopback "
                                        "unless --allow-remote is given.")
    p_serve.add_argument("--allow-remote", action="store_true",
                         help="Allow a non-loopback --host. The service has no "
                              "authentication, so anyone who can reach it can use it.")
    p_serve.add_argument("--port", type=int, help="Bind port (default from config).")
    p_serve.add_argument("--workers", type=int, default=1,
                         help="Number of service processes; only 1 is supported, since "
                              "voice download progress lives in the service process.")
    p_serve.set_defaults(func=_cmd_serve)

    p_bench = sub.add_parser(
        "benchmark", help="Measure load time and real-time factor per voice."
    )
    p_bench.add_argument("voices", nargs="*",
                         help="Voice ids (default: all installed).")
    p_bench.add_argument("--runs", type=int, default=3,
                         help="Warm runs per sample; the fastest is reported.")
    p_bench.add_argument("--threads", type=int,
                         help="Cap synthesis threads (default: SYSCON_TTS_THREADS).")
    p_bench.add_argument("--json", action="store_true",
                         help="Emit JSON instead of a table.")
    p_bench.set_defaults(func=_cmd_benchmark)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.verbose:
        logging.basicConfig(
            level=logging.DEBUG if args.verbose > 1 else logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
    try:
        return args.func(args)
    except (SysconTTSError, ValueError) as exc:
        # SysconTTSError covers every error this package raises on purpose
        # (VoiceError among them); ValueError covers a bad SYSCON_TTS_* value
        # caught during settings load. Either way the operator gets one clear
        # line, not a traceback.
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
