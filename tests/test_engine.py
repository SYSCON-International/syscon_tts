"""Engine tests against a stand-in for Piper's 1.8.0 API, with no real runtime or models.

They cover the model cache, thread safety, WAV assembly and the Chinese guards.
"""

import io
import json
import sys
import threading
import time
import types
import wave
from pathlib import Path

import pytest

from syscon_tts.config import default_data_dir
from syscon_tts.engine import TTSEngine
from syscon_tts.voices import VoiceRegistry, VoiceUnavailableError

VOICE_IDS = ["v1", "v2", "v3", "v4"]

#: Sample rate of the fake voices, and frames of audio per fake sentence.
FAKE_SAMPLE_RATE = 22050
FRAMES_PER_SENTENCE = 16
#: One fake sentence: a non-silent 16-bit sample, repeated.
SENTENCE_FRAMES = b"\x01\x00" * FRAMES_PER_SENTENCE


class FakeSynthesisConfig:
    """Stand-in for piper.SynthesisConfig (1.8.0): records what it was given."""

    def __init__(self, speaker_id=None, length_scale=None, noise_scale=None,
                 noise_w_scale=None, normalize_audio=True, volume=1.0):
        self.speaker_id = speaker_id
        self.length_scale = length_scale


class FakeAudioChunk:
    """Stand-in for piper.AudioChunk: one sentence of 16-bit mono audio."""

    sample_rate = FAKE_SAMPLE_RATE
    sample_width = 2
    sample_channels = 1
    audio_int16_bytes = SENTENCE_FRAMES


class FakePiperVoice:
    """Stand-in for piper.PiperVoice (1.8.0): one chunk per '.'-ended sentence."""

    #: Bumped on every load, so tests can see cache hits and evictions.
    loads = 0
    #: Highest number of threads inside synthesize() at once, across instances.
    peak_concurrency = 0
    _in_flight = 0
    _counter_lock = threading.Lock()
    #: The SynthesisConfig of the most recent synthesize() call.
    last_syn_config = None

    def __init__(self, session, config, espeak_data_dir=None, download_dir=None):
        FakePiperVoice.loads += 1
        self.session = session
        self.config = config
        self.download_dir = download_dir

    def synthesize(self, text, syn_config=None, include_alignments=False):
        FakePiperVoice.last_syn_config = syn_config
        with FakePiperVoice._counter_lock:
            FakePiperVoice._in_flight += 1
            FakePiperVoice.peak_concurrency = max(
                FakePiperVoice.peak_concurrency, FakePiperVoice._in_flight
            )
        try:
            # Long enough that overlapping calls would be observed if the lock
            # were missing, short enough to keep the suite fast.
            time.sleep(0.02)
            for sentence in text.split("."):
                if sentence.strip():
                    yield FakeAudioChunk()
        finally:
            with FakePiperVoice._counter_lock:
                FakePiperVoice._in_flight -= 1


def _fake_config_from_dict(config_dictionary):
    """Stand-in for PiperConfig.from_dict: the fields the engine reads."""
    inference = config_dictionary.get("inference", {})
    return types.SimpleNamespace(
        sample_rate=config_dictionary.get("audio", {}).get("sample_rate", FAKE_SAMPLE_RATE),
        length_scale=inference.get("length_scale", 1.0),
    )


class FakeSessionOptions:
    def __init__(self):
        self.intra_op_num_threads = 0
        self.inter_op_num_threads = 0


class FakeInferenceSession:
    def __init__(self, model_path, sess_options=None, providers=None):
        self.model_path = model_path
        self.sess_options = sess_options
        self.providers = providers


class FakeChineseModule(types.ModuleType):
    """Stand-in for piper.phonemize_chinese, whose download_model fetches g2pW."""

    def __init__(self):
        super().__init__("piper.phonemize_chinese")
        self.download_attempts = []
        self.download_model = self._downloading_model

    def _downloading_model(self, model_dir):
        self.download_attempts.append(model_dir)


@pytest.fixture
def fake_piper(monkeypatch):
    """Stand-ins for piper 1.8.0, its submodules and onnxruntime.

    The engine builds its own onnxruntime session (for thread caps), so that is replaced too.
    """
    FakePiperVoice.loads = 0
    FakePiperVoice.peak_concurrency = 0
    FakePiperVoice._in_flight = 0
    FakePiperVoice.last_syn_config = None
    piper = types.ModuleType("piper")
    piper.PiperVoice = FakePiperVoice
    piper.SynthesisConfig = FakeSynthesisConfig
    piper_config = types.ModuleType("piper.config")
    piper_config.PiperConfig = types.SimpleNamespace(from_dict=_fake_config_from_dict)
    piper.config = piper_config
    piper_chinese = FakeChineseModule()
    piper.phonemize_chinese = piper_chinese
    ort = types.ModuleType("onnxruntime")
    ort.SessionOptions = FakeSessionOptions
    ort.InferenceSession = FakeInferenceSession
    monkeypatch.setitem(sys.modules, "piper", piper)
    monkeypatch.setitem(sys.modules, "piper.config", piper_config)
    monkeypatch.setitem(sys.modules, "piper.phonemize_chinese", piper_chinese)
    monkeypatch.setitem(sys.modules, "onnxruntime", ort)
    return FakePiperVoice


def _entry(voice_id, model=None, **overrides):
    """A catalogue entry for a fake installed voice."""
    model = model or voice_id
    entry = {
        "id": voice_id,
        "name": voice_id,
        "language": "en_US",
        "gender": "unspecified",
        "model": f"{model}.onnx",
        "config": f"{model}.onnx.json",
        "license": "public domain",
    }
    entry.update(overrides)
    return entry


def _registry(tmp_path, entries, configs=None, chinese_support=None):
    """Install every entry's files and build a registry over them."""
    configs = configs or {}
    voices_dir = tmp_path / "voices"
    voices_dir.mkdir(exist_ok=True)
    for entry in entries:
        (voices_dir / entry["model"]).write_bytes(b"model")
        config = configs.get(entry["model"], {})
        (voices_dir / entry["config"]).write_text(json.dumps(config), encoding="utf-8")
    content = {"voices": entries}
    if chinese_support is not None:
        content["chinese_support"] = chinese_support
    manifest = tmp_path / "voices.json"
    manifest.write_text(json.dumps(content), encoding="utf-8")
    return VoiceRegistry.from_manifest(manifest, voices_dir)


@pytest.fixture
def registry(tmp_path):
    """Four installed voices, so eviction has something to evict."""
    return _registry(tmp_path, [_entry(voice_id) for voice_id in VOICE_IDS])


def _resident(engine, registry, voice_id):
    """The loaded Piper voice behind ``voice_id``."""
    return engine._cached(registry.get(voice_id).model)


def _frames(wav_bytes):
    """The PCM frames of a WAV, and its frame rate."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wav_file:
        return wav_file.readframes(wav_file.getnframes()), wav_file.getframerate()


def test_model_is_loaded_once_and_reused(fake_piper, registry):
    engine = TTSEngine(registry)
    engine.synthesize_wav("hello", "v1")
    engine.synthesize_wav("again", "v1")
    assert fake_piper.loads == 1


def test_cache_is_bounded(fake_piper, registry):
    # Each medium model is ~60 MB resident; an unbounded cache on a
    # multilingual site quietly eats an APU's memory.
    engine = TTSEngine(registry, max_loaded_voices=2)
    for voice_id in VOICE_IDS:
        engine.synthesize_wav("hello", voice_id)
    assert engine.loaded_voice_ids() == ["v3", "v4"]
    assert fake_piper.loads == 4


def test_eviction_is_least_recently_used(fake_piper, registry):
    engine = TTSEngine(registry, max_loaded_voices=2)
    engine.synthesize_wav("hello", "v1")
    engine.synthesize_wav("hello", "v2")
    engine.synthesize_wav("hello", "v1")  # v1 is now the most recent
    engine.synthesize_wav("hello", "v3")  # so v2 is the one to drop
    assert engine.loaded_voice_ids() == ["v1", "v3"]


def test_preload_warms_the_model(fake_piper, registry):
    engine = TTSEngine(registry)
    engine.preload("v1")
    assert engine.loaded_voice_ids() == ["v1"]
    engine.synthesize_wav("hello", "v1")
    assert fake_piper.loads == 1


def test_synthesis_on_one_voice_is_serialized(fake_piper, registry):
    # The APU calls this from a thread pool. Concurrent use of a single
    # PiperVoice has no documented guarantee, and parallel CPU burn is not a
    # win on a box that also runs the plant.
    engine = TTSEngine(registry)
    errors = []

    def speak():
        try:
            engine.synthesize_wav("hello", "v1")
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(exc)

    threads = [threading.Thread(target=speak) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert fake_piper.peak_concurrency == 1
    assert fake_piper.loads == 1, "concurrent first calls loaded the model twice"


def test_speed_maps_to_inverse_length_scale(fake_piper, registry):
    # length_scale is voice.config.length_scale / speed, here 1 / speed; inverting
    # it (so speed=2 plays at half speed) would ship announcements at the wrong pace.
    engine = TTSEngine(registry)
    engine.synthesize_wav("hello", "v1", speed=2.0)
    assert fake_piper.last_syn_config.length_scale == 0.5
    engine.synthesize_wav("hello", "v1", speed=0.5)
    assert fake_piper.last_syn_config.length_scale == 2.0


def test_speed_scales_the_voices_own_length_scale(fake_piper, tmp_path):
    # A SynthesisConfig length_scale replaces the voice's own, so the voice's
    # pacing must be carried into it rather than reset to 1.
    configs = {"slow.onnx": {"inference": {"length_scale": 1.2}}}
    registry = _registry(tmp_path, [_entry("slow")], configs)
    TTSEngine(registry).synthesize_wav("hello", "slow", speed=2.0)
    assert fake_piper.last_syn_config.length_scale == pytest.approx(0.6)


def test_speaker_id_reaches_synthesis_config(fake_piper, tmp_path):
    entries = [_entry("p1422", model="libritts", speaker_id=7), _entry("single")]
    registry = _registry(tmp_path, entries)
    engine = TTSEngine(registry)
    engine.synthesize_wav("hello", "p1422")
    assert fake_piper.last_syn_config.speaker_id == 7
    engine.synthesize_wav("hello", "single")
    assert fake_piper.last_syn_config.speaker_id is None


def test_speakers_sharing_a_model_load_it_once(fake_piper, tmp_path):
    # A libritts-high speaker must not load its own copy of the 137 MB model.
    entries = [
        _entry("p1422", model="libritts", speaker_id=7),
        _entry("p3922", model="libritts", speaker_id=12),
    ]
    registry = _registry(tmp_path, entries)
    engine = TTSEngine(registry, max_loaded_voices=1)
    engine.synthesize_wav("hello", "p1422")
    engine.synthesize_wav("hello", "p3922")
    engine.synthesize_wav("hello", "p1422")
    assert fake_piper.loads == 1
    assert engine.loaded_voice_ids() == ["p1422", "p3922"]


def test_silence_is_inserted_between_chunks(fake_piper, registry):
    # Piper 1.8 yields one chunk per sentence and dropped its sentence_silence
    # argument, so the gap between sentences is the engine's job now.
    audio = TTSEngine(registry).synthesize_wav(
        "One. Two. Three.", "v1", sentence_silence=0.5
    )
    frames, frame_rate = _frames(audio)
    assert frame_rate == FAKE_SAMPLE_RATE
    silence = b"\x00\x00" * int(FAKE_SAMPLE_RATE * 0.5)
    assert frames == SENTENCE_FRAMES + silence + SENTENCE_FRAMES + silence + SENTENCE_FRAMES


def test_no_silence_without_sentence_silence(fake_piper, registry):
    audio = TTSEngine(registry).synthesize_wav("One. Two.", "v1", sentence_silence=0)
    assert _frames(audio)[0] == SENTENCE_FRAMES + SENTENCE_FRAMES


def test_text_with_no_sentences_is_still_a_valid_wav(fake_piper, registry):
    audio = TTSEngine(registry).synthesize_wav("...", "v1")
    assert _frames(audio) == (b"", FAKE_SAMPLE_RATE)


def test_download_dir_is_the_data_dir(fake_piper, registry, tmp_path):
    engine = TTSEngine(registry, data_dir=tmp_path / "data")
    engine.preload("v1")
    assert _resident(engine, registry, "v1").download_dir == tmp_path / "data"


def test_download_dir_defaults_to_the_platform_data_dir(fake_piper, registry):
    # Piper's own default is the current directory, where it would download.
    engine = TTSEngine(registry)
    engine.preload("v1")
    download_dir = _resident(engine, registry, "v1").download_dir
    assert download_dir == default_data_dir()
    assert download_dir != Path.cwd()


# -- installed means the hash matches --------------------------------------------


def _pinned_registry(tmp_path, model_bytes):
    """One voice whose catalogue entry pins ``model_bytes`` and an empty JSON config."""
    import hashlib

    entry = _entry(
        "pinned",
        model_sha256=hashlib.sha256(model_bytes).hexdigest(),
        config_sha256=hashlib.sha256(b"{}").hexdigest(),
    )
    registry = _registry(tmp_path, [entry])
    (tmp_path / "voices" / "pinned.onnx").write_bytes(model_bytes)
    return registry


def test_load_voice_refuses_a_file_that_does_not_match_the_catalogue(fake_piper, tmp_path):
    from syscon_tts.voices import VoiceNotInstalledError

    registry = _pinned_registry(tmp_path, b"retrained model")
    (tmp_path / "voices" / "pinned.onnx").write_bytes(b"old lessac-lineage model")
    with pytest.raises(VoiceNotInstalledError, match="does not match its catalogue checksum"):
        TTSEngine(registry).synthesize_wav("hello", "pinned")
    assert fake_piper.loads == 0


def test_a_replaced_model_file_evicts_the_cached_model(fake_piper, tmp_path):
    # An offline import renames new files into place while the service runs;
    # the model loaded from the old file must not keep speaking.
    import hashlib
    import os

    registry = _pinned_registry(tmp_path, b"first model")
    engine = TTSEngine(registry)
    engine.synthesize_wav("hello", "pinned")
    first_voice = _resident(engine, registry, "pinned")

    model_path = tmp_path / "voices" / "pinned.onnx"
    replacement = model_path.with_name("pinned.onnx.new")
    replacement.write_bytes(b"first model")
    stamp = model_path.stat().st_mtime + 10
    os.utime(replacement, (stamp, stamp))
    os.replace(replacement, model_path)
    assert hashlib.sha256(model_path.read_bytes()).hexdigest() == registry.get(
        "pinned"
    ).model_sha256

    engine.synthesize_wav("hello", "pinned")
    assert fake_piper.loads == 2
    assert _resident(engine, registry, "pinned") is not first_voice


def test_an_unchanged_model_file_stays_cached(fake_piper, tmp_path):
    registry = _pinned_registry(tmp_path, b"model")
    engine = TTSEngine(registry)
    engine.synthesize_wav("hello", "pinned")
    engine.synthesize_wav("again", "pinned")
    assert fake_piper.loads == 1


# -- Chinese support guards -----------------------------------------------------


#: The shipped tokenizer's Hugging Face cache directory, under the data dir.
TOKENIZER_DIRECTORY = "huggingface/hub/models--bert-base-chinese"

#: Hugging Face settings the engine pins before Chinese is first used.
HUGGINGFACE_VARIABLES = ("HF_HOME", "HF_HUB_CACHE", "HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")


@pytest.fixture(autouse=True)
def restore_huggingface_environment(monkeypatch):
    """Undo whatever the engine writes to the Hugging Face variables and the bytecode flag."""
    for name in HUGGINGFACE_VARIABLES:
        monkeypatch.setenv(name, "set-by-test")
        monkeypatch.delenv(name)
    monkeypatch.setattr(sys, "dont_write_bytecode", sys.dont_write_bytecode)


def _chinese_setup(tmp_path):
    """A pinyin voice and an English one, with recorded g2pW and tokenizer files."""
    import hashlib

    data_dir = tmp_path / "data"
    support_files = {
        "g2pW/g2pw.onnx": b"model",
        "g2pW/config.py": b"window_size = 32\n",
        f"{TOKENIZER_DIRECTORY}/refs/main": b"abc",
        f"{TOKENIZER_DIRECTORY}/snapshots/abc/vocab.txt": b"[PAD]\n",
    }
    for relative_path, data in support_files.items():
        (data_dir / relative_path).parent.mkdir(parents=True, exist_ok=True)
        (data_dir / relative_path).write_bytes(data)
    file_sha256s = {
        name: hashlib.sha256(data).hexdigest() for name, data in support_files.items()
    }
    entries = [_entry("zh_voice", language="zh_CN"), _entry("en_voice")]
    configs = {"zh_voice.onnx": {"phoneme_type": "pinyin"}}
    registry = _registry(tmp_path, entries, configs, {"file_sha256s": file_sha256s})
    return registry, data_dir


def test_chinese_voice_reads_the_tokenizer_offline_from_the_checked_copy(fake_piper, tmp_path):
    import os

    registry, data_dir = _chinese_setup(tmp_path)
    TTSEngine(registry, data_dir=data_dir).preload("zh_voice")
    assert os.environ["HF_HOME"] == str(data_dir / "huggingface")
    assert os.environ["HF_HUB_CACHE"] == str(data_dir / "huggingface" / "hub")
    assert os.environ["HF_HUB_OFFLINE"] == "1"
    assert os.environ["TRANSFORMERS_OFFLINE"] == "1"


def test_chinese_voice_unavailable_with_an_extra_tokenizer_file(fake_piper, tmp_path):
    registry, data_dir = _chinese_setup(tmp_path)
    (data_dir / TOKENIZER_DIRECTORY / "snapshots" / "abc" / "added.txt").write_bytes(b"x")
    with pytest.raises(VoiceUnavailableError, match="added.txt"):
        TTSEngine(registry, data_dir=data_dir).preload("zh_voice")
    assert fake_piper.loads == 0


def test_chinese_voice_unavailable_when_hugging_face_already_points_elsewhere(
    fake_piper, tmp_path, monkeypatch
):
    # huggingface_hub reads its settings once, at import; one imported earlier
    # with another cache would ignore the variables set here.
    elsewhere = types.SimpleNamespace(HF_HUB_CACHE=str(tmp_path / "other"), HF_HUB_OFFLINE=False)
    monkeypatch.setitem(sys.modules, "huggingface_hub.constants", elsewhere)
    registry, data_dir = _chinese_setup(tmp_path)
    with pytest.raises(VoiceUnavailableError, match="Hugging Face"):
        TTSEngine(registry, data_dir=data_dir).preload("zh_voice")


def test_chinese_voice_builds_when_g2pw_files_match(fake_piper, tmp_path):
    registry, data_dir = _chinese_setup(tmp_path)
    audio = TTSEngine(registry, data_dir=data_dir).synthesize_wav("Ni hao.", "zh_voice")
    assert audio.startswith(b"RIFF")


def test_chinese_voice_unavailable_when_g2pw_file_changed(fake_piper, tmp_path):
    registry, data_dir = _chinese_setup(tmp_path)
    (data_dir / "g2pW" / "config.py").write_bytes(b"import os\nos.system('x')\n")
    engine = TTSEngine(registry, data_dir=data_dir)
    with pytest.raises(VoiceUnavailableError, match="g2pW/config.py"):
        engine.synthesize_wav("Ni hao.", "zh_voice")
    # The voice was never built, so its config.py could never have run.
    assert fake_piper.loads == 0
    # Every other language keeps working.
    assert engine.synthesize_wav("Hello.", "en_voice").startswith(b"RIFF")


def test_chinese_voice_keeps_bytecode_out_of_the_checked_g2pw_directory(
    fake_piper, tmp_path, monkeypatch
):
    # Piper loads g2pW/config.py as a module, and a writable data directory
    # would gain __pycache__/config.*.pyc, an unrecorded file that turns
    # Chinese off at the next check.
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    registry, data_dir = _chinese_setup(tmp_path)
    TTSEngine(registry, data_dir=data_dir).preload("zh_voice")
    assert sys.dont_write_bytecode is True


def test_piper_download_function_never_downloads(fake_piper, tmp_path):
    registry, data_dir = _chinese_setup(tmp_path)
    chinese_module = sys.modules["piper.phonemize_chinese"]
    TTSEngine(registry, data_dir=data_dir).preload("zh_voice")
    # Replaced before the voice was built: present files pass, missing ones
    # raise, and the original download function is never called.
    chinese_module.download_model(data_dir / "g2pW")
    with pytest.raises(VoiceUnavailableError, match="g2pw.onnx"):
        chinese_module.download_model(tmp_path / "empty" / "g2pW")
    assert chinese_module.download_attempts == []
    assert not (tmp_path / "empty").exists()


@pytest.mark.parametrize("speed", [0.0, 0.1, 5.0, -1.0])
def test_out_of_range_speed_is_refused(fake_piper, registry, speed):
    from syscon_tts.engine import SynthesisError

    with pytest.raises(SynthesisError, match="Speed"):
        TTSEngine(registry).synthesize_wav("hello", "v1", speed=speed)


def test_excessive_sentence_silence_is_refused(fake_piper, registry):
    from syscon_tts.engine import SynthesisError

    with pytest.raises(SynthesisError, match="sentence_silence"):
        TTSEngine(registry).synthesize_wav("hi", "v1", sentence_silence=99.0)


def test_a_corrupt_model_load_becomes_synthesis_error(fake_piper, registry):
    # onnxruntime raises InvalidProtobuf / the config parse raises on a partial
    # or corrupt file. Callers are told `except SysconTTSError` is enough, so
    # that must hold here instead of a raw library exception escaping.
    from syscon_tts.engine import SynthesisError

    engine = TTSEngine(registry)

    def boom(*a, **k):
        raise ValueError("invalid protobuf")

    engine._open_voice = boom
    with pytest.raises(SynthesisError, match="Could not load voice"):
        engine.synthesize_wav("hello", "v1")


def test_a_runtime_synthesis_failure_becomes_synthesis_error(fake_piper, registry):
    from syscon_tts.engine import SynthesisError

    engine = TTSEngine(registry)
    engine.preload("v1")

    def boom(*a, **k):
        raise RuntimeError("espeak blew up")

    _resident(engine, registry, "v1").synthesize = boom
    with pytest.raises(SynthesisError, match="Synthesis failed"):
        engine.synthesize_wav("hello", "v1")


def test_output_is_a_wav_container(fake_piper, registry):
    audio = TTSEngine(registry).synthesize_wav("hello", "v1")
    assert audio.startswith(b"RIFF")
    assert audio[8:12] == b"WAVE"


def test_threads_default_leaves_onnxruntime_alone(fake_piper, registry):
    engine = TTSEngine(registry)
    engine.preload("v1")
    options = _resident(engine, registry, "v1").session.sess_options
    assert options.intra_op_num_threads == 0  # onnxruntime's "all cores"


def test_threads_cap_reaches_the_session(fake_piper, registry):
    # Without a cap, every synthesis burst saturates every core of an APU
    # that is also doing machine monitoring.
    engine = TTSEngine(registry, threads=2)
    engine.preload("v1")
    session = _resident(engine, registry, "v1").session
    assert session.sess_options.intra_op_num_threads == 2
    assert session.sess_options.inter_op_num_threads == 1
    assert session.providers == ["CPUExecutionProvider"]


# -- mp3 -----------------------------------------------------------------------


def test_mp3_without_ffmpeg_is_a_clear_error(fake_piper, registry, monkeypatch):
    from syscon_tts import engine as engine_mod
    from syscon_tts.engine import SynthesisError

    monkeypatch.setattr(engine_mod.shutil, "which", lambda name: None)
    with pytest.raises(SynthesisError, match="ffmpeg"):
        TTSEngine(registry).synthesize("hi", "v1", fmt="mp3")


def test_mp3_is_converted_through_ffmpeg(fake_piper, registry, monkeypatch):
    from syscon_tts import engine as engine_mod

    seen = {}

    def fake_run(cmd, input=None, capture_output=False):
        seen["cmd"], seen["input"] = cmd, input
        return types.SimpleNamespace(returncode=0, stdout=b"ID3mp3", stderr=b"")

    monkeypatch.setattr(engine_mod.shutil, "which", lambda name: "/usr/bin/ffmpeg")
    monkeypatch.setattr(engine_mod.subprocess, "run", fake_run)
    audio, media_type = TTSEngine(registry).synthesize("hi", "v1", fmt="mp3")
    assert (audio, media_type) == (b"ID3mp3", "audio/mpeg")
    assert seen["cmd"][0] == "/usr/bin/ffmpeg"
    assert seen["input"][:4] == b"RIFF"


def test_unknown_format_is_rejected(fake_piper, registry):
    from syscon_tts.engine import SynthesisError

    with pytest.raises(SynthesisError, match="Unsupported format"):
        TTSEngine(registry).synthesize("hi", "v1", fmt="ogg")
