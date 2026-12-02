# Adding Voices

How a developer adds a Piper voice to syscon-tts's catalogue,
`src/syscon_tts/data/voices.json`, and gets it to sites. The catalogue is the
only voice list PlantStar uses: its HTTP service offers catalogued voices and
nothing else.

Entries are written by `syscon-tts catalogue-add`, never by hand; removing a
voice is the one exception (see *Removing a Voice*). The command
downloads the voice at a pinned commit, checks it against the rules below,
records its checksums, sizes, license, lineage and credit, and prints a
summary for the pull request.

## The Rules a Voice Must Pass

`catalogue-add` reads the voice's `MODEL_CARD` and refuses a voice that breaks
any of these:

| Rule | Passes | Refused |
|---|---|---|
| Dataset license | public domain, CC0, Unlicense, CC BY (any version, 3.0 and national ports included), CC BY-SA, Apache-2.0, and the named "Jenny (Dioco) licence" | anything else, such as CC BY-NC, CC BY-ND, "Unknown" or "See URL" (except the Jenny dataset) |
| Lineage (what it was fine-tuned from), traced to its origin | a chain that ends in a voice trained from scratch, such as the `rdh` and `hifi_tts_92` base models | `en_US-lessac` (research-only data), LibriTTS-R, `en_US-ryan` and `zh_CN-xiao_ya` (non-commercial data) anywhere in the chain |
| Piper version | "Requires Piper X or higher" with X at most the pinned engine, piper-tts 1.8.0 | a voice that needs a newer Piper |

**The lineage is traced transitively.** When a card says the model was
fine-tuned from another piper-voices voice, `catalogue-add` reads that voice's
card at the same commit, and so on, until it reaches a voice trained from
scratch. The c10ece1 `es_MX-ald-medium` card, for example, names only davefx,
and davefx's card names lessac, so that file is refused. The summary prints the
chain it followed.

A lineage that cannot be traced (the card states none, or names a base that is
not in piper-voices, such as "an unreleased voice") is **held** with the reason
in its `notes`. When someone has reviewed it, `--lineage-cleared "<who and why>"`
writes the entry unheld and records that reason; it never clears a refused
lineage.

A license off the allow-list is not the end of the road either: pass
`--license-review-required` and the voice is catalogued **held**. A held voice
is listed with its reason but is never downloaded, imported or spoken until
someone with `--accept-license` (on the command line) or a later release clears
it. A refused lineage or a too-new Piper cannot be held: those voices are never
catalogued.

**Credits.** Every entry carries a credit line, which the Open-Source Licenses
page and the add-on's licence folder are built from. A voice fine-tuned from a
base model whose dataset is CC BY also credits that dataset.
`catalogue-add` knows one such base today: Piper's `hifi_tts_92`, trained on
NVIDIA's Hi-Fi Multi-Speaker English TTS Dataset (CC BY 4.0). A new CC BY base
model needs an entry in `_INHERITED_CREDITS` in `src/syscon_tts/catalogue.py`
before voices built on it are added.

**The Jenny (Dioco) licence** requires the voice to be called "Jenny (Dioco)"
wherever it is listed, and a credit in the software. `catalogue-add` names it
that way and refuses a `--name` that drops it.

## Step by Step

### 1. Find the Voice and Read Its Model Card

Browse <https://huggingface.co/rhasspy/piper-voices>. A voice lives at
`<language>/<locale>/<name>/<quality>/`, for example
`en/en_US/kathleen/medium/`, with its `.onnx` model, `.onnx.json` config and
`MODEL_CARD`. Its key is `<locale>-<name>-<quality>`: `en_US-kathleen-medium`.

Read the `MODEL_CARD`: the dataset URL and license, the "Training" section
(what it was trained or fine-tuned from, and the cards of the voices it names),
and any "Requires Piper" line. Note
the commit you are reading: the history page of the voice's folder shows it.
Always use a full 40-character commit, never `main`: a voice's config can
change on `main`, and a checksum is valid only for the commit it was taken at.

### 2. Vet the License, the Lineage and the Piper Version

Check them against the rules above before running anything, following the
lineage through every voice it names to one trained from scratch. When a voice
needs a license the allow-list does not name, or a new custom license, it needs
legal sign-off: record the sign-off (who, when, what it covers) in the voice's
pull request, add the voice held with `--license-review-required`, and clear it
in a later change once legal has answered. A lineage you cannot trace needs the
same care: record who reviewed it and why it is clean, and pass that as
`--lineage-cleared`, or leave the voice held.

### 3. Run `catalogue-add` at a Pinned Commit

From an editable install of this repository (`pip install -e '.[dev]'`), so the
command writes the source tree's `voices.json`:

```bash
syscon-tts catalogue-add en_US-kathleen-medium \
    --revision 4a409e3cbfd0a189930b38f127a38e107677e8ac \
    --name Kathleen --gender female
```

The options that shape the entry. Each flag left out keeps the value of the
entry being re-pinned, if there is one; otherwise the default in the table
applies:

| Option | Effect |
|---|---|
| `--review-status approved\|unverified` | `approved` is shown to sites as "Recommended", `unverified` as "Not yet reviewed" (the default). `rejected` is refused: a rejected voice is never catalogued |
| `--shown-by-default` / `--no-shown-by-default` | sites list the voice without turning it on (the default for a new voice that does not come from a voice review); hidden, a site turns it on under More Voices |
| `--language-default` / `--no-language-default` | the voice spoken for its language when a site has chosen none; it must also be shown by default, and it takes the flag from the language's previous default. Every write must leave each language it touches with exactly one default, so the first voice of a language is its default |
| `--id` | the catalogue id; by default the key in lower case with `_` for `-` (`en_us_kathleen_medium`). Reuse an existing id only to re-pin that voice (below) |
| `--name`, `--gender` | the display name is `<name> - <language>, <gender>`, as in "Kathleen - US English, female". When the catalogue holds the voice in more than one quality, each says which, as in "Cori (high) - UK English, female", and the earlier entries are renamed to match |
| `--lineage-cleared` | records a person's review of a lineage that cannot be traced, so the voice is not held |
| `--dataset-credit` | how the credit line names the dataset, when the URL alone is not enough |
| `--notes` | notes for reviewers, kept in the entry |
| `--download-dir` | keep the downloaded files (for listening in step 5); otherwise they go to a temporary directory |
| `--catalogue` | write another `voices.json` instead of the source tree's |

`catalogue-add` refuses a file name that another entry already pins to a
different checksum, so two entries can never disagree about one file.

**Re-pinning a voice.** Ids are a durable contract: PlantStar stores the
selected id. To move a voice to a new file (a clean retrain, say), run
`catalogue-add` with the new key and revision and `--id <the existing id>`: the
entry is replaced in place, keeping its review status, listing and
language-default flags unless you give them. On every site the old file then
counts as not installed, because its checksum no longer matches, and the next
download or import replaces it.

### 4. Choose Speaker Ids for Multi-Speaker Models

A multi-speaker model (libritts-high has 904 speakers, sharvard 2) gets one
entry per offered speaker. They share one model file, which loads once.

- **By hand:** pass `--speaker-id <n>`, once per speaker. The speaker's name
  comes from the model's `speaker_id_map` and becomes part of its id and name:
  `es_es_sharvard_medium_m`, "Sharvard M - Spanish (Spain), male".
- **From a voice review:** pass `--from-review voice_selection.json`, the file
  the voice review tool's `finalize` step writes: an `offered` list of
  speakers, each with `speaker_id`, `speaker_name`, `review_status` and
  `is_shown_by_default`, and a `default_speaker_name`. Every offered speaker
  becomes one entry with its speaker id,
  review status and shown-by-default flag, and `--language-default` marks the
  review's default speaker. Each id uses the LibriTTS reader name, as in
  `en_us_libritts_high_p1422`, never the speaker index, so a retrain that
  renumbers speakers keeps every stored id. `catalogue-add` checks each reader
  name against the model's own speaker map, and a later review replaces the
  model's whole set: speakers it no longer offers are removed.

```bash
syscon-tts catalogue-add en_US-libritts-high \
    --revision c10ece1aade47bb51c153c893d14e5bf8e5b7117 \
    --from-review voice_selection.json --language-default --name LibriTTS \
    --dataset-credit "LibriTTS (Zen et al.), built from LibriVox recordings"
```

### 5. Load the Voice and Listen on Piper 1.8.0

Install the downloaded files into a scratch voices directory and render the
sample sentence with the pinned engine:

```bash
SYSCON_TTS_VOICES_DIR=/tmp/voices syscon-tts download-voices en_us_kathleen_medium
SYSCON_TTS_VOICES_DIR=/tmp/voices syscon-tts speak -v en_us_kathleen_medium \
    -o kathleen.wav "Attention. Injection Press 12 is down for a mold change, 15 minutes."
```

Listen through a plant PA speaker, or a desk speaker at plant volume, not
headphones. A Chinese voice also needs the checked g2pW model and tokenizer in
the data directory (`SYSCON_TTS_DATA_DIR`), as the `chinese_support` block of
the catalogue lists them.

### 6. Open the Pull Request With the Summary

`catalogue-add` prints a summary: the key and commit, the license, the lineage,
the Piper version the card asks for, both files with their sizes and
checksums, and every entry written. Paste it into the pull request, with any
legal sign-off from step 2. CI runs the catalogue integrity tests in
`tests/test_voices.py`: every entry pinned with sizes and checksums, a review
status, an allowed license and a credit; exactly one language default per
language; and no refused lineage.

### 7. Release syscon-tts

A catalogue change ships in a syscon-tts release: bump
`src/syscon_tts/_version.py`, add a CHANGELOG entry that names the voices
added, re-pinned or removed, and release as CONTRIBUTING.md describes.

### 8. Get the Voice to Sites

- **With the PlantStar TTS add-on.** Rebuild the add-on against the new
  syscon-tts release (deb_package_maker `DOCS/TTS_ADDON.md`). Voices for the
  languages the add-on carries ship inside it; the rest are downloaded from
  the Voice panel (Download Missing Voices).
- **For a site with no internet.** On any machine with internet and the same
  syscon-tts release:

  ```bash
  syscon-tts export-voices en_us_kathleen_medium es_es_carlfm --output voices.tar
  ```

  Copy `voices.tar` to the APU and run `plantstar_tts_import_voices voices.tar`,
  which runs `syscon-tts import-voices` as the `syscon-tts` account. The import
  accepts only catalogued, not-held voices whose files match their checksums,
  refuses the whole archive otherwise, and checks before unpacking that 2 GB
  stays free. The running service lists the voices at once.

## Removing a Voice

`catalogue-add` has no remove command. It removes entries in one case only: a
`--from-review` run replaces a multi-speaker model's whole set, so a speaker
the new review no longer offers is removed (step 4). Removing any other voice
is the one change made to `voices.json` by hand, in a release's pull request:

1. Delete the voice's entry, or each of its speakers' entries, and change
   nothing else in the file.
2. If it was its language's default, give the default to another voice with
   the tool: re-pin that voice at the commit it is already pinned to,
   `syscon-tts catalogue-add <its key> --revision <that commit> --id <its id>
   --language-default`. Its files and checksums stay as they are.
3. Run the catalogue integrity tests in `tests/test_voices.py`; they check
   every remaining entry and that each language keeps exactly one default. A
   released id also moves from the released set to the retired one in
   `test_bundled_manifest_ids_are_stable_and_well_formed`.

Removing an id breaks every site that stored it, so the CHANGELOG lists it
under "Integrators must act". The service no longer offers or speaks the id,
and its files stay in the voices directory until someone deletes them.
