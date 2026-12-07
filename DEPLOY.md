# Deploying Syscon TTS

syscon-tts runs as a separate program: an HTTP service on the loopback
interface (`syscon-tts serve`), which other programs call through
[HTTP API version 1](docs/HTTP_API.md). PlantStar never imports it. This guide
covers what the service needs on a host, how to run it, how voices get there
with and without internet, the Chinese support files, checking and tuning.

On a PlantStar APU the service is installed by the **PlantStar TTS add-on**,
built and installed by deb_package_maker (its `DOCS/TTS_ADDON.md` is the
support guide). Section 1 describes what the add-on sets up; section 2 is for
running the service by hand, as a development server does.

---

## 1. How PlantStar Runs It

| What | Where |
|---|---|
| The add-on | `/opt/plantstar-tts`, owned by root |
| Its Python environment | `/opt/plantstar-tts/venv`, with syscon-tts, piper-tts 1.8.0 and Piper's `zh` extra |
| Voices | `/opt/plantstar-tts/voices`, owned by the `syscon-tts` account: the only directory the service writes |
| Chinese support files | `/opt/plantstar-tts/data` (`g2pW/` and `huggingface/`), read-only to the service (section 4) |
| Add-on version (1.n) | `/opt/plantstar-tts/addon.json`; `GET /health` reports the 1 as `addon_version` and the n as `addon_minor_version` (absent for 1.0 add-ons built before the 1.n numbering) |
| The unit | `plantstar-tts.service`, shipped in the PlantStar package |
| Its environment | `/etc/default/plantstar-tts`, also read by the root helpers below |

The unit runs `/opt/plantstar-tts/venv/bin/syscon-tts serve --host 127.0.0.1
--port 5002` as `syscon-tts`, with `ProtectSystem=strict`, `ProtectHome`,
`PrivateTmp`, `NoNewPrivileges` and `ReadWritePaths` set to the voices
directory only. Its environment file sets at least:

```bash
SYSCON_TTS_VOICES_DIR=/opt/plantstar-tts/voices
SYSCON_TTS_DATA_DIR=/opt/plantstar-tts/data
SYSCON_TTS_THREADS=2
SYSCON_TTS_MAX_LOADED_VOICES=2
SYSCON_TTS_WORKER_TIMEOUT=20
HF_HOME=/opt/plantstar-tts/data/huggingface
HF_HUB_OFFLINE=1
TRANSFORMERS_OFFLINE=1
```

`SYSCON_TTS_DATA_DIR` matters: without it the service looks for the Chinese
support files in the platform default (`/var/lib/syscon-tts`), finds none, and
reports Chinese voices as unavailable.

Two helpers in the PlantStar package run the add-on's `syscon-tts` as the
`syscon-tts` account with that environment, so nothing from the add-on runs as
root: `plantstar_tts_import_voices <file.tar>` (section 3) and
`plantstar_tts_doctor` (section 5).

The synthesis worker that the service starts runs as the same account, so the
service sets no `SYSCON_TTS_WORKER_USER`. The service always synthesizes in
that worker, so a native fault in espeak-ng ends one request with a retryable
503 `worker_crashed` and never takes the service down.

---

## 2. Running the Service by Hand

For a development server, or any host without the add-on.

```bash
python3.11 -m venv /opt/syscon-tts/venv
/opt/syscon-tts/venv/bin/pip install 'syscon-tts[server]==1.1.0'
# For Chinese voices, Piper's zh extra too (section 4):
/opt/syscon-tts/venv/bin/pip install 'piper-tts[zh]==1.8.0'

export SYSCON_TTS_DATA_DIR=/var/lib/syscon-tts/data
export SYSCON_TTS_VOICES_DIR=/var/lib/syscon-tts/voices
/opt/syscon-tts/venv/bin/syscon-tts download-voices --language en-us
/opt/syscon-tts/venv/bin/syscon-tts doctor --language en-us
/opt/syscon-tts/venv/bin/syscon-tts serve --host 127.0.0.1 --port 5002
```

- **Python.** syscon-tts supports Python 3.9 to 3.13. piper-tts 1.8.0
  publishes `cp39-abi3` wheels for Linux x86-64 and aarch64 (manylinux 2.17
  and 2.28), Windows and macOS. Current onnxruntime needs Python 3.11 or later
  (on 3.9 and 3.10 pip falls back to an older one), which is why the add-on
  uses 3.11. Pin the version: a bare `pip install syscon-tts` floats the
  engine's native dependencies.
- **Loopback only.** `serve` refuses a host that is not loopback
  (`127.0.0.0/8`, `::1`, `localhost`) unless `--allow-remote` is given. The
  service has no authentication.
- **One process.** Download state lives in the service process, so the
  service runs as one; `serve` refuses any `--workers` other than 1.
- **As a systemd service.** [`systemd/syscon-tts.service`](systemd/syscon-tts.service)
  is a sample unit with the add-on's hardening. Every path and the account in
  it are placeholders marked `EDIT ME`; create the account and directories as
  its header says, then:

  ```bash
  sudo cp systemd/syscon-tts.service /etc/systemd/system/
  sudo systemctl daemon-reload
  sudo systemctl enable --now syscon-tts
  ```

- **A PlantStar development server** calls the service like an APU does. A
  pip install reports no `addon_version` or `addon_minor_version` in
  `/health`, and a development server accepts the service on `api_version`
  alone.

---

## 3. Voices

The catalogue is bundled in the package; a syscon-tts release changes it. A
voice is **installed** when both of its files are in the voices directory and
match the catalogue's SHA-256. A file left over from an earlier pin under the
same name (the lessac-lineage `es_mx_ald` and `es_es_davefx` files from before
1.0.0, for example) counts as not installed, and the next download or import
replaces it.

### With Internet

- **From PlantStar:** the Voice panel's Download Missing Voices posts to
  `POST /voices/download`; the panel shows each voice's progress from
  `GET /voices`.
- **From a shell** (as the account that owns the voices directory):

  ```bash
  syscon-tts download-voices --language es-mx      # one locale's voices
  syscon-tts download-voices es_es_davefx          # or named voices
  syscon-tts list-voices                           # what is installed
  ```

Every file is downloaded from a URL pinned to one piper-voices commit and
checked against its SHA-256 before it is renamed into place, so a changed or
tampered upstream file is never installed. A download that would leave less
than 2,048 MB free on the voices directory's filesystem is refused before
anything is written:

```
Not enough disk space to download es_es_davefx: 61 MB is needed, 1990 MB is free, and 2048 MB must stay free.
```

Voices held for license review are never downloaded unless `--accept-license`
is given on the command line; the HTTP service refuses them outright. No voice
in the 1.0.0 catalogue is held.

An interrupted download leaves a `.syscon-tts-*.part` file; `doctor` reports
it. Any not written to for an hour is removed by the next `download-voices`,
when the service starts, and before each download the service runs. A download
that sends more bytes than the catalogue records for the file is stopped, and
nothing is installed.

### Without Internet

On any machine with internet and **the same syscon-tts release** as the site:

```bash
syscon-tts export-voices es_es_davefx es_es_carlfm --output voices.tar
```

It downloads the voices, checks every checksum and packs the files into a tar.
Copy `voices.tar` to the APU and install it:

```bash
sudo plantstar_tts_import_voices voices.tar     # with the add-on
syscon-tts import-voices voices.tar             # by hand, as the voices directory's owner
```

The import:

1. checks every member before unpacking anything: it must be a plain file
   named like a catalogued voice's file, of the size the catalogue records, and
   not belong only to held voices (unless `--accept-license`);
2. prints the space the voices need and the space free, and refuses, writing
   nothing, when less than 2,048 MB would stay free;
3. copies each file to a temporary file beside its destination, checks its
   SHA-256, and only when every file matches renames them all into place.

Any problem refuses the whole archive, a truncated or damaged copy included.
The running service lists the new voices at once, and reloads a model whose
file was replaced the next time it speaks with it. It hashes the imported
files once, on the first `/health` or `/voices` after the import, so that one
request can take several seconds for a large archive.

---

## 4. Chinese Support

Chinese voices (`zh_cn_chaowen_medium`) go through Piper's g2pW phonemizer,
which needs Piper's `zh` extra (`pip install 'piper-tts[zh]==1.8.0'`), the
g2pW model and the bert-base-chinese tokenizer. Unguarded, Piper downloads the
g2pW archive from an unpinned URL on first use and runs the `config.py` inside
it; syscon-tts never lets it. The data directory (`SYSCON_TTS_DATA_DIR`) must
hold exactly these files, each matching the SHA-256 in the catalogue's
`chinese_support` block:

```
g2pW/g2pw.onnx
g2pW/config.py
g2pW/POLYPHONIC_CHARS.txt
g2pW/MONOPHONIC_CHARS.txt
g2pW/version
huggingface/hub/models--bert-base-chinese/refs/main
huggingface/hub/models--bert-base-chinese/snapshots/8f23c25b06e129b6c986331a13d8d025a92cf0ea/config.json
huggingface/hub/models--bert-base-chinese/snapshots/8f23c25b06e129b6c986331a13d8d025a92cf0ea/tokenizer.json
huggingface/hub/models--bert-base-chinese/snapshots/8f23c25b06e129b6c986331a13d8d025a92cf0ea/tokenizer_config.json
huggingface/hub/models--bert-base-chinese/snapshots/8f23c25b06e129b6c986331a13d8d025a92cf0ea/vocab.txt
```

- The `g2pW/` files are the five members of `zh/zh_CN/_resources/g2pw.tar.gz`
  in rhasspy/piper-checkpoints at commit `0d8f505` (MIT; 112,991,734 bytes,
  SHA-256 `252c6f56…9967060`); they sit at the archive's root.
- The tokenizer files are google-bert/bert-base-chinese at commit `8f23c25`
  (Apache-2.0), in a Hugging Face cache named `models--bert-base-chinese`, the
  name g2pW's `config.py` asks for. `refs/main` holds the 40-character commit
  with no newline.
- **Nothing else may be in either tree**: no `blobs/`, no `trees/`, no
  `__pycache__/`. An extra file, a missing one or a changed one makes Chinese
  voices unavailable, with the reason in `GET /voices`, while every other
  language keeps working. Keep the data directory owned by root and read-only
  to the service, as the add-on does.

Before a Chinese voice is built, the engine checks every file, points Hugging
Face at the checked copy (`HF_HOME`, `HF_HUB_CACHE`) with its network access
off (`HF_HUB_OFFLINE`, `TRANSFORMERS_OFFLINE`), stops Python writing bytecode
next to `config.py`, and replaces Piper's download function with one that only
checks `g2pw.onnx` is present. The PlantStar add-on build lays the files out;
on a development server, lay them out by hand from those two pinned sources,
then run `syscon-tts doctor`.

---

## 5. Checking It

```bash
sudo plantstar_tts_doctor --language zh-hans        # with the add-on
syscon-tts doctor --language es-mx                  # by hand, with the service's environment
curl -s http://127.0.0.1:5002/health
systemctl status plantstar-tts                      # or syscon-tts, for the sample unit
journalctl -u plantstar-tts
```

`doctor` judges the host the way the service does: it counts only catalogued
voices (no dropped-in models, no `SYSCON_TTS_EXTRA_MANIFEST`) and prints the
data directory it reads, saying when `SYSCON_TTS_DATA_DIR` set it. It exits
non-zero and says why when Piper or its espeak-ng cannot be imported, when no
voice is installed, when a present voice file does not match its catalogue
checksum, when a configured voice is not catalogued or not installed, when a
`--language` the site announces in resolves to a voice that is not installed,
or when the site announces in Chinese (a `--language` or a configured voice)
and the Chinese support files do not check out; for any other site missing
Chinese support is a note. It also loads a voice through a real synthesis
worker, and for a requested Chinese language speaks a short sentence with its
voice, which is what loads the g2pW model and tokenizer. Run it with the same
environment and as the same account as the service, or it checks a different
data and voices directory from the one the service reads.

`GET /health` answers `"status": "ok"` only when synthesis is possible: Piper
loads, and at least one installed voice is neither held nor unavailable. When
every installed voice is unavailable for one reason, such as missing Chinese
support, `unavailable_reason` gives that reason.

---

## 6. Tuning for the APU CPU

**Threads.** By default onnxruntime gives each synthesis one thread per
physical core, which saturates the CPU for the length of an announcement.
`SYSCON_TTS_THREADS=2` leaves CPU for machine monitoring; measure the trade-off
with `syscon-tts benchmark --threads N`.

**Memory.** The models live in the synthesis worker, not the service process.
A resident `medium` model costs roughly 139 MB once it has rendered (the model
plus onnxruntime's inference arena, allocated on first synthesis); a `high`
model costs more. Speakers of one model, such as the libritts-high voices,
share one loaded copy. The service process itself imports Piper, numpy and
onnxruntime to answer `GET /health`, so budget about 80 MB for it, plus a
worker of about 40 MB and `SYSCON_TTS_MAX_LOADED_VOICES` resident models; `2`
covers a bilingual site.

**The first synthesis.** A newly started worker's first request loads the
engine, and each voice's first synthesis in it loads the voice (and, for a
Chinese voice, the g2pW model and tokenizer); both take far longer than a warm
synthesis. They are given 60 seconds rather than `SYSCON_TTS_WORKER_TIMEOUT`;
other requests keep the shorter limit.

**Quality.** A `high` model (libritts-high, ljspeech-high, cori-high) is
several times slower than a `medium` one. If a high voice's real-time factor
approaches 1.0 on a site's hardware, choose a medium voice for that language.

**Benchmark** on the APU after deployment, as the service account with the
service's environment:

```bash
syscon-tts benchmark en_us_libritts_high_p1422 en_gb_cori_medium --runs 5
syscon-tts benchmark --threads 2 --json > "bench-$(hostname).json"
```

It reports cold load time, memory growth and the real-time factor (synthesis
time ÷ audio seconds; under 1.0 is faster than real time) for short, medium
and long messages. Record results with
[docs/bench-results-template.md](docs/bench-results-template.md).

---

## 7. Upgrading

- Read the CHANGELOG's "Integrators must act" for every release you cross.
- **From 0.1.x to 1.0.0:** PlantStar moved from importing the library to
  calling the service; `fr_fr_siwis`, `de_de_thorsten` and `zh_cn_huayan` were
  removed; `es_mx_ald` and `es_es_davefx` were re-pinned, so their old files
  must be downloaded or imported again; the default voice is
  `en_us_libritts_high_p1422`.
- A PlantStar add-on upgrade restarts the service, which drops every loaded
  model, and deletes kept voices whose checksum no longer matches the new
  catalogue (deb_package_maker `DOCS/TTS_ADDON.md`).

---

## 8. Configuration Reference

The full table is in the README, "Configuration". The settings that matter for
the service:

| Variable | Default | Purpose |
|---|---|---|
| `SYSCON_TTS_DATA_DIR` | `/var/lib/syscon-tts` on Linux | Piper's download directory and the Chinese support files |
| `SYSCON_TTS_VOICES_DIR` | `<data dir>/voices` | Voice models; the only directory the service writes |
| `SYSCON_TTS_HOST` / `SYSCON_TTS_PORT` | `127.0.0.1` / `5002` | Bind address; must be loopback unless `--allow-remote` |
| `SYSCON_TTS_DEFAULT_VOICE` | `en_us_libritts_high_p1422` | Voice used when a request names neither a voice nor a language |
| `SYSCON_TTS_MAX_LOADED_VOICES` | `3` | Models kept resident in the worker |
| `SYSCON_TTS_THREADS` | one per physical core | CPU threads per synthesis |
| `SYSCON_TTS_WORKER_TIMEOUT` | `30` | Seconds before a hung synthesis is stopped (503 `worker_timeout`); a new worker's first request gets 60 |
| `SYSCON_TTS_MAX_CHARS` | `1000` | Lowers the 1,000-character `/synthesize` limit; cannot raise it |

The service ignores `SYSCON_TTS_EXTRA_MANIFEST` and
`SYSCON_TTS_WORKER_ISOLATION=0`, each with a warning in the log, and turns
on-disk voice discovery off: it offers catalogued voices only and always
synthesizes in the worker.
