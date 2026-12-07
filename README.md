# Syscon TTS

Offline neural text-to-speech for the **PlantStar APU**.

Turns alert text into a voice WAV file with no cloud service, no per-request
licensing, and no internet connection at runtime. It replaces the APU's
previous VoiceText integration.

- **Engine:** [Piper](https://github.com/OHF-Voice/piper1-gpl) 1.8.0 — fast,
  CPU-only neural TTS with espeak-ng compiled in. No GPU required.
- **Interfaces:** an HTTP service (what PlantStar uses — see
  [docs/HTTP_API.md](https://github.com/SYSCON-International/syscon_tts/blob/main/docs/HTTP_API.md)),
  a CLI, and a Python library.
- **Voices:** a curated catalogue in a single JSON manifest, every entry pinned
  to a commit with SHA-256 checksums and a recorded license.
- **Licensing:** syscon-tts is GPL-3.0-or-later from 1.0.0, because every
  install includes Piper and espeak-ng. See
  [Engine licensing](https://github.com/SYSCON-International/syscon_tts/blob/main/README.md#engine-licensing).
  The shipped catalogue only contains voices whose upstream license permits use
  in a product you sell; see
  [Voices and licensing](https://github.com/SYSCON-International/syscon_tts/blob/main/README.md#voices-and-licensing).

```bash
pip install 'syscon-tts[server]'
syscon-tts download-voices      # one-time, needs internet
syscon-tts doctor               # confirm the install
syscon-tts serve                # the HTTP service, on 127.0.0.1:5002
```

---

## Platform support

`piper-tts` 1.8.0 is a plain dependency on every platform. It publishes
`cp39-abi3` wheels for Linux x86-64 and aarch64 (manylinux 2.17 and 2.28),
Windows and macOS, so `pip install syscon-tts` gives every machine a working
engine on Python 3.9 and later. PlantStar's add-on runs it on Debian 12 with
Python 3.11.

Run `syscon-tts doctor` any time to check an install; it fails when Piper
cannot be imported.

---

## Using the library

PlantStar does not import syscon-tts: it calls the HTTP service, a separate
program, over loopback (see
[docs/HTTP_API.md](https://github.com/SYSCON-International/syscon_tts/blob/main/docs/HTTP_API.md)).
The library is for scripts and other Python programs. `AlertSynthesizer`
resolves text to a WAV in a directory, synthesizing only on a cache miss:

```python
from syscon_tts import AlertSynthesizer

# Build once and keep it. Each instance caches loaded voice models in memory;
# constructing one per alert reintroduces a multi-second cold load every time.
# Settings are passed field by field, so no environment plumbing is needed.
synthesizer = AlertSynthesizer(alerts_dir=Path("/var/lib/my-app/alerts"))

result = synthesizer.ensure(
    message,
    language=locale,         # optional: "es-mx", "zh-hans", ...
)
# result.file_name -> the name to build a URL from
# result.path    -> the WAV on disk
# result.cached  -> True if a matching file already existed (no synthesis)
# result.voice   -> the voice id, on a hit or a miss
```

Synthesis is a seconds-long CPU burn, so call `ensure()` from a worker thread
when the caller has an event loop. Synthesis itself runs in an isolated worker
process, so a native fault in espeak-ng raises `SynthesisError` instead of
killing the caller.

**File names are unique per message.** `file_name_for()` (and `ensure()` when
no `file_name` is given) returns the first 41 characters of the sanitized text
— Django's `get_valid_filename` rules, so a directory listing stays readable —
plus `_` and an 8-hex-digit hash of the full text and voice: 50 characters at
most. Two messages sharing a long prefix, or one message in two voices, never
share a file. An explicit `file_name` must be one plain path component
(letters, digits, `_`, `-`, `.`), or `ensure()` raises `InvalidAlertNameError`.

`ensure()` is **cache first, and checks what it finds.** Every WAV it writes
carries a fingerprint of its text, voice, speed and sentence silence in a
standard RIFF `LIST/INFO` chunk. A file whose fingerprint matches is returned
immediately without touching Piper; a file with a different fingerprint, or
none (VoiceText output, or audio from syscon-tts 0.0.x), is rendered again
rather than announced. Concurrent `ensure()` calls for the same file wait for
each other, so N clients announcing one message render it once. Alert text is
capped at `max_alert_chars` (1,000 by default); longer text raises
`AlertTextTooLongError`.

The library logs under the `syscon_tts` logger — model loads, synthesis
timings and evictions at INFO, cache hits and misses at DEBUG, and a language
falling back to the default voice at WARNING. Attach a handler to see them.

---

## Voices and licensing

The 1.0.0 catalogue holds 60 voices. Each language has one **language
default**, spoken when a site has chosen no voice:

| Language | Default | Other voices | Licenses |
|---|---|---|---|
| US English | `en_us_libritts_high_p1422` (LibriTTS, high) | 39 more libritts-high speakers; kristin, john, norman, bryce, ljspeech (medium and high), hifi_tts_92, kathleen, joe, mike | public domain, CC0, CC BY 4.0 |
| UK English | `en_gb_cori_high` | cori (medium), alba, Jenny (Dioco) | public domain, CC BY 4.0, Jenny (Dioco) licence |
| Mexican Spanish | `es_mx_ald` | — | Unlicense |
| Castilian Spanish | `es_es_davefx` | carlfm (x_low), sharvard (two speakers) | CC0, public domain, CC BY 3.0 |
| Mandarin | `zh_cn_chaowen_medium` (for `zh-Hans` and `zh-Hant` sites) | — | CC0 |

`syscon-tts list-voices` lists every one. Each catalogue entry also carries:

- **`review_status`:** `approved` (recommended) or `unverified` ("Not yet
  reviewed"). 1.0.0 carries the first review pass: the 40 libritts-high
  speakers it approved, 10 of them shown by default. Every other voice is
  unverified until the second pass, which ships in a later release.
- **`is_shown_by_default`:** whether a site lists the voice without turning it
  on.
- **`credit`:** its attribution line. Voices fine-tuned from Piper's
  `hifi_tts_92` base model (kathleen, alba, Jenny (Dioco), sharvard, chaowen)
  also credit NVIDIA's Hi-Fi TTS dataset (CC BY 4.0).

Piper's catalogue mixes public-domain voices with non-commercial ones, and
PlantStar ships to paying customers, so a voice is catalogued only when its
dataset license is on the allow-list (public domain, CC0, Unlicense, CC BY of
any version, CC BY-SA, Apache-2.0, and the named "Jenny (Dioco) licence") and
its lineage is clean: nothing fine-tuned from `en_US-lessac` (research-only
data), LibriTTS-R, `en_US-ryan` or `zh_CN-xiao_ya` (non-commercial data). A
voice outside the allow-list can be catalogued **held**: `doctor` flags it,
downloads and imports refuse it unless `--accept-license` is given, and the
HTTP service never speaks or downloads it. No voice in 1.0.0 is held.

`es_mx_ald` and `es_es_davefx` keep their ids but moved to their 2026 retrains
from the clean `rdh` base model. The earlier lessac-lineage files under the
same names no longer match the catalogue, so they count as not installed and
the next download replaces them. `fr_fr_siwis`, `de_de_thorsten` and
`zh_cn_huayan` (all lessac lineage) were removed in 1.0.0.

Adding a voice is [docs/ADDING_VOICES.md](https://github.com/SYSCON-International/syscon_tts/blob/main/docs/ADDING_VOICES.md):
`syscon-tts catalogue-add` checks the rules above and writes the entry.

### Choosing a voice by language

The APU knows the site's locale; it does not need a voice-id table.

```python
synthesizer.ensure(message, language="es-mx")   # -> es_mx_ald
synthesizer.ensure(message, language="zh-hant") # -> zh_cn_chaowen_medium, if installed
```

`en`/`en-us`, `es`/`es-mx`, and `zh`/`zh-hans`/`zh-hant`/`zh-Hant-TW` all
normalize to the catalogue's spelling. An installed voice wins over one that is
not; then exact locale matches win over same-language ones (a `es-MX` site
prefers Mexican Spanish but still speaks with the Castilian voice if that is
what is installed), and within a locale the catalogue's language default wins.
A language nothing can serve falls back to the default voice — on a plant
floor, an announcement in the wrong accent beats silence. Per-language defaults
are configurable:

```
SYSCON_TTS_DEFAULT_VOICES=es-es=es_es_carlfm
```

One utterance is rendered by one voice, so a message mixing two languages is
spoken by whichever voice was selected. Split the message instead.

Chinese voices also need the checked g2pW model and bert-base-chinese
tokenizer in the data directory (`SYSCON_TTS_DATA_DIR`), as the catalogue's
`chinese_support` block lists them; without them Chinese voices are unavailable
and every other language keeps working. Building a Chinese voice in-process
(`TTSEngine`, as `speak` and `benchmark` do, or the library with worker
isolation off) sets the Hugging Face variables `HF_HOME`, `HF_HUB_CACHE`,
`HF_HUB_OFFLINE` and `TRANSFORMERS_OFFLINE` for the whole process, so anything
else in that process that uses Hugging Face is switched to the checked copy and
offline from then on; it also stops that process writing `.pyc` files. Under
the HTTP service this happens in the synthesis worker only. An operator's
`TRANSFORMERS_CACHE` is not overridden: transformers 4.x reads it ahead of the
Hugging Face hub cache, so leave it unset wherever Chinese voices are spoken, or
the tokenizer is looked for there instead of in the checked copy.

### Per-deployment voices

Every site provisions its own voice set. Two ways to add one without a new
release of this package:

1. **Drop the files in.** Any `.onnx` + `.onnx.json` pair in the voices
   directory that no catalogue entry claims is discovered automatically, with
   its language read from the Piper config. This covers models from
   <https://huggingface.co/rhasspy/piper-voices> (~40 languages) and
   custom-trained ones alike.
2. **Layer a manifest.** Point `SYSCON_TTS_EXTRA_MANIFEST` at a JSON file of
   the same shape as the bundled one; new ids are added, reused ids replace the
   bundled entry. Use this when the voice should also be downloadable.
   `model_sha256` / `config_sha256` are optional but recommended: with them,
   downloads are verified before install and `doctor` re-checks the files.

Both apply to the library and the CLI only. The HTTP service ignores them and
offers the bundled catalogue alone, so every voice it serves has pinned
checksums and a recorded license.

Fetch only what a site will actually speak:

```bash
syscon-tts download-voices --language es-mx
```

> Voice ids are a durable contract — the APU stores the selected id in its
> settings table — so a released id is never renamed, only added to.

---

## Engine licensing

**Every install of syscon-tts includes Piper and espeak-ng, both
GPL-3.0-or-later.** syscon-tts depends on `piper-tts` 1.8.0 on every platform,
from [OHF-Voice/piper1-gpl](https://github.com/OHF-Voice/piper1-gpl), which
compiles espeak-ng into its wheel. There is no install without them, so
syscon-tts itself is GPL-3.0-or-later from 1.0.0.

- `piper-tts` is pinned to exactly `1.8.0`, as a plain dependency.
  `tests/test_config.py::test_piper_pin_is_1_8_0` fails if the pin changes, so
  moving it is always a deliberate change: the engine's API and its espeak-ng
  build move with it.
- Whoever distributes syscon-tts — PlantStar's TTS add-on, for one — ships the
  GPL-3.0 text and offers the corresponding source of syscon-tts, piper-tts and
  espeak-ng.
- Programs that use syscon-tts through its HTTP service
  ([docs/HTTP_API.md](https://github.com/SYSCON-International/syscon_tts/blob/main/docs/HTTP_API.md))
  exchange only JSON and WAV with it and never import it. That is how PlantStar
  keeps its own code outside the GPL.

---

## CLI

```bash
syscon-tts doctor                        # platform, Piper, model hashes + license status
syscon-tts download-voices               # fetch the catalogue (needs internet; SHA-256 verified)
syscon-tts download-voices --language es-mx   # or just one site's language
syscon-tts download-voices en_us_kristin      # or one named voice
syscon-tts list-voices                   # catalogue, install state, licenses
syscon-tts list-voices -l zh-hans        # only what serves this locale

syscon-tts export-voices es_es_davefx es_es_carlfm --output voices.tar   # for a site with no internet
syscon-tts import-voices voices.tar      # on that site: checks every file, then installs

syscon-tts speak -v en_us_kristin -o hello.wav "Hello from PlantStar"
syscon-tts speak -l es-mx -o aviso.wav "Presion de cavidad excedida en prensa 4."
syscon-tts speak -v en_gb_cori_high -f mp3 -o notice.mp3 --text-file notice.txt

syscon-tts alert "Press 4 cavity pressure exceeded."   # cache-first library path
syscon-tts alert -l es-mx "Presion de cavidad excedida en prensa 4."
syscon-tts serve --host 127.0.0.1 --port 5002          # HTTP service; needs [server] extra
syscon-tts benchmark --threads 2                       # RTF per installed voice

syscon-tts catalogue-add en_US-joe-medium --revision <commit> ...   # developers: docs/ADDING_VOICES.md

syscon-tts -V doctor --quick       # -V logs model loads (-VV adds cache decisions);
                                   # --quick skips the per-file checksum report and the worker check
```

`download-voices` and `import-voices` refuse, writing nothing, when less than
2,048 MB would stay free on the voices directory's filesystem. A voice file
whose SHA-256 does not match the catalogue counts as not installed, and the
next `download-voices` or `import-voices` replaces it. `import-voices` accepts
only catalogued voices that are not held, checks every file's size before it
unpacks anything and every file's checksum before it renames anything into
place, and refuses the whole archive if any file fails.

`alert` exits `0` on success, `1` on an error, `2` on a usage error
(argparse), and `69` (`EX_UNAVAILABLE`) when the audio has to be synthesized
and this machine cannot run Piper — so a provisioning script can tell a typo
from a broken install.

`serve` refuses a host that is not a loopback address (`127.0.0.0/8`, `::1`,
`localhost`) and exits `2`, unless `--allow-remote` is given: the service has
no authentication. It runs as one process, since voice download progress lives
there, and refuses any `--workers` other than 1 the same way.

---

## Configuration

All optional; every one has a working default.

| Variable | Default | Purpose |
|---|---|---|
| `SYSCON_TTS_MANIFEST` | bundled `data/voices.json` | Voice catalogue |
| `SYSCON_TTS_EXTRA_MANIFEST` | — | Second manifest layered over the first (ignored by the HTTP service) |
| `SYSCON_TTS_DATA_DIR` | the platform data dir (below) | Piper's download directory; Chinese voices read their g2pW model and tokenizer from it. Never the current directory |
| `SYSCON_TTS_VOICES_DIR` | `<data dir>/voices` | Where `.onnx` models live |
| `SYSCON_TTS_ALERTS_DIR` | `<data dir>/alerts` | Where alert WAVs are written |
| `SYSCON_TTS_VOICE_DISCOVERY` | `1` | Offer model files in the voices dir that no catalogue entry claims (always off in the HTTP service) |
| `SYSCON_TTS_DEFAULT_VOICE` | `en_us_libritts_high_p1422` | Voice used when none is given |
| `SYSCON_TTS_DEFAULT_VOICES` | — | Per-language defaults, `es-mx=es_mx_ald,...` |
| `SYSCON_TTS_MAX_LOADED_VOICES` | `3` | Voice models kept resident in memory |
| `SYSCON_TTS_THREADS` | unset (onnxruntime's default: one per physical core) | CPU threads per synthesis |
| `SYSCON_TTS_MAX_ALERT_CHARS` | `1000` | Max alert text length (library / `alert`) |
| `SYSCON_TTS_FILE_MODE` | `0644` | Mode for generated audio |
| `SYSCON_TTS_DIR_MODE` | `0755` | Mode for directories this package creates |
| `SYSCON_TTS_HOST` | `127.0.0.1` | HTTP service bind host; must be loopback unless `serve --allow-remote` |
| `SYSCON_TTS_PORT` | `5002` | HTTP service bind port |
| `SYSCON_TTS_MAX_CHARS` | `1000` | Max text length per `/synthesize` request; can lower the 1,000-character limit, never raise it |
| `SYSCON_TTS_MAX_CONCURRENT_SYNTHESIS` | `1` | `/synthesize` requests run at once with the in-process engine; with the worker (the service's normal case) it is always 1, and the rest get 503 `busy` |
| `SYSCON_TTS_WORKER_TIMEOUT` | `30` | Seconds before a hung synthesis worker is stopped (503 `worker_timeout`); a new worker's first request and each voice's first synthesis in it, which load the engine and the voice, get 60 |
| `SYSCON_TTS_WORKER_ISOLATION` | `1` | Synthesize in a separate worker process, so an espeak-ng crash cannot take the caller down (always on in the HTTP service) |
| `SYSCON_TTS_WORKER_USER` | — | Account a worker started as root drops to before it runs; it must be able to read the voices and data directories |

The platform data dir on Linux is `/var/lib/syscon-tts` whenever that
directory exists — even if the current user cannot write to it, since models
only need to be readable — or when it can be created; otherwise
`~/.local/share/syscon-tts` (`$XDG_DATA_HOME`). It is
`%LOCALAPPDATA%\syscon-tts` on Windows and
`~/Library/Application Support/syscon-tts` on macOS. `syscon-tts doctor`
prints the data dir it chose and why; `download-voices` into a directory the
user cannot write fails with an explicit permission error.

An embedded caller that already knows its paths should skip the environment
entirely — every setting is a constructor keyword:

```python
AlertSynthesizer(alerts_dir=..., default_voices={"es_ES": "es_es_carlfm"})
```

Keywords get the same normalization as environment variables: language keys
are normalized (`{"es-mx": ...}` becomes `es_MX`), modes may be octal strings
(`file_mode="0644"`), and integers are coerced (`port="5002"`). Constructing
`Settings(...)` directly validates the same way.

### Where the files go on an APU

PlantStar's TTS add-on installs everything under `/opt/plantstar-tts`: the
environment in `venv/`, the voices in `voices/` (the only directory the service
writes), and the Chinese support files in `data/`, which the service only
reads. Its environment file, `/etc/default/plantstar-tts`, sets
`SYSCON_TTS_VOICES_DIR` and `SYSCON_TTS_DATA_DIR` accordingly. PlantStar's own
generated audio is the APU's business: the service returns WAV bytes and never
writes an alerts directory. See [DEPLOY.md](https://github.com/SYSCON-International/syscon_tts/blob/main/DEPLOY.md).

---

## HTTP service

```bash
pip install 'syscon-tts[server]'
syscon-tts serve --host 127.0.0.1 --port 5002
```

HTTP API version 1 is the only supported way for another program to use
syscon-tts; [docs/HTTP_API.md](https://github.com/SYSCON-International/syscon_tts/blob/main/docs/HTTP_API.md)
is its contract, with every field, error code and which errors are retryable.

| Method | Path | Description |
|---|---|---|
| GET | `/health` | Whether synthesis is possible, versions, and the add-on version (`1.n`) |
| GET | `/voices` | Every catalogued voice, with install and download state (`?language=es-mx`) |
| POST | `/synthesize` | Render text (at most 1,000 characters) to WAV |
| POST | `/voices/download` | Start downloading voices in the background (202) |

```bash
curl -s -X POST http://127.0.0.1:5002/synthesize \
  -H 'Content-Type: application/json' \
  -d '{"text":"Machine 4 cycle complete.","voice":"en_us_john"}' \
  -o alert.wav
```

The service offers catalogued voices only (on-disk discovery and the overlay
manifest are off), synthesizes in an isolated worker process so an espeak-ng
fault costs one request, and binds to loopback only.

---

## Development

```bash
git clone https://github.com/SYSCON-International/syscon_tts.git
cd syscon_tts
python -m venv .venv && . .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest
```

The test suite passes on Linux, Windows and macOS with no voice models:
Piper is replaced by a stand-in wherever a test would synthesize. See
[CONTRIBUTING.md](https://github.com/SYSCON-International/syscon_tts/blob/main/CONTRIBUTING.md).

---

## Documentation

- [docs/HTTP_API.md](https://github.com/SYSCON-International/syscon_tts/blob/main/docs/HTTP_API.md)
  — HTTP API version 1, the contract PlantStar programs against.
- [DEPLOY.md](https://github.com/SYSCON-International/syscon_tts/blob/main/DEPLOY.md)
  — running the service, voices online and offline, Chinese support, tuning.
- [docs/ADDING_VOICES.md](https://github.com/SYSCON-International/syscon_tts/blob/main/docs/ADDING_VOICES.md)
  — adding a voice to the catalogue with `catalogue-add`.
- [docs/ARCHITECTURE.md](https://github.com/SYSCON-International/syscon_tts/blob/main/docs/ARCHITECTURE.md)
  — module layout, design decisions, operations, troubleshooting.
- [CHANGELOG.md](https://github.com/SYSCON-International/syscon_tts/blob/main/CHANGELOG.md)
  — what changed in each release, and what an integrator has to act on.

---

## Performance

Piper runs on CPU, so throughput depends on the host. Measure on the target:

```bash
syscon-tts benchmark               # per-voice cold load, memory, RTF, latency
syscon-tts benchmark --threads 2   # the same, with synthesis capped at 2 threads
```

It reports the **real-time factor** (RTF = synthesis time ÷ audio seconds) for
short/medium/long messages. Record results with
[docs/bench-results-template.md](https://github.com/SYSCON-International/syscon_tts/blob/main/docs/bench-results-template.md)
and use them to pick voices: a `medium` model renders several times faster
than a `high` one on a weak CPU.

By default each synthesis uses one onnxruntime thread per physical core, which
saturates the CPU for the length of the utterance. On a host with other work
to do, cap it with `SYSCON_TTS_THREADS` (or `threads=` as a constructor
keyword).

Expect roughly **139 MB** resident per loaded `medium` voice once it has
rendered (the model plus onnxruntime's inference arena, allocated on first
synthesis), and more for a `high` voice; models stay in memory after first use
to avoid reload latency. With worker isolation on (always, in the HTTP
service), that memory lives in the worker process — see DEPLOY.md, "Tuning",
for sizing a host.

## License

Copyright (c) 2026 Syscon International, Inc.

syscon-tts is free software: you can redistribute it and/or modify it under
the terms of the GNU General Public License as published by the Free Software
Foundation, either version 3 of the License, or (at your option) any later
version. It is distributed in the hope that it will be useful, but WITHOUT ANY
WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A
PARTICULAR PURPOSE. See
[LICENSE](https://github.com/SYSCON-International/syscon_tts/blob/main/LICENSE)
for the full text.

This applies from 1.0.0, because every install includes Piper and espeak-ng
(GPL-3.0-or-later; see
[Engine licensing](https://github.com/SYSCON-International/syscon_tts/blob/main/README.md#engine-licensing)).
Releases up to and including 0.1.4 were published under the MIT License and
remain available under it.
