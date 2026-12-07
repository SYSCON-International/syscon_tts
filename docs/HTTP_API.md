# Syscon TTS HTTP API, version 1

The HTTP service is the only supported way for another program to use
syscon-tts. PlantStar calls it over the loopback interface and never imports
the package: the two are separate programs that exchange JSON requests and
JSON or WAV replies, nothing else.

- **Started by:** `syscon-tts serve` (needs the `[server]` extra). PlantStar's
  add-on runs it as `syscon-tts serve --host 127.0.0.1 --port 5002`.
- **Version:** `api_version` 1, reported by `GET /health`. A change that breaks
  a caller raises it; new fields and new error codes do not.
- **Authentication:** none. The service binds to loopback only, so any local
  process can call it and nothing off the machine can (see *Binding*).
- **Encoding:** request and error bodies are UTF-8 JSON. Unknown request
  fields are ignored.

## Binding

`syscon-tts serve` refuses a `--host` (or `SYSCON_TTS_HOST`) that is not a
loopback address (`127.0.0.0/8`, `::1` or `localhost`) and exits with status
2, unless `--allow-remote` is given. The service has no authentication, so
binding it anywhere else exposes synthesis and voice downloads to the network.

## What the Service Knows About

The service offers exactly the voices in its bundled catalogue,
`syscon_tts/data/voices.json`. Two library features are off in the service:

- **On-disk discovery.** A model file dropped into the voices directory that no
  catalogue entry names is ignored.
- **The overlay manifest.** `SYSCON_TTS_EXTRA_MANIFEST` is ignored, with a
  warning in the log.

So every voice id a caller sees is a catalogue id, with pinned checksums and a
recorded license.

Install state is read from the voices directory on every request, so
`GET /health` and `GET /voices` reflect a download or an offline import as soon
as it finishes, with no restart. A voice is **installed** only when both of its
files are present and match their catalogue SHA-256: a file left over from an
earlier pin under the same name counts as not installed. Hashes are cached by
file size, modification time, inode and change time; every installed voice is
hashed once when the service starts, and a file the service downloads is not
read again to check it. A file an offline import installs is hashed once, by
the first request that checks it, so the first `GET /health` or `GET /voices`
after a large import can be slow. The synthesis worker hashes a model once
when it first loads it, and reloads a model it already loaded when its file is
replaced.

## Errors

Every error reply is a JSON object with two string fields:

```json
{"code": "voice_not_installed", "detail": "Voice 'es_es_davefx' is not installed: /opt/plantstar-tts/voices/es_ES-davefx-medium.onnx is missing. Run 'syscon-tts download-voices es_es_davefx' to fetch it."}
```

`code` is stable and meant for programs; `detail` is a sentence for a log or an
operator and may change. A caller branches on the HTTP status and `code`, never
on `detail`.

| Status | `code` | Returned by | Meaning | Retryable |
|---|---|---|---|:--:|
| 400 | `empty_text` | `/synthesize` | `text` is empty or only whitespace | no |
| 404 | `unknown_voice` | `/synthesize` | `voice` is not a catalogue id | no |
| 404 | `not_found` | any | no such path | no |
| 405 | `method_not_allowed` | any | wrong HTTP method for the path | no |
| 409 | `unknown_voice` | `/voices/download` | one or more `voice_ids` are not catalogue ids; nothing was queued | no |
| 409 | `voice_held` | `/synthesize`, `/voices/download` | the voice is held for license review (`requires_license_review`); the service never speaks or downloads it | no |
| 409 | `voice_not_installed` | `/synthesize` | the voice's model files are not in the voices directory, or do not match their catalogue checksums | no |
| 409 | `voice_unavailable` | `/synthesize` | the voice is installed but cannot be spoken on this host; `detail` gives the reason, as `unavailable_reason` in `/voices` does | no |
| 413 | `text_too_long` | `/synthesize` | `text` is longer than 1,000 characters (`SYSCON_TTS_MAX_CHARS` can lower that limit, never raise it) and no other field is invalid | no |
| 413 | `request_too_large` | any | the request body is larger than 65,536 bytes, whether its `Content-Length` says so or the bytes that arrive do; it is refused before the rest is read | no |
| 422 | `invalid_request` | any | the body is not valid JSON, a field has the wrong type, a number is out of range, or `voice_ids` names more than 1,000 ids | no |
| 500 | `synthesis_failed` | `/synthesize` | Piper raised while loading the model or rendering | no |
| 500 | `internal_error` | any | an unexpected fault in the service | no |
| 501 | `synthesis_unavailable` | `/synthesize` | Piper cannot be loaded on this host, or the synthesis worker cannot be started as configured (`SYSCON_TTS_WORKER_USER` names an account that does not exist) | no |
| 503 | `busy` | `/synthesize` | another synthesis is running; carries `Retry-After: 1` | **yes** |
| 503 | `worker_crashed` | `/synthesize` | the synthesis worker process died during this request (for example an espeak-ng fault), or could not be started; the service survived it and the next request gets a fresh worker | **yes** |
| 503 | `worker_timeout` | `/synthesize` | the synthesis worker did not answer in time and was stopped: within 60 seconds (or `SYSCON_TTS_WORKER_TIMEOUT`, if longer) for the first request a newly started worker answers and for a voice's first synthesis in that worker, within `SYSCON_TTS_WORKER_TIMEOUT` seconds otherwise | **yes** |
| 507 | `insufficient_disk_space` | `/voices/download` | the download would leave less than 2,048 MB free on the voices directory's filesystem; nothing was queued. `detail` is "Not enough disk space to download {voices}: {needed} MB is needed, {free} MB is free, and 2048 MB must stay free." | no |

**Retryable** means the same request may succeed if it is sent again. The
retryable codes are exactly `busy`, `worker_crashed` and `worker_timeout`, all
with status 503. Retry at most once: text that crashed or hung the worker once
usually does so again. Every other error is final for that request.

## `GET /health`

Liveness and readiness. Always answers 200 while the service is running; the
body says whether synthesis is possible.

```json
{
  "status": "ok",
  "unavailable_reason": null,
  "api_version": 1,
  "addon_version": 1,
  "addon_minor_version": 2,
  "syscon_tts_version": "1.1.0",
  "piper_tts_version": "1.8.0",
  "engine_license": "GPL-3.0-or-later",
  "voices_total": 60,
  "voices_installed": 51
}
```

| Field | Type | Meaning |
|---|---|---|
| `status` | `"ok"` or `"unavailable"` | `"ok"` only when synthesis is possible: Piper and its compiled espeak-ng load, and at least one installed voice is neither held for license review nor unavailable |
| `unavailable_reason` | string or null | why `status` is `"unavailable"`; null when it is `"ok"`. When every installed voice is unavailable for the same reason (Chinese support missing, say), that reason |
| `api_version` | integer | `1`. Kept for diagnosis; a caller checks the add-on version, not this |
| `addon_version` | integer | the first number of the PlantStar TTS add-on's version `1.n`, read from the `addon.json` beside the service's own environment (the parent of the running interpreter's `sys.prefix`). **The key is absent** when syscon-tts was installed with pip rather than from the add-on, or when that `addon.json` cannot be read or its `addon_version` is not a whole number of 0 or more |
| `addon_minor_version` | integer | the second number, `n`, of the add-on's version `1.n`, 0 or more, read from the same `addon.json`. **The key is absent** whenever `addon_version` is, when `addon.json` has none (every add-on built before the `1.n` numbering), and when it is not a whole number of 0 or more (logged as a warning). syscon-tts 1.0.0 never reports it. A caller that finds `addon_version` without this key reads the second number as 0, so `1.0` |
| `syscon_tts_version` | string | the installed syscon-tts version |
| `piper_tts_version` | string or null | the installed piper-tts version; null when it is not installed |
| `engine_license` | string | `"GPL-3.0-or-later"` |
| `voices_total` | integer | catalogue entries |
| `voices_installed` | integer | catalogue entries that are installed: both files present and matching their catalogue checksums |

## `GET /voices`

Every catalogue voice, in catalogue order. `?language=es-mx` narrows the list to
that language: the locale's own voices first, then the language's other
locales (es_MX, then es_ES).

```json
{
  "default_voice": "en_us_libritts_high_p1422",
  "voices": [
    {
      "id": "en_us_kristin",
      "language": "en_US",
      "name": "Kristin - US English, female",
      "license": "public domain",
      "lineage": "Trained from scratch on medium quality settings for 2000 epochs.",
      "requires_license_review": false,
      "speaker_id": null,
      "review_status": "unverified",
      "is_shown_by_default": true,
      "is_language_default": false,
      "is_installed": true,
      "unavailable_reason": null,
      "download_status": "installed",
      "download_error": null
    }
  ]
}
```

| Field | Type | Meaning |
|---|---|---|
| `id` | string | the catalogue id. Ids are never renamed once released |
| `language` | string | locale in `ll_RR` form, e.g. `es_MX` |
| `name` | string | display name; a license may require it verbatim (e.g. "Jenny (Dioco)") |
| `license` | string | the upstream dataset license |
| `lineage` | string | the model card's statement of how the model was trained: "Trained from scratch …", or what it was fine-tuned from. The catalogue traces every fine-tune back to a voice trained from scratch and contains no voice with a lessac, LibriTTS-R, ryan or xiao_ya lineage. A lineage that cannot be traced holds the voice unless a person has reviewed it, which the entry records |
| `requires_license_review` | boolean | true for a held voice: the service never speaks or downloads it |
| `speaker_id` | integer or null | the speaker within a multi-speaker model; null for a single-speaker voice |
| `review_status` | `"approved"` or `"unverified"` | `"approved"` is recommended; `"unverified"` is shown as "Not yet reviewed". Rejected voices are never catalogued |
| `is_shown_by_default` | boolean | the voice appears in a site's voice list without being turned on |
| `is_language_default` | boolean | the voice spoken for its language when the site has not chosen one |
| `is_installed` | boolean | both of its files are in the voices directory and match their catalogue checksums |
| `unavailable_reason` | string or null | null when the voice can be spoken once installed. Otherwise why it cannot: held for license review, Piper cannot be loaded, or (for a Chinese voice) a file of the shipped g2pW model or tokenizer is missing, is not listed in the catalogue, or does not match its catalogue checksum. Chinese voices read the tokenizer only from that checked copy, with Hugging Face's network access off |
| `download_status` | string | one of `not_downloaded`, `queued`, `downloading`, `installed` and `failed` (see below) |
| `download_error` | string or null | why the last download of this voice failed; null unless `download_status` is `failed` |

`download_status` is `queued` or `downloading` while a download this service
process started is pending or running; otherwise `installed` when the voice is
installed (see *What the Service Knows About*), `failed` when the last download
failed and the voice is still not installed, and `not_downloaded` when it is not
installed and no download was attempted.
Download state lives in the service process: it starts empty when the service
starts, so run the service as a single process (the default).

## `POST /synthesize`

Renders text to a WAV file. There is no MP3.

```json
{"text": "Machine 7 is down.", "voice": "en_us_kristin", "speed": 1.0}
```

| Field | Type | Default | Meaning |
|---|---|---|---|
| `text` | string | required | at most 1,000 characters (413 `text_too_long` past that), not blank |
| `voice` | string | the service's default voice | a catalogue id |
| `language` | string | none | used only when `voice` is absent: picks the catalogue's voice for this locale, falling back to the default voice |
| `speed` | number | `1.0` | 0.5 to 2.0 inclusive; 2.0 speaks twice as fast |
| `sentence_silence` | number | `0.2` | seconds of silence between sentences, 0 to 1 inclusive |

On success: status 200, `Content-Type: audio/wav`, the WAV bytes as the body
(16-bit mono PCM at the voice's sample rate), and an `X-Voice` header naming
the voice that spoke. Errors: `empty_text`, `unknown_voice`, `voice_held`,
`voice_not_installed`, `voice_unavailable`, `text_too_long`,
`invalid_request`, `synthesis_failed`, `synthesis_unavailable`, and the
retryable `busy`, `worker_crashed` and `worker_timeout`.

Synthesis always runs in a separate worker process (`SYSCON_TTS_WORKER_ISOLATION=0`
is ignored by the service, with a warning), so a native fault in espeak-ng ends
that request with `worker_crashed` and never takes the service down. The worker
renders one request at a time, and a request that arrives meanwhile gets `busy`
at once rather than queueing. A worker that hangs is stopped after
`SYSCON_TTS_WORKER_TIMEOUT` seconds (30 by default; PlantStar's add-on sets
20), so a caller's own timeout should be longer than that.

The first request a newly started worker answers (after the service starts, or
after a crash or a timeout replaced the worker) also loads the engine: Piper
and onnxruntime. A voice's first synthesis in that worker loads the voice: the
model's checksum, and for a Chinese voice the g2pW model and tokenizer. So does
the first synthesis with a voice the worker dropped to keep at most
`SYSCON_TTS_MAX_LOADED_VOICES` loaded. Such a request is given 60 seconds
instead (or `SYSCON_TTS_WORKER_TIMEOUT`, if that is longer). A caller
that gives up sooner does not stop the load: the service finishes it, answers
`busy` meanwhile, and the next request finds the worker ready.

## `POST /voices/download`

Starts downloading voices in the background.

```json
{"voice_ids": ["es_es_davefx", "es_es_carlfm"]}
```

Before anything is queued, every id is checked, and the whole request is
refused when any check fails:

1. an id that is not in the catalogue: 409 `unknown_voice`;
2. a voice held for license review: 409 `voice_held`;
3. a download that would leave too little free space in the voices
   directory's filesystem: 507 `insufficient_disk_space`.

Otherwise the service answers 202 and downloads in the background, one voice at
a time, each file checked against its catalogue SHA-256 before it is renamed
into the voices directory:

```json
{"voices": [{"id": "es_es_davefx", "download_status": "queued"},
            {"id": "es_es_carlfm", "download_status": "installed"}]}
```

A voice that is already installed, queued or downloading is reported with that
status and not queued again. An empty `voice_ids` list is accepted and queues
nothing; a list of more than 1,000 ids is 422 `invalid_request`. A download
stops, and installs nothing, if the server sends more bytes than the catalogue
records for the file. Progress and failures appear in `GET /voices`
(`download_status`, `download_error`).

## `GET /`

Service information for a person at a terminal: the service name, versions,
`api_version`, the default voice and the endpoint list. Not part of the
contract a program should rely on.

## Calling It From Another Program

- Check `GET /health` before relying on the service, and treat a refused
  connection, a timeout or `status` other than `"ok"` as unavailable.
- Use short timeouts for `/health` and `/voices` (PlantStar uses 2 seconds) and
  a `/synthesize` timeout longer than the service's worker timeout. The first
  `/synthesize` after the service starts, and the first with each voice, may
  take up to 60 seconds; giving up on it early still leaves the worker loaded
  for the next request.
- Read voices from `GET /voices` rather than keeping a copy of the catalogue:
  a syscon-tts upgrade can add voices, and the service decides what is
  installed.
- Retry only the retryable codes, at most once.
