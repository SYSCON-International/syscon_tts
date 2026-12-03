# Syscon TTS — Technical Documentation

Architecture, components, design decisions, operations and interface reference.

- **Audience:** engineers building on, deploying or operating the package.
- **Scope:** how it is built and how it runs. For a quick start see
  [README.md](../README.md); for running the service see
  [DEPLOY.md](../DEPLOY.md); the HTTP contract is [HTTP_API.md](HTTP_API.md);
  adding voices is [ADDING_VOICES.md](ADDING_VOICES.md).
- **Version:** 1.0.0

---

## 1. Overview

Syscon TTS turns text into speech, fully offline and on CPU, with the
[Piper](https://github.com/OHF-Voice/piper1-gpl) 1.8.0 neural TTS engine. It
has three interfaces over one core:

- an **HTTP service** (`syscon-tts serve`, the `[server]` extra) — the only
  supported way for another program to use it, and how PlantStar does;
- a **command-line tool** — provisioning, diagnosis, voice tools, manual use;
- a **Python library** — `AlertSynthesizer` and `TTSEngine`, for scripts.

PlantStar runs the service from its TTS add-on under `/opt/plantstar-tts` and
talks to it over loopback; it never imports the package. syscon-tts is
GPL-3.0-or-later because every install includes Piper and espeak-ng, and the
HTTP boundary (JSON and WAV, nothing shared) keeps PlantStar's own code a
separate program.

### Design goals and constraints

| Goal | How it is met |
|---|---|
| Runs fully offline | Models are local; the service never downloads unless asked to install a voice, and Piper's own Chinese download is replaced by a check |
| A native crash never takes the service down | Synthesis runs in a separate worker interpreter; a crash or hang is a retryable 503 |
| Only voices a sold product may ship | A catalogue with a license allow-list, refused lineages, pinned files and checksums |
| What is installed is what was reviewed | A file counts as installed only when its SHA-256 matches the catalogue |
| Never fills the APU's disk | Downloads and imports keep 2 GB free; a download stops at the size the catalogue records |
| Predictable footprint | Models lazy-load into a bounded cache keyed by model file |

---

## 2. Architecture

```mermaid
flowchart TD
    subgraph Callers
        PS["PlantStar<br/>(loopback HTTP)"]
        SHELL["Operator / developer"]
    end

    subgraph Package["syscon_tts"]
        API["api.py<br/>HTTP API version 1"]
        CLI["cli.py"]
        WORKER["worker.py<br/>WorkerEngine (caller side)"]
        ENGINE["engine.py<br/>TTSEngine, in the worker"]
        REG["voices.py<br/>VoiceRegistry, install state, Chinese checks"]
        HASH["hashing.py<br/>SHA-256 cached by size, mtime, inode, ctime"]
        DL["download.py<br/>downloads, free space, DownloadQueue"]
        ARCH["voice_archive.py<br/>export / import"]
        CAT["catalogue.py<br/>catalogue-add"]
        ALERTS["alerts.py<br/>AlertSynthesizer (library)"]
    end

    subgraph Disk
        MANIFEST["data/voices.json"]
        VOICES["voices dir: *.onnx, *.onnx.json"]
        DATA["data dir: g2pW/, huggingface/"]
    end

    PS --> API
    SHELL --> CLI
    API --> WORKER --> ENGINE
    API --> DL
    API --> REG
    CLI --> DL
    CLI --> ARCH
    CLI --> CAT
    CLI --> ALERTS
    ALERTS --> WORKER
    ENGINE --> REG
    REG --> HASH
    REG --> MANIFEST
    REG --> VOICES
    REG --> DATA
    DL --> VOICES
    ARCH --> VOICES
    CAT --> MANIFEST
```

### Components

| Component | File | Responsibility |
|---|---|---|
| **HTTP API** | `src/syscon_tts/api.py` | `create_app()` builds the FastAPI service: `/health`, `/voices`, `/synthesize`, `/voices/download`, errors as `{code, detail}`. Forces worker isolation on and discovery and the overlay off; refuses a body over 64 KiB. At startup removes orphaned partial downloads and hashes installed voices and the Chinese files. |
| **Worker** | `src/syscon_tts/worker.py`, `_worker_entry.py` | `WorkerEngine` runs synthesis in a fresh `python -I` interpreter over length-framed JSON and raw audio (never pickle). A crash is `WorkerCrashedError`; a hang is `WorkerTimeoutError`, past `FIRST_LOAD_TIMEOUT` (60 s) for a request that pays a cold load (a new worker's first request, a voice's first synthesis in it), and past `worker_timeout` otherwise. The next request gets a fresh worker. An unknown `worker_user` is `SynthesisUnavailableError`. |
| **Engine** | `src/syscon_tts/engine.py` | `TTSEngine`: lazy-loads Piper models into a bounded LRU cache keyed by model file, serializes synthesis per model, writes sentence chunks with silence between them, guards the Chinese path. The only component that imports Piper. |
| **Voice registry** | `src/syscon_tts/voices.py` | Reads the catalogue (and, for the library, an overlay and discovered files) into `VoiceProfile`s; resolves voices by id or locale, language defaults first; decides install state (files present and matching their SHA-256); the license allow-list; `chinese_support_problem()`. |
| **Hashing** | `src/syscon_tts/hashing.py` | SHA-256 of a file, cached per process by size, mtime, inode and ctime, so per-request install checks cost a `stat`; `remember()` records a file just hashed and renamed into place. |
| **Downloads** | `src/syscon_tts/download.py` | Atomic, checksum-verified fetches that stop at the catalogue's recorded size; a present file is kept only when it matches; the 2 GB free-space reserve; `DownloadQueue`, the service's one-at-a-time background downloader, which removes orphaned partial downloads before each voice. |
| **Voice archives** | `src/syscon_tts/voice_archive.py` | `export_voices()` packs checked voice files into a tar; `import_voices()` validates every member, checks free space, stages, verifies and renames; an archive that cannot be read to its end is refused whole. |
| **Catalogue tool** | `src/syscon_tts/catalogue.py` | `add_voice()`, behind `catalogue-add`: parses a model card, applies the license allow-list, lineage and Piper-version rules, downloads at a pinned commit, writes entries. |
| **Alerts** | `src/syscon_tts/alerts.py` | `AlertSynthesizer`, the library's cache-first resolution of alert text to a WAV in a directory. `_build_engine()` chooses `WorkerEngine` whenever `worker_isolation` is on (always, in the service); where Piper cannot load, the worker answers `SynthesisUnavailableError` itself. |
| **Config** | `src/syscon_tts/config.py` | `Settings` from `SYSCON_TTS_*` variables and keyword overrides; `describe()` carries them into the worker. |
| **CLI** | `src/syscon_tts/cli.py` | `doctor`, `list-voices`, `download-voices`, `export-voices`, `import-voices`, `catalogue-add`, `speak`, `alert`, `serve`, `benchmark`. |
| **Catalogue** | `src/syscon_tts/data/voices.json` | Every voice: id, name, language, speaker, review status, shown-by-default and language-default flags, license, credit, lineage, pinned URLs, SHA-256s and sizes; plus the Chinese support checksums. |

---

## 3. Request Lifecycles

### `POST /synthesize`

1. **Validate** the body: text at most 1,000 characters and not blank, speed
   0.5 to 2.0, sentence silence 0 to 1.
2. **Resolve the voice:** an explicit `voice`; else the configured default for
   `language`; else the catalogue's best match (installed first, exact locale
   before same language, the language default first); else the default voice.
3. **Refuse** an unknown id (404) or a held voice (409 `voice_held`).
4. **Admit** one request at a time; another gets 503 `busy` with
   `Retry-After: 1`.
5. **Synthesize in the worker.** The worker's `TTSEngine` looks up the voice;
   if its model is cached and its files' signatures (device, inode, size,
   mtime) are unchanged, it is reused; otherwise the files must be present and
   match their catalogue SHA-256 (409 `voice_not_installed` if not), a Chinese
   voice must pass the Chinese checks (409 `voice_unavailable`), and the model
   is loaded with the configured thread cap. Piper yields one chunk per
   sentence; the engine writes them as 16-bit mono WAV with the requested
   silence between them, at `length_scale = voice.config.length_scale / speed`
   and the voice's `speaker_id`.
6. **Answer** the WAV, or a mapped error: a worker crash or hang is a
   retryable 503, a Piper fault 500.

### `POST /voices/download`

Unknown ids (409), held ids (409) and the free-space check (507) are decided
before anything is queued. The voices that are not installed are queued on
`DownloadQueue`, which fetches one voice at a time in a background thread;
`GET /voices` reports `queued`, `downloading`, `installed` or `failed` with the
error. Before each voice, partial downloads left by a killed download are
removed. Each file goes to a temporary file beside its destination, is stopped
if more bytes arrive than the catalogue records, is checked against its
SHA-256, and is renamed into place only if it matches.

### `import-voices`

Every archive member must be a plain regular file named like a catalogued
voice file, of the recorded size, and not belong only to held voices. Then the
space check runs, and only then is anything unpacked: each member is copied to
a temporary file, hashed, and when all match, renamed into place. Any problem,
an archive that is truncated or damaged included, refuses the whole archive. The running service sees the files on its next
request; a model it had loaded from a replaced file is evicted and reloaded.

---

## 4. Key Design Decisions

- **A service, not a library, for PlantStar.** Piper and espeak-ng are GPL;
  calling a separate program over loopback keeps PlantStar's code outside the
  GPL, and moves synthesis out of PlantStar's processes.
- **Worker isolation always on in the service.** espeak-ng is native code that
  has crashed and hung on crafted text before. A fresh `-I` interpreter (not a
  `multiprocessing` child) runs only this package; replies are never
  unpickled; frames are capped; a hang is killed after `worker_timeout`. The
  service runs as an unprivileged account, so the worker needs no
  `worker_user`.
- **Catalogued voices only.** The service ignores on-disk discovery and the
  overlay manifest, so every voice it serves has a recorded license, pinned
  URLs and checksums.
- **Installed means the hash matches.** Voices are re-pinned under the
  same file name (es_mx_ald, es_es_davefx moved from lessac-lineage files to
  clean retrains). Checking only presence would keep speaking the old file. The
  hash is cached by size, mtime, inode and ctime, so the check costs a `stat`
  per request. The service hashes everything once at startup and remembers a
  file it downloads; a file `import-voices` installs (another process) is
  hashed once by the first request that checks it, with concurrent requests
  waiting for that one read. The worker keeps its own cache and hashes a model
  once when it first loads it.
- **A cold load gets a longer deadline.** A new worker's first request
  imports Piper and onnxruntime, and a voice's first synthesis in that worker
  hashes and loads the model and, for Chinese, g2pW and its tokenizer (Piper
  builds the Chinese phonemizer on first use, not at load). Either can take far
  longer than a warm synthesis, so it waits `FIRST_LOAD_TIMEOUT` (60 s) rather
  than `worker_timeout`. The caller tracks the voices the worker has spoken
  with, capped at `max_loaded_voices` like the engine's model cache, so a voice
  the engine may have evicted gets the long deadline again. A load that
  finishes after the caller gave up leaves a warm worker for the next request.
- **Model cache keyed by model file, evicted on change.** The 40 libritts-high
  speakers share one 137 MB model. A model whose file is replaced while the
  worker runs (an offline import) is evicted and reloaded, verified again.
- **Pinned commits, recorded checksums, recorded sizes.** A piper-voices file
  can change on `main`, so every URL names a commit and every checksum is the
  file at that commit. Sizes feed the free-space reserve before anything is
  written.
- **License allow-list in code.** `is_license_allowed()` (runtime) and
  `canonical_license()` (`catalogue-add`) accept public domain, CC0, Unlicense,
  CC BY of any version, CC BY-SA, Apache-2.0 and the named "Jenny (Dioco)
  licence"; NC and ND never match. Lineages from `en_US-lessac`, LibriTTS-R,
  `en_US-ryan` and `zh_CN-xiao_ya` are refused outright.
- **Chinese without downloads or unchecked code.** Piper's g2pW path would
  download an archive from an unpinned URL and run its `config.py`. Before a
  Chinese voice is built, every g2pW and tokenizer file must be recorded,
  present and matching; Hugging Face is pinned to the checked copy, offline;
  bytecode writing is turned off so `config.py` leaves no `__pycache__`; and
  Piper's download function is replaced by a check that never fetches. Any
  failure makes Chinese unavailable and leaves other languages working.
- **Free space reserve.** The APU's database and logs share the disk; a voice
  download or import that would leave less than 2,048 MB free is refused
  before anything is written.
- **Loopback bind.** The service has no authentication; `serve` refuses any
  other host unless `--allow-remote` is given.

### Technology choices

| Concern | Choice | Version |
|---|---|---|
| TTS engine | `piper-tts` (OHF-Voice/piper1-gpl, espeak-ng compiled in) + `onnxruntime` | exactly 1.8.0 |
| Web framework | FastAPI + Uvicorn (`[server]` extra) | ≥0.111,<1.0 / ≥0.30,<1.0 |
| CLI | `argparse` (stdlib) | — |
| Downloads | `urllib` (stdlib) | — |
| Packaging | `pyproject.toml` (setuptools, src layout) | — |
| Tests | pytest, FastAPI `TestClient` | ≥8.2,<9 |

---

## 5. Repository Layout

```
syscon_tts/
├── README.md  DEPLOY.md  CONTRIBUTING.md  CHANGELOG.md  LICENSE (GPL-3.0)
├── docs/
│   ├── HTTP_API.md               HTTP API version 1, the contract
│   ├── ADDING_VOICES.md          Adding a voice with catalogue-add
│   ├── ARCHITECTURE.md           This document
│   └── bench-results-template.md Recording `syscon-tts benchmark` runs
├── pyproject.toml
├── systemd/syscon-tts.service    Sample unit for a pip install of the service
├── src/syscon_tts/
│   ├── api.py  worker.py  _worker_entry.py  engine.py
│   ├── voices.py  hashing.py  download.py  voice_archive.py  catalogue.py
│   ├── alerts.py  config.py  cli.py  benchmark.py  tempfiles.py  errors.py
│   └── data/voices.json          The voice catalogue
└── tests/                        pytest; catalogue_fixtures.py is the test catalogue
```

---

## 6. Configuration

Every setting has a working default and can be given as a `SYSCON_TTS_*`
environment variable or a keyword to `load_settings()` / `AlertSynthesizer()`;
the full table is in the README, "Configuration". Keywords and variables are
normalized alike, and `Settings.describe()` carries every setting into the
synthesis worker. The service-relevant ones are in DEPLOY.md, section 8.

### Logging

The package logs under `syscon_tts.*` and attaches no handler. INFO: model
loads, evictions (by count, or because a file changed), synthesis timings,
downloads, the number of installed voices at startup. WARNING: an ignored
setting in the service, Chinese voices unavailable, a language falling back to
the default voice. The CLI turns logging on with `-V` (INFO) or `-VV`
(DEBUG).

### Catalogue schema

`data/voices.json` holds top-level notes (keys starting with `_`), the
`chinese_support` block and a `voices` list. Per entry:

| Field | Meaning |
|---|---|
| `id` | stable voice id, never renamed once released |
| `name`, `language`, `gender`, `quality` | display name, locale (normalized on load), and descriptive fields |
| `speaker_id` | speaker within a multi-speaker model, or absent |
| `review_status` | `approved` or `unverified`; `rejected` is refused when the catalogue is read |
| `is_shown_by_default`, `is_language_default` | listed without being turned on; spoken for its language when none is chosen |
| `license`, `license_url`, `credit`, `lineage`, `license_review_required`, `notes` | licensing: the dataset license, its source, the attribution line, what the model was fine-tuned from, a hold, and notes |
| `model`, `config` | file names in the voices directory (plain names only) |
| `model_url`, `config_url` | downloads pinned to one piper-voices commit |
| `model_sha256`, `config_sha256` | the files' checksums at that commit |
| `model_size_bytes`, `config_size_bytes` | the files' sizes, for the free-space check |

The catalogue is written by `syscon-tts catalogue-add`; the integrity tests in
`tests/test_voices.py` check every entry.

---

## 7. Operations

```bash
syscon-tts doctor --language es-mx       # the gate: exits 1 and says why
curl -s http://127.0.0.1:5002/health
curl -s http://127.0.0.1:5002/voices
syscon-tts -V list-voices
```

### Troubleshooting

| Symptom | Likely cause | Action |
|---|---|---|
| `/health` `"unavailable"`, Piper named | Piper or its espeak-ng cannot be imported | Reinstall into the environment; `doctor` shows the error |
| `/voices` shows a voice not installed although its files are there | A file does not match its catalogue checksum (an older pin, a damaged copy) | `syscon-tts doctor` names the file; `download-voices <id>` or an import replaces it |
| Chinese voices `unavailable_reason` set | A g2pW or tokenizer file missing, changed or extra, or the wrong data dir | Check `SYSCON_TTS_DATA_DIR` and DEPLOY.md, section 4 |
| `/synthesize` 409 `voice_not_installed` | The voice is not installed | Download or import it |
| `/synthesize` 503 `worker_crashed` or `worker_timeout` | espeak-ng crashed or hung on this text, or a cold load (a new worker, or a voice's first synthesis) took over 60 s | Retry once; capture the text for the worker tests |
| `/voices/download` 507 | Less than 2,048 MB would stay free | Free disk space, or import fewer voices |
| `import-voices` refused | An unknown, held, wrong-size or mismatched file | Re-export with the same syscon-tts release as the site |
| `serve` exits 2 | A non-loopback host | Use `127.0.0.1`, or `--allow-remote` deliberately |
| High memory | Several models resident in the worker | Lower `SYSCON_TTS_MAX_LOADED_VOICES`; prefer medium voices |

---

## 8. Library Reference

```python
from syscon_tts import AlertSynthesizer, SynthesisUnavailableError
```

**`AlertSynthesizer(settings=None, registry=None, engine=None, **setting_overrides)`**
— build once and keep it; it owns the worker and its model cache.
`ensure(text, *, file_name=None, voice=None, alerts_dir=None, speed=1.0,
sentence_silence=0.2, force=False, language=None)` returns an `AlertAudio`
(`path`, `file_name`, `cached`, `voice`), synthesizing only when no file with a
matching fingerprint exists. `file_name_for()`, `resolve_voice()`, `preload()`,
`exists()`, `path_for()` and `close()` complete it.

**`TTSEngine(registry, max_loaded_voices=3, threads=None, data_dir=None)`** —
in-process synthesis: `synthesize_wav(text, voice_id, speed=1.0,
sentence_silence=0.2)`. Building a Chinese voice with it sets the Hugging Face
variables and turns bytecode writing off for the whole process.

**Errors** all derive from `SysconTTSError`: `SynthesisError` (with
`SynthesisUnavailableError`, `WorkerCrashedError`, `WorkerTimeoutError`,
`AlertTextTooLongError`), `VoiceError` (with `UnknownVoiceError`,
`VoiceNotInstalledError`, `VoiceUnavailableError`), `DownloadError` (with
`IntegrityError`, `LicenseReviewRequired`, `InsufficientDiskSpaceError`,
`VoiceImportError`), `CatalogueError`, `InvalidAlertNameError` and
`AlertWriteError`.

---

## 9. CLI Reference

| Command | Purpose |
|---|---|
| `doctor [--quick] [-l LANG]...` | Platform, Piper, paths, the install state of the catalogue the service offers, Chinese support, checksum mismatches, a real worker load (a spoken sentence for a requested Chinese language); exits 1 on any problem |
| `list-voices [-l LANG]` | The catalogue with install state and licenses |
| `download-voices [ids...] [-l LANG] [--force] [--accept-license]` | Fetch voices, checked against their checksums, keeping 2 GB free |
| `export-voices ids... --output FILE.tar [--accept-license]` | Pack checked voices for a site with no internet |
| `import-voices FILE.tar [--accept-license]` | Install an export, checking every file first |
| `catalogue-add KEY --revision COMMIT [...]` | Developers: vet a voice and write its catalogue entry (`docs/ADDING_VOICES.md`) |
| `speak`, `alert` | Synthesize to a file; the library's cache-first path |
| `serve [--host H] [--port P] [--allow-remote]` | The HTTP service, as one process (`--workers` other than 1 is refused) |
| `benchmark [voices...] [--runs N] [--threads N] [--json]` | Cold load, memory and real-time factor per voice |

Exit codes: `0` success, `1` error, `2` usage error or a refused `serve` host
or `--workers`, `69` (`alert` only) the audio must be synthesized and Piper
cannot run.

---

## 10. Testing

```bash
pip install -e ".[dev]"
pytest
ruff check src tests
```

The suite runs on Linux, Windows and macOS without voice models: Piper is
replaced by a stand-in wherever a test would synthesize, and the worker tests
drive a real worker through the self-test crash and hang hooks. Tests that need
a catalogue use `tests/catalogue_fixtures.py`, so they stay put when the
bundled catalogue changes; `tests/test_voices.py` checks the bundled catalogue
itself. CI also renders real audio with Piper, runs the service against a real
worker crash, and drops a worker to `nobody`.
