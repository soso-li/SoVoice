from __future__ import annotations

import builtins
import json
import math
import os
from pathlib import Path
import sys
from threading import Event, Thread
import time
from types import SimpleNamespace
import wave

import pytest

import sovoice.asr.chunking as chunking_mod
import sovoice.asr.mlx_audio_backend as mlx_audio_backend_mod
import sovoice.pipeline as pipeline_mod

from sovoice.asr import (
    build_backend,
    build_configured_segments,
    build_semantic_segments,
    prepare_subtitle_segments,
    write_transcript,
    write_transcript_markdown,
)
from sovoice.asr.base import Segment
from sovoice.asr.chunking import build_chunk_plan, merge_overlapping_segments, offset_segments
from sovoice.asr.mlx_audio_backend import (
    MLXAudioASRBackend,
    MLXAudioSubprocessBackend,
    _MlxProcessClient,
    _alignment_language,
    _patch_transformers_tokenizer_register,
)
from sovoice.asr.quality import (
    ASRQualityError,
    ASRQualityIssue,
    ASRQualityResult,
    analyze_segments_quality,
    analyze_text_quality,
)
from sovoice.config import (
    ASRQualityConfig,
    ASRStrategyConfig,
    QWEN_ASR_4BIT_MODEL,
    QWEN_ASR_8BIT_MODEL,
    load_config,
)
from sovoice.diagnostics import classify_failure
from sovoice.pipeline import Pipeline


class _SubprocessTestBackend:
    name = "mlx_audio"

    def __init__(self, model: str, **_kwargs) -> None:
        self.model_name = model
        self.last_quality_events: list[dict[str, object]] = []
        self.last_alignment_detail: dict[str, object] = {"segments": [], "words": []}
        self._callback = None

    def set_progress_callback(self, callback) -> None:
        self._callback = callback

    def transcribe(self, audio_file: Path, language: str | None = None) -> list[Segment]:
        if self.model_name == "quality-error":
            self.last_quality_events = [
                {"stage": "aligned_segments", "ok": False}
            ]
            raise ASRQualityError(
                "aligned_segments",
                ASRQualityResult(
                    ok=False,
                    stage="aligned_segments",
                    metrics={"dense_fast_segment_count": 1},
                    issues=[
                        ASRQualityIssue(
                            "dense_segment_rate",
                            "one dense segment",
                        )
                    ],
                    warnings=[
                        ASRQualityIssue("chars_per_sec", "fast transcription")
                    ],
                ),
                chunk_index=7,
            )
        if self.model_name == "value-error":
            raise ValueError("bad value")
        if self.model_name == "runtime-error":
            raise RuntimeError("bad runtime")
        if self.model_name == "crash":
            os._exit(17)
        if self.model_name == "block":
            if self._callback is not None:
                self._callback("blocking")
            time.sleep(10)
        if self._callback is not None:
            self._callback(f"fake progress language={language}")
        self.last_quality_events = [{"stage": "raw_text", "ok": True}]
        self.last_alignment_detail = {
            "segments": [{"index": 0, "text": self.model_name}],
            "words": [{"word": "ok", "start": 0.0, "end": 1.0}],
        }
        return [
            Segment(
                0.0,
                1.0,
                f"{os.getpid()}|{audio_file}|{self.model_name}",
            )
        ]

    def align_text(
        self,
        audio_file: Path,
        text: str,
        language: str | None = None,
    ) -> list[Segment]:
        return [Segment(0.0, 1.0, f"{text}|{language}")]

    def release_models(self) -> None:
        return None


def test_default_asr_profile_uses_mlx_4bit_with_bf16_aligner(tmp_path: Path) -> None:
    cfg = load_config(tmp_path, profile="default")

    assert cfg.asr.backend == "mlx_audio"
    assert cfg.asr.mlx_audio.model == "mlx-community/Qwen3-ASR-1.7B-4bit"
    assert cfg.asr.mlx_audio.forced_aligner == "mlx-community/Qwen3-ForcedAligner-0.6B-bf16"
    assert cfg.asr.strategy.mode == "silero_vad"
    assert cfg.asr.strategy.max_chunk_sec == 60
    assert cfg.asr.strategy.parallel_chunks == 1
    assert cfg.asr.strategy.silero_threshold == 0.5
    assert cfg.asr.strategy.silero_min_speech_duration_ms == 250
    assert cfg.asr.strategy.silero_min_silence_duration_ms == 500
    assert cfg.asr.strategy.silero_speech_pad_ms == 30
    assert cfg.asr.strategy.silero_max_gap_sec == 3.0
    assert cfg.segmentation.enabled is True
    assert cfg.segmentation.length_limits_enabled is False
    assert cfg.segmentation.padding_enabled is True
    assert cfg.asr.quality.enabled is True
    assert cfg.asr.quality.strict is True


def test_mlx_audio_releases_model_after_idle(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(mlx_audio_backend_mod, "_MODEL_IDLE_RELEASE_SECONDS", 0.05)
    backend = MLXAudioASRBackend(
        model="test-model",
        load_model_fn=lambda name: SimpleNamespace(name=name),
        generate_transcription_fn=lambda **_kwargs: SimpleNamespace(text="测试"),
    )

    backend.transcribe(tmp_path / "missing.wav")
    assert backend._model is not None

    deadline = time.monotonic() + 1
    while backend._model is not None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert backend._model is None


def test_mlx_cache_clear_does_not_import_unused_runtime(monkeypatch) -> None:
    monkeypatch.delitem(sys.modules, "mlx.core", raising=False)
    imported: list[str] = []
    original_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        if name == "mlx.core":
            imported.append(name)
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)

    mlx_audio_backend_mod._clear_mlx_cache()

    assert imported == []


def test_mlx_audio_uses_public_model_generate_api() -> None:
    calls: list[tuple[str, dict[str, object]]] = []

    class Model:
        def generate(self, audio: str, **kwargs: object) -> SimpleNamespace:
            calls.append((audio, kwargs))
            return SimpleNamespace(text="测试")

    backend = MLXAudioASRBackend(model="test-model")
    _, generate = backend._deps()

    result = generate(
        model=Model(),
        audio="sample.wav",
        output_path="unused",
        format="txt",
        language=None,
        max_tokens=256,
    )

    assert result.text == "测试"
    assert calls == [("sample.wav", {"language": None, "max_tokens": 256})]


def test_korean_alignment_uses_whitespace_tokenization() -> None:
    assert _alignment_language("Korean", None) == "English"
    assert _alignment_language("auto", SimpleNamespace(language="Korean")) == "English"
    assert _alignment_language("auto", None, "한국어 테스트") == "English"


def test_mlx_audio_applies_qwen_runtime_compatibility(monkeypatch) -> None:
    model = SimpleNamespace()
    patched: list[object] = []
    monkeypatch.setattr(
        mlx_audio_backend_mod,
        "_patch_qwen3_asr_model",
        patched.append,
    )
    backend = MLXAudioASRBackend(
        model=QWEN_ASR_4BIT_MODEL,
    )
    monkeypatch.setattr(
        backend,
        "_deps",
        lambda: (
            lambda _name: model,
            lambda **_kwargs: SimpleNamespace(text=""),
        ),
    )

    assert backend._load_model() is model
    assert patched == [model]


def test_mlx_audio_empty_transcription_returns_no_segments(tmp_path: Path) -> None:
    loaded: list[str] = []

    def load_model(name: str) -> SimpleNamespace:
        loaded.append(name)
        return SimpleNamespace(name=name)

    backend = MLXAudioASRBackend(
        model="test-model",
        forced_aligner="test-aligner",
        load_model_fn=load_model,
        generate_transcription_fn=lambda **_kwargs: SimpleNamespace(text="", segments=[]),
    )

    assert backend.transcribe(tmp_path / "missing.wav") == []
    assert loaded == ["test-model"]


def test_mlx_audio_direct_alignment_infers_chinese_for_auto(tmp_path: Path) -> None:
    languages: list[str] = []

    def generate_transcription(**kwargs):
        languages.append(kwargs["language"])
        return SimpleNamespace(
            segments=[{"text": "你好", "start": 0.0, "end": 1.0}]
        )

    backend = MLXAudioASRBackend(
        model="test-model",
        forced_aligner="test-aligner",
        language="auto",
        load_model_fn=lambda name: SimpleNamespace(name=name),
        generate_transcription_fn=generate_transcription,
    )

    segments = backend.align_text(tmp_path / "missing.wav", "你好")

    assert [segment.text for segment in segments] == ["你好"]
    assert languages == ["Chinese"]


def test_mlx_audio_hyphenated_backend_name_builds() -> None:
    cfg = load_config(Path.cwd(), profile="mlx_audio_4bit_bf16")

    backend = build_backend(cfg.asr, backend_override="mlx-audio")

    assert isinstance(backend, MLXAudioSubprocessBackend)
    assert backend.name == "mlx_audio"


def test_mlx_subprocess_round_trips_and_restarts_after_idle(tmp_path: Path) -> None:
    audio = (tmp_path / "sample.wav").resolve()
    audio.write_bytes(b"audio")
    messages: list[str] = []
    client = _MlxProcessClient(
        idle_seconds=0.1,
        backend_factory=_SubprocessTestBackend,
    )
    backend = MLXAudioSubprocessBackend(
        model="model-a",
        forced_aligner="aligner-a",
        _client=client,
    )
    backend.set_progress_callback(messages.append)

    try:
        first = backend.transcribe(audio, language="Chinese")
        second = backend.transcribe(audio, language="Chinese")
        first_pid, first_path, first_model = first[0].text.split("|")
        second_pid = second[0].text.split("|", 1)[0]

        assert client.start_method == "spawn"
        assert first_pid == second_pid
        assert Path(first_path) == audio
        assert first_model == "model-a"
        assert messages == ["fake progress language=Chinese"] * 2
        assert backend.last_quality_events == [{"stage": "raw_text", "ok": True}]
        assert backend.last_alignment_detail["words"][0]["word"] == "ok"
        assert backend.align_text(audio, "hello", language="English")[0].text == (
            "hello|English"
        )

        switched = MLXAudioSubprocessBackend(
            model="model-b",
            forced_aligner="aligner-a",
            _client=client,
        ).transcribe(audio)
        switched_pid, _, switched_model = switched[0].text.split("|")
        assert switched_pid == first_pid
        assert switched_model == "model-b"

        deadline = time.monotonic() + 2
        while client._process is not None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert client._process is None

        restarted_pid = backend.transcribe(audio)[0].text.split("|", 1)[0]
        assert restarted_pid != first_pid
    finally:
        client.shutdown()


def test_mlx_subprocess_timeout_releases_slot_and_next_request_succeeds(
    tmp_path: Path, monkeypatch,
) -> None:
    audio = tmp_path / "sample.wav"
    audio.write_bytes(b"audio")
    client = _MlxProcessClient(backend_factory=_SubprocessTestBackend)
    backend = MLXAudioSubprocessBackend(model="block", _client=client)
    # Warm the child so the short test deadline measures inference, not spawn.
    MLXAudioSubprocessBackend(model="model-a", _client=client).transcribe(audio)
    monkeypatch.setattr(mlx_audio_backend_mod, "_SUBPROCESS_STARTUP_SECONDS", 0.5)
    errors = []

    def transcribe():
        try:
            backend.transcribe(audio)
        except RuntimeError as exc:
            errors.append(str(exc))

    thread = Thread(target=transcribe, daemon=True)
    try:
        thread.start()
        thread.join(timeout=3)
        assert not thread.is_alive(), "hung inference must time out without manual shutdown"
        assert errors and "timed out" in errors[0]
        assert not client.is_alive
        monkeypatch.setattr(mlx_audio_backend_mod, "_SUBPROCESS_STARTUP_SECONDS", 5)
        assert MLXAudioSubprocessBackend(model="model-b", _client=client).transcribe(audio)
    finally:
        client.shutdown()
        thread.join(timeout=3)


def test_mlx_subprocess_pin_and_forced_shutdown_bound_lifetime(
    tmp_path: Path,
) -> None:
    audio = (tmp_path / "sample.wav").resolve()
    audio.write_bytes(b"audio")
    client = _MlxProcessClient(
        idle_seconds=0.05,
        backend_factory=_SubprocessTestBackend,
    )
    backend = MLXAudioSubprocessBackend(model="model-a", _client=client)

    try:
        # Pin before spawning/inference so a slow runner cannot consume the lease
        # between warming the process and checking that it survives the idle gap.
        backend._pin_realtime_session("session-a", 5)
        backend.transcribe(audio)
        time.sleep(0.1)
        assert client.is_alive is True
        # Expire the same pin explicitly instead of racing a 150 ms wall clock.
        backend._pin_realtime_session("session-a", 0)
        deadline = time.monotonic() + 1
        while client.is_alive and time.monotonic() < deadline:
            time.sleep(0.02)
        assert client.is_alive is False

        blocking = Event()
        errors: list[Exception] = []
        blocked_backend = MLXAudioSubprocessBackend(model="block", _client=client)
        blocked_backend.set_progress_callback(
            lambda message: blocking.set() if message == "blocking" else None
        )

        def transcribe() -> None:
            try:
                blocked_backend.transcribe(audio)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        inference = Thread(target=transcribe)
        inference.start()
        assert blocking.wait(2)
        blocked_backend.release_models()
        inference.join(timeout=2)

        assert inference.is_alive() is False
        assert client.is_alive is False
        assert isinstance(errors[0], RuntimeError)
        assert "exited during inference" in str(errors[0])
    finally:
        client.shutdown()


def test_mlx_subprocess_preserves_errors_and_recovers_after_crash(
    tmp_path: Path,
) -> None:
    audio = (tmp_path / "sample.wav").resolve()
    audio.write_bytes(b"audio")
    client = _MlxProcessClient(
        idle_seconds=2,
        backend_factory=_SubprocessTestBackend,
    )

    try:
        quality_backend = MLXAudioSubprocessBackend(
            model="quality-error",
            _client=client,
        )
        with pytest.raises(ASRQualityError) as caught:
            quality_backend.transcribe(audio)
        assert caught.value.stage == "aligned_segments"
        assert caught.value.chunk_index == 7
        assert caught.value.result.metrics == {"dense_fast_segment_count": 1}
        assert [issue.code for issue in caught.value.result.issues] == [
            "dense_segment_rate"
        ]
        assert [warning.code for warning in caught.value.result.warnings] == [
            "chars_per_sec"
        ]
        assert quality_backend.last_quality_events == [
            {"stage": "aligned_segments", "ok": False}
        ]

        with pytest.raises(ValueError, match="bad value"):
            MLXAudioSubprocessBackend(
                model="value-error",
                _client=client,
            ).transcribe(audio)
        with pytest.raises(RuntimeError, match="bad runtime"):
            MLXAudioSubprocessBackend(
                model="runtime-error",
                _client=client,
            ).transcribe(audio)

        with pytest.raises(RuntimeError, match="exited during inference"):
            MLXAudioSubprocessBackend(
                model="crash",
                _client=client,
            ).transcribe(audio)
        recovered = MLXAudioSubprocessBackend(
            model="model-b",
            _client=client,
        ).transcribe(audio)
        assert recovered[0].text.endswith("|model-b")
    finally:
        client.shutdown()


def test_mlx_subprocess_retries_only_before_started() -> None:
    class Connection:
        def __init__(self, mode: str) -> None:
            self.mode = mode
            self.request_id = ""
            self.received = 0

        def send(self, payload) -> None:
            if payload.get("type") == "request":
                self.request_id = payload["request_id"]

        def recv(self):
            self.received += 1
            if self.mode == "exit" or self.received == 2:
                raise EOFError
            if self.mode == "success" and self.received == 1:
                return {"type": "started", "request_id": self.request_id}
            raise EOFError

        def poll(self, timeout):
            return True

        def close(self) -> None:
            return None

    class Process:
        pid = 1

        def __init__(self) -> None:
            self.alive = True

        def start(self) -> None:
            return None

        def is_alive(self) -> bool:
            return self.alive

        def join(self, timeout=None) -> None:
            self.alive = False

        def terminate(self) -> None:
            self.alive = False

        def close(self) -> None:
            return None

    class Context:
        def __init__(self, modes: list[str]) -> None:
            self.modes = modes
            self.launches = 0

        def Pipe(self, duplex=True):
            mode = self.modes[self.launches]
            return Connection(mode), SimpleNamespace(close=lambda: None)

        def Process(self, **_kwargs):
            self.launches += 1
            return Process()

    client = _MlxProcessClient(backend_factory=_SubprocessTestBackend)
    context = Context(["exit", "success"])
    client._context = context
    payload = {
        "type": "request",
        "request_id": "request",
        "operation": "transcribe",
    }

    try:
        with pytest.raises(RuntimeError, match="exited during inference"):
            client.request(payload, None)
        assert context.launches == 2
    finally:
        client.shutdown()


def test_mlx_audio_transformers_register_accepts_mlx_lm_string_key() -> None:
    tokenization_auto = pytest.importorskip("transformers.models.auto.tokenization_auto")

    _patch_transformers_tokenizer_register()

    tokenization_auto.TOKENIZER_MAPPING.register("NewlineTokenizer", object)


def test_mlx_audio_backend_aligns_asr_text(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []
    languages: list[str | None] = []

    def load_model(name: str) -> SimpleNamespace:
        return SimpleNamespace(name=name)

    def generate_transcription(**kwargs):
        model = kwargs["model"]
        calls.append((model.name, kwargs.get("format", "")))
        languages.append(kwargs.get("language"))
        if "Qwen3-ASR" in model.name:
            return SimpleNamespace(text="你好世界", language=["Chinese"])
        return SimpleNamespace(
            segments=[
                {
                    "text": "你",
                    "start": 0.0,
                    "end": 0.12,
                    "words": [{"word": "你", "start": 0.0, "end": 0.12, "score": 0.99}],
                },
                {"text": "好", "start": 0.12, "end": 0.24},
                {"text": "世", "start": 0.3, "end": 0.42},
                {"text": "界", "start": 0.42, "end": 0.56},
            ]
        )

    audio = tmp_path / "sample.wav"
    audio.write_bytes(b"fake")
    backend = MLXAudioASRBackend(
        model="mlx-community/Qwen3-ASR-1.7B-8bit",
        forced_aligner="mlx-community/Qwen3-ForcedAligner-0.6B-bf16",
        load_model_fn=load_model,
        generate_transcription_fn=generate_transcription,
    )

    segments = backend.transcribe(audio)

    assert [item.text for item in segments] == ["你", "好", "世", "界"]
    assert segments[-1].end == 0.56
    assert backend.last_alignment_detail["words"][0]["word"] == "你"
    assert backend.last_alignment_detail["words"][0]["segment_index"] == 0
    assert backend.last_alignment_detail["words"][0]["score"] == 0.99
    assert [item["word"] for item in backend.last_alignment_detail["words"]] == ["你", "好", "世", "界"]
    assert backend.last_alignment_detail["words"][1]["unit"] == "char"
    assert backend.last_alignment_detail["words"][1]["source"] == "aligned_segment"
    assert calls == [
        ("mlx-community/Qwen3-ASR-1.7B-8bit", "txt"),
        ("mlx-community/Qwen3-ForcedAligner-0.6B-bf16", "srt"),
    ]
    assert languages == [None, "Chinese"]


def test_mlx_audio_backend_keeps_raw_punctuation_after_alignment(tmp_path: Path) -> None:
    raw_text = "版本是 3.14，没问题。"

    def load_model(name: str) -> SimpleNamespace:
        return SimpleNamespace(name=name)

    def generate_transcription(**kwargs):
        if "Qwen3-ASR" in kwargs["model"].name:
            return SimpleNamespace(text=raw_text, language=["Chinese"])
        return SimpleNamespace(
            segments=[
                {"text": text, "start": index * 0.2, "end": (index + 1) * 0.2}
                for index, text in enumerate(["版", "本", "是", "3", "14", "没", "问", "题"])
            ]
        )

    backend = MLXAudioASRBackend(
        model="mlx-community/Qwen3-ASR-1.7B-4bit",
        forced_aligner="mlx-community/Qwen3-ForcedAligner-0.6B-bf16",
        load_model_fn=load_model,
        generate_transcription_fn=generate_transcription,
    )

    segments = backend.transcribe(tmp_path / "sample.wav")

    assert [segment.text for segment in segments] == [
        "版",
        "本",
        "是",
        "3.",
        "14，",
        "没",
        "问",
        "题。",
    ]


def test_asr_quality_allows_normal_text_and_short_laughter() -> None:
    cfg = ASRQualityConfig()

    normal = analyze_text_quality(
        "这是一个正常的中文转写，里面可以包含短暂的哈哈哈和口语重复。",
        cfg,
        stage="raw_text",
        duration_sec=8.0,
    )
    short_laugh = analyze_text_quality("哈哈哈", cfg, stage="raw_text", duration_sec=1.0)

    assert normal.ok is True
    assert short_laugh.ok is True


def test_asr_quality_rejects_repetition_and_warns_on_fast_cjk_rate() -> None:
    cfg = ASRQualityConfig()

    repeated_ni = analyze_text_quality("你" * 200, cfg, stage="raw_text", duration_sec=60)
    repeated_ha = analyze_text_quality("哈哈" * 100, cfg, stage="raw_text", duration_sec=60)
    repeated_phrase = analyze_text_quality(
        "前言" + ("".join(chr(0x4F00 + idx) for idx in range(1024)) * 12) + "结尾",
        cfg,
        stage="raw_text",
        duration_sec=60,
    )
    too_fast = analyze_text_quality(
        _high_speed_cjk_text(),
        cfg,
        stage="raw_text",
        duration_sec=2,
    )
    repeated_english = analyze_text_quality(
        "Oh, " * 120,
        cfg,
        stage="raw_text",
        duration_sec=5,
    )

    assert repeated_ni.ok is False
    assert any(issue.code == "same_char_run" for issue in repeated_ni.issues)
    assert repeated_ha.ok is False
    assert any(issue.code == "same_char_run" for issue in repeated_ha.issues)
    assert repeated_phrase.ok is False
    assert any(issue.code == "repeated_unit" for issue in repeated_phrase.issues)
    assert too_fast.ok is True
    assert not too_fast.issues
    assert any(warning.code == "chars_per_sec" for warning in too_fast.warnings)
    assert repeated_english.ok is False
    assert any(
        issue.code == "compression_ratio"
        for issue in repeated_english.issues
    )


def test_mlx_audio_quality_blocks_bad_raw_text_before_aligner(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []

    def load_model(name: str) -> SimpleNamespace:
        return SimpleNamespace(name=name)

    def generate_transcription(**kwargs):
        model = kwargs["model"]
        calls.append((model.name, kwargs.get("format", "")))
        if "Qwen3-ASR" in model.name:
            return SimpleNamespace(text="你" * 200)
        raise AssertionError("forced aligner should not run for bad raw text")

    audio = tmp_path / "sample.wav"
    _write_tone_wav(audio, seconds=2.0)
    backend = MLXAudioASRBackend(
        model="mlx-community/Qwen3-ASR-1.7B-8bit",
        forced_aligner="mlx-community/Qwen3-ForcedAligner-0.6B-bf16",
        quality=ASRQualityConfig(retry_attempts=0),
        load_model_fn=load_model,
        generate_transcription_fn=generate_transcription,
    )

    try:
        backend.transcribe(audio)
    except ASRQualityError as exc:
        assert exc.stage == "raw_text"
    else:
        raise AssertionError("bad raw ASR text should fail quality")

    assert calls == [("mlx-community/Qwen3-ASR-1.7B-8bit", "txt")]
    assert any(
        warning["code"] == "chars_per_sec"
        for event in backend.last_quality_events
        for warning in event["warnings"]
    )


def test_mlx_audio_quality_rejects_token_saturation_without_retry(
    tmp_path: Path,
) -> None:
    calls = 0

    def generate_transcription(**_kwargs):
        nonlocal calls
        calls += 1
        return SimpleNamespace(
            text="ordinary words",
            generation_tokens=256,
        )

    audio = tmp_path / "sample.wav"
    _write_tone_wav(audio, seconds=1.0)
    backend = MLXAudioASRBackend(
        model="test-model",
        max_tokens=256,
        quality=ASRQualityConfig(retry_attempts=1),
        load_model_fn=lambda name: SimpleNamespace(name=name),
        generate_transcription_fn=generate_transcription,
    )

    with pytest.raises(ASRQualityError) as caught:
        backend.transcribe(audio)

    assert calls == 1
    assert [issue.code for issue in caught.value.result.issues] == ["max_tokens"]


def test_mlx_audio_quality_does_not_retry_hard_degradation(tmp_path: Path) -> None:
    calls: list[tuple[str, str, int | None]] = []
    raw_calls = 0

    def load_model(name: str) -> SimpleNamespace:
        return SimpleNamespace(name=name)

    def generate_transcription(**kwargs):
        nonlocal raw_calls
        model = kwargs["model"]
        calls.append((model.name, kwargs.get("format", ""), kwargs.get("max_tokens")))
        if "Qwen3-ASR" in model.name:
            raw_calls += 1
            if raw_calls == 1:
                return SimpleNamespace(text="你" * 200)
            return SimpleNamespace(text="你好世界")
        return SimpleNamespace(
            segments=[
                {"text": "你", "start": 0.0, "end": 0.2},
                {"text": "好世界", "start": 0.2, "end": 0.8},
            ]
        )

    audio = tmp_path / "sample.wav"
    audio.write_bytes(b"fake")
    backend = MLXAudioASRBackend(
        model="mlx-community/Qwen3-ASR-1.7B-8bit",
        forced_aligner="mlx-community/Qwen3-ForcedAligner-0.6B-bf16",
        quality=ASRQualityConfig(retry_attempts=1),
        load_model_fn=load_model,
        generate_transcription_fn=generate_transcription,
    )

    with pytest.raises(ASRQualityError):
        backend.transcribe(audio)

    assert [item[1] for item in calls] == ["txt"]


def test_mlx_audio_quality_retries_fast_raw_warning_then_aligns(tmp_path: Path) -> None:
    calls: list[tuple[str, str, int | None]] = []
    raw_text = _high_speed_cjk_text()

    def load_model(name: str) -> SimpleNamespace:
        return SimpleNamespace(name=name)

    def generate_transcription(**kwargs):
        model = kwargs["model"]
        calls.append((model.name, kwargs.get("format", ""), kwargs.get("max_tokens")))
        if "Qwen3-ASR" in model.name:
            return SimpleNamespace(text=raw_text)
        assert kwargs.get("text") == raw_text
        return SimpleNamespace(
            segments=[
                {"text": "这是合理对齐后的字幕", "start": 0.0, "end": 1.0},
                {"text": "没有重复退化", "start": 1.2, "end": 2.0},
            ]
        )

    audio = tmp_path / "sample.wav"
    _write_tone_wav(audio, seconds=2.0)
    backend = MLXAudioASRBackend(
        model="mlx-community/Qwen3-ASR-1.7B-8bit",
        forced_aligner="mlx-community/Qwen3-ForcedAligner-0.6B-bf16",
        quality=ASRQualityConfig(retry_attempts=3),
        load_model_fn=load_model,
        generate_transcription_fn=generate_transcription,
    )

    segments = backend.transcribe(audio)

    assert [item.text for item in segments] == ["这是合理对齐后的字幕", "没有重复退化"]
    assert [item[1] for item in calls] == ["txt", "txt", "srt"]
    raw_events = [event for event in backend.last_quality_events if event["stage"] == "raw_text"]
    assert len(raw_events) == 2
    assert all(event["ok"] is True for event in raw_events)
    assert all(not event["issues"] for event in raw_events)
    assert any(
        warning["code"] == "chars_per_sec"
        for event in raw_events
        for warning in event["warnings"]
    )


def test_mlx_audio_quality_rejects_bad_aligned_segments(tmp_path: Path) -> None:
    def load_model(name: str) -> SimpleNamespace:
        return SimpleNamespace(name=name)

    def generate_transcription(**kwargs):
        model = kwargs["model"]
        if "Qwen3-ASR" in model.name:
            return SimpleNamespace(text="这是一段正常文本")
        return SimpleNamespace(
            segments=[
                {"text": "你" * 32, "start": idx * 0.2, "end": (idx + 1) * 0.2}
                for idx in range(6)
            ]
        )

    audio = tmp_path / "sample.wav"
    audio.write_bytes(b"fake")
    backend = MLXAudioASRBackend(
        model="mlx-community/Qwen3-ASR-1.7B-8bit",
        forced_aligner="mlx-community/Qwen3-ForcedAligner-0.6B-bf16",
        quality=ASRQualityConfig(retry_attempts=0),
        load_model_fn=load_model,
        generate_transcription_fn=generate_transcription,
    )

    try:
        backend.transcribe(audio)
    except ASRQualityError as exc:
        assert exc.stage == "aligned_segments"
    else:
        raise AssertionError("bad aligned segments should fail quality")


def test_mlx_audio_quality_rejects_dense_aligned_segments_after_raw_warning(
    tmp_path: Path,
) -> None:
    raw_text = _high_speed_cjk_text()

    def load_model(name: str) -> SimpleNamespace:
        return SimpleNamespace(name=name)

    def generate_transcription(**kwargs):
        model = kwargs["model"]
        if "Qwen3-ASR" in model.name:
            return SimpleNamespace(text=raw_text)
        return SimpleNamespace(
            segments=[
                {"text": "甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳", "start": 0.0, "end": 0.2}
            ]
        )

    audio = tmp_path / "sample.wav"
    _write_tone_wav(audio, seconds=2.0)
    backend = MLXAudioASRBackend(
        model="mlx-community/Qwen3-ASR-1.7B-8bit",
        forced_aligner="mlx-community/Qwen3-ForcedAligner-0.6B-bf16",
        quality=ASRQualityConfig(retry_attempts=0),
        load_model_fn=load_model,
        generate_transcription_fn=generate_transcription,
    )

    try:
        backend.transcribe(audio)
    except ASRQualityError as exc:
        assert exc.stage == "aligned_segments"
        assert any(issue.code == "dense_segment_rate" for issue in exc.result.issues)
    else:
        raise AssertionError("dense aligned segments should fail quality")


def test_asr_quality_rejects_long_dense_aligned_segment() -> None:
    cfg = ASRQualityConfig()
    result = analyze_segments_quality(
        [Segment(start=0.0, end=2.0, text=_high_speed_cjk_text()[:100])],
        cfg,
        stage="pipeline_segments",
        duration_sec=2.0,
    )

    assert result.ok is False
    assert any(issue.code == "dense_segment_rate" for issue in result.issues)


def test_asr_quality_rejects_repetitive_short_segment_burst() -> None:
    cfg = ASRQualityConfig()
    segments = [
        Segment(start=idx * 0.2, end=(idx + 1) * 0.2, text="哈" * 32)
        for idx in range(6)
    ]

    result = analyze_segments_quality(
        segments,
        cfg,
        stage="pipeline_segments",
        duration_sec=1.2,
    )

    assert result.ok is False
    assert any(issue.code == "repetitive_short_segments" for issue in result.issues)


def test_fixed_chunks_respect_max_chunk_sec(tmp_path: Path) -> None:
    audio = tmp_path / "tone.wav"
    _write_tone_wav(audio, seconds=6.0)
    strategy = ASRStrategyConfig(
        mode="fixed_chunks",
        max_chunk_sec=2.0,
    )

    plan = build_chunk_plan(audio, tmp_path, strategy)

    assert len(plan.chunks) == 3
    assert all(chunk.end - chunk.start <= 2.01 for chunk in plan.chunks)
    assert plan.manifest["strategy"]["mode"] == "fixed_chunks"
    assert plan.manifest["split_mode"] == "fixed"
    assert all("duration_sec" in item for item in plan.manifest["chunks"])


def _install_fake_silero(monkeypatch, *, timestamps) -> list[tuple[str, object]]:
    calls: list[tuple[str, object]] = []

    def load_silero_vad(*, onnx: bool) -> object:
        calls.append(("load", onnx))
        return object()

    def get_speech_timestamps(_samples: object, _model: object, **kwargs: object) -> list[dict[str, int]]:
        calls.append(("detect", kwargs))
        return timestamps(kwargs) if callable(timestamps) else timestamps

    chunking_mod._shared_silero_vad.cache_clear()
    monkeypatch.setitem(
        sys.modules,
        "silero_vad",
        SimpleNamespace(
            get_speech_timestamps=get_speech_timestamps,
            load_silero_vad=load_silero_vad,
        ),
    )
    return calls


def test_silero_vad_skips_long_silence_and_preserves_timeline(
    tmp_path: Path,
    monkeypatch,
) -> None:
    audio = tmp_path / "speech-islands.wav"
    _write_tone_wav(audio, seconds=13.0)
    calls = _install_fake_silero(
        monkeypatch,
        timestamps=[
            {"start": 0, "end": 2 * 16_000},
            {"start": 10 * 16_000, "end": 13 * 16_000},
        ],
    )

    plan = build_chunk_plan(audio, tmp_path, ASRStrategyConfig())

    assert plan.mode == "silero_vad"
    assert plan.manifest["split_mode"] == "silero_vad"
    assert [(chunk.start, chunk.end) for chunk in plan.chunks] == [
        (0.0, 2.0),
        (10.0, 13.0),
    ]
    assert calls[0] == ("load", True)
    detect = next(value for name, value in calls if name == "detect")
    assert detect["sampling_rate"] == 16_000
    assert detect["max_speech_duration_s"] == 60.0
    chunking_mod._shared_silero_vad.cache_clear()


@pytest.mark.parametrize(
    "legacy_mode",
    [
        "omnivad",
        "fireredvad_cut_merge",
        "energy_vad",
    ],
)
def test_removed_vad_modes_are_rejected(
    tmp_path: Path,
    legacy_mode: str,
) -> None:
    audio = tmp_path / "tone.wav"
    _write_tone_wav(audio, seconds=1.0)

    with pytest.raises(ValueError, match="silero_vad or fixed_chunks"):
        build_chunk_plan(
            audio,
            tmp_path,
            ASRStrategyConfig(mode=legacy_mode),
        )

def test_silero_vad_no_speech_produces_empty_plan_without_fixed_fallback(
    tmp_path: Path,
    monkeypatch,
) -> None:
    audio = tmp_path / "silence.wav"
    _write_silence_wav(audio, seconds=2.0)
    _install_fake_silero(monkeypatch, timestamps=[])

    plan = build_chunk_plan(audio, tmp_path, ASRStrategyConfig())

    assert plan.chunks == []
    assert "fallback_reason" not in plan.manifest
    assert plan.manifest["split_mode"] == "silero_vad"
    chunking_mod._shared_silero_vad.cache_clear()


def test_pipeline_rejects_silero_vad_zero_chunks(tmp_path: Path, monkeypatch) -> None:
    base_dir = tmp_path / "base"
    (base_dir / "templates").mkdir(parents=True)
    cfg = load_config(Path.cwd(), profile="default")
    cfg.workspace_dir = str(tmp_path / "jobs")
    cfg.asr.strategy.mode = "silero_vad"
    _install_fake_silero(monkeypatch, timestamps=[])
    pipeline = Pipeline(base_dir=base_dir, config=cfg)
    job = pipeline.store.create("fake://silence", cfg.asr.backend)
    job_dir = pipeline.store.job_dir(job)
    audio = job_dir / "asr_input_16k_mono.wav"
    _write_silence_wav(audio, seconds=2.0)
    pipeline_mod.set_artifact(job, "normalized_audio", audio, job_dir)
    job["duration_sec"] = 2.0
    pipeline.store.save(job)

    with pytest.raises(
        pipeline_mod.NoSpeechDetectedError,
        match="Silero VAD detected no speech",
    ):
        pipeline._step_transcribe(job)  # noqa: SLF001
    chunking_mod._shared_silero_vad.cache_clear()


def test_semantic_segments_split_cjk_on_sentence_boundary() -> None:
    segments = [
        Segment(start=0.0, end=1.0, text="这是第一句。"),
        Segment(start=1.1, end=2.0, text="这是第二句继续说明"),
        Segment(start=2.1, end=3.0, text="还有更多细节。"),
    ]

    semantic = build_semantic_segments(segments, min_chars=6, max_chars=40)

    assert [item.text for item in semantic] == [
        "这是第一句。",
        "这是第二句继续说明还有更多细节。",
    ]
    assert all(item.end > item.start for item in semantic)


def test_configured_segments_can_disable_semantic_grouping_and_pad_boundaries() -> None:
    source = [
        Segment(start=1.0, end=2.0, text="第一句。"),
        Segment(start=3.0, end=4.0, text="第二句。"),
    ]

    disabled = build_configured_segments(
        source,
        enabled=False,
        padding_enabled=True,
        pad_start_sec=0.2,
        pad_end_sec=0.3,
        duration_sec=4.1,
    )

    assert [item.text for item in disabled] == ["第一句。", "第二句。"]
    assert disabled[0].start == 0.8
    assert disabled[0].end == 2.3


def test_configured_segments_do_not_force_length_when_length_limits_disabled() -> None:
    text = "这是一个很长的段落" * 20
    semantic = build_configured_segments(
        [Segment(start=0.0, end=8.0, text=text)],
        enabled=True,
        length_limits_enabled=False,
        min_chars=12,
        max_chars=20,
        padding_enabled=False,
    )

    assert len(semantic) == 1
    assert semantic[0].text == text


def test_semantic_segments_split_english_on_gap_and_duration() -> None:
    segments = [
        Segment(start=0.0, end=2.0, text="First idea."),
        Segment(start=2.2, end=4.0, text="Second idea continues"),
        Segment(start=7.0, end=8.0, text="After a gap."),
    ]

    semantic = build_semantic_segments(
        segments,
        min_chars=8,
        max_chars=80,
        max_gap_sec=1.5,
        max_duration_sec=5.0,
    )

    assert [item.text for item in semantic] == [
        "First idea.",
        "Second idea continues",
        "After a gap.",
    ]
    assert semantic[2].start >= semantic[1].end


def test_offset_and_merge_segments_deduplicates_overlap() -> None:
    segments = [
        Segment(start=0.0, end=1.0, text="hello"),
        *offset_segments([Segment(start=0.0, end=1.0, text="hello")], 0.6),
        Segment(start=1.7, end=2.1, text="world"),
    ]

    merged = merge_overlapping_segments(segments)

    assert [item.text for item in merged] == ["hello", "world"]
    assert merged[0].end == 1.6


def test_merge_segments_deduplicates_near_overlap() -> None:
    segments = [
        Segment(start=0.0, end=1.0, text="这个功能可以正常工作"),
        Segment(start=0.7, end=1.5, text="这个功能可以正常的工作"),
        Segment(start=1.6, end=2.1, text="继续讲下一点"),
    ]

    merged = merge_overlapping_segments(segments)

    assert [item.text for item in merged] == ["这个功能可以正常工作", "继续讲下一点"]
    assert merged[0].end == 1.5


def test_merge_segments_keeps_repeated_phrase_after_gap() -> None:
    segments = [
        Segment(start=0.0, end=0.5, text="hello there"),
        Segment(start=0.8, end=1.3, text="hello there"),
    ]

    merged = merge_overlapping_segments(segments)

    assert len(merged) == 2


def test_merge_segments_keeps_short_repeated_tokens() -> None:
    segments = [
        Segment(start=0.0, end=0.1, text="哈"),
        Segment(start=0.2, end=0.3, text="哈"),
        Segment(start=0.4, end=0.5, text="哈"),
    ]

    merged = merge_overlapping_segments(segments)

    assert len(merged) == 3


def test_failure_classifier_explains_model_mismatch() -> None:
    failure = classify_failure(
        "transcribe",
        "ASR failed: Error: Missing 297 parameters: lm_head.weight",
    )

    assert failure["category"] == "asr_model_incompatible"
    assert "mlx_audio_4bit_bf16" in failure["hint"]


def test_failure_classifier_explains_asr_quality_failure() -> None:
    failure = classify_failure(
        "transcribe",
        "ASR quality failed at raw_text: same_char_run",
    )

    assert failure["category"] == "asr_quality_failed"
    assert "asr_quality_report.json" in failure["hint"]


def test_pipeline_quality_failure_blocks_downstream_artifacts(tmp_path: Path, monkeypatch) -> None:
    class BadQualityBackend:
        name = "bad_quality"

        def transcribe(
            self,
            audio_file: Path,
            language: str | None = None,
        ) -> list[Segment]:
            return [
                Segment(start=idx * 0.2, end=(idx + 1) * 0.2, text="哈" * 32)
                for idx in range(6)
            ]

    base_dir = tmp_path / "base"
    templates = base_dir / "templates"
    templates.mkdir(parents=True)
    (templates / "questions.default.md").write_text("## Questions\n- Summarize.\n", encoding="utf-8")
    cfg = load_config(Path.cwd(), profile="default")
    cfg.workspace_dir = str(tmp_path / "jobs")
    cfg.download.provider = "fake"
    cfg.asr.strategy.mode = "fixed_chunks"
    cfg.asr.backend = "bad_quality"
    cfg.asr.quality.retry_attempts = 0
    monkeypatch.setattr(
        pipeline_mod,
        "build_backend",
        lambda _asr_cfg, backend_override=None: BadQualityBackend(),
    )
    pipeline = Pipeline(base_dir=base_dir, config=cfg)

    try:
        pipeline.run("https://www.youtube.com/watch?v=fake123")
    except ASRQualityError:
        pass
    else:
        raise AssertionError("pipeline should fail before writing prompt artifacts")

    job = pipeline.store.list()[0]
    artifacts = job.get("artifacts", {})

    assert job["status"] == "failed"
    assert job["failure"]["category"] == "asr_quality_failed"
    assert "asr_quality_report" in artifacts
    report_path = pipeline.store.job_dir(job) / artifacts["asr_quality_report"]
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["events"][0]["chunk"]["index"] == 1
    assert any(
        issue["code"] == "repetitive_short_segments"
        for event in report["events"]
        for issue in event.get("issues", [])
    )


def test_pipeline_quality_failure_is_recorded(
    tmp_path: Path,
    monkeypatch,
) -> None:
    class LoopingMLXBackend:
        name = "mlx_audio"

        def __init__(self, quality_cfg: ASRQualityConfig) -> None:
            self.quality_cfg = quality_cfg
            self.last_quality_events: list[dict[str, object]] = []

        def transcribe(
            self,
            audio_file: Path,
            language: str | None = None,
        ) -> list[Segment]:
            result = analyze_text_quality(
                "不" * 80,
                self.quality_cfg,
                stage="raw_text",
                duration_sec=1.0,
            )
            self.last_quality_events = [result.to_dict()]
            raise ASRQualityError("raw_text", result)

    base_dir = tmp_path / "base"
    templates = base_dir / "templates"
    templates.mkdir(parents=True)
    (templates / "questions.default.md").write_text("## Questions\n- Summarize.\n", encoding="utf-8")
    cfg = load_config(Path.cwd(), profile="default")
    cfg.workspace_dir = str(tmp_path / "jobs")
    cfg.download.provider = "fake"
    cfg.asr.strategy.mode = "fixed_chunks"
    cfg.asr.backend = "mlx_audio"
    monkeypatch.setattr(
        pipeline_mod,
        "build_backend",
        lambda _asr_cfg, backend_override=None: LoopingMLXBackend(cfg.asr.quality),
    )
    pipeline = Pipeline(base_dir=base_dir, config=cfg)

    try:
        pipeline.run("fake://video")
    except ASRQualityError:
        pass
    else:
        raise AssertionError("ASR quality failure should stop the pipeline")

    job = pipeline.store.list()[0]
    assert job["status"] == "failed"
    assert "asr_quality_report" in job.get("artifacts", {})


def test_pipeline_quality_warning_allows_prompt_artifacts(tmp_path: Path, monkeypatch) -> None:
    class WarningQualityBackend:
        name = "warning_quality"

        def __init__(self) -> None:
            self.last_quality_events: list[dict[str, object]] = []

        def transcribe(
            self,
            audio_file: Path,
            language: str | None = None,
        ) -> list[Segment]:
            raw_result = analyze_text_quality(
                _high_speed_cjk_text(),
                ASRQualityConfig(),
                stage="raw_text",
                duration_sec=2.0,
            )
            event = raw_result.to_dict()
            event["attempt"] = 2
            event["max_tokens"] = 128
            self.last_quality_events = [event]
            return [
                Segment(start=0.0, end=1.0, text="这是合理对齐后的字幕"),
                Segment(start=1.2, end=2.0, text="没有重复退化"),
            ]

    base_dir = tmp_path / "base"
    templates = base_dir / "templates"
    templates.mkdir(parents=True)
    (templates / "questions.default.md").write_text("## Questions\n- Summarize.\n", encoding="utf-8")
    cfg = load_config(Path.cwd(), profile="default")
    cfg.workspace_dir = str(tmp_path / "jobs")
    cfg.download.provider = "fake"
    cfg.asr.strategy.mode = "fixed_chunks"
    cfg.asr.backend = "warning_quality"
    cfg.asr.quality.retry_attempts = 0
    monkeypatch.setattr(
        pipeline_mod,
        "build_backend",
        lambda _asr_cfg, backend_override=None: WarningQualityBackend(),
    )
    pipeline = Pipeline(base_dir=base_dir, config=cfg)

    job = pipeline.run("https://www.youtube.com/watch?v=fake123")
    artifacts = job.get("artifacts", {})

    assert job["status"] == "completed"
    assert {"transcript", "srt"} <= artifacts.keys()
    assert "asr_quality_report" in artifacts
    report_path = pipeline.store.job_dir(job) / artifacts["asr_quality_report"]
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["failure_count"] == 0
    assert report["warning_count"] >= 1
    assert any(
        warning["code"] == "chars_per_sec"
        for event in report["events"]
        for warning in event.get("warnings", [])
    )


def test_pipeline_writes_structured_words_json(tmp_path: Path, monkeypatch) -> None:
    class WordTimingBackend:
        name = "mlx_audio"

        def __init__(self) -> None:
            self.last_quality_events: list[dict[str, object]] = []
            self.last_alignment_detail: dict[str, object] = {"segments": [], "words": []}

        def transcribe(
            self,
            audio_file: Path,
            language: str | None = None,
        ) -> list[Segment]:
            self.last_quality_events = []
            self.last_alignment_detail = {
                "words": [
                    {
                        "word": "你",
                        "start": 0.0,
                        "end": 0.12,
                        "segment_index": 0,
                        "unit": "char",
                        "source": "aligned_segment",
                    },
                    {
                        "word": "好",
                        "start": 0.12,
                        "end": 0.24,
                        "segment_index": 0,
                        "unit": "char",
                        "source": "aligned_segment",
                    },
                ]
            }
            return [Segment(start=0.0, end=0.5, text="你好")]

    base_dir = tmp_path / "base"
    templates = base_dir / "templates"
    templates.mkdir(parents=True)
    (templates / "questions.default.md").write_text("## Questions\n- Summarize.\n", encoding="utf-8")
    cfg = load_config(Path.cwd(), profile="default")
    cfg.workspace_dir = str(tmp_path / "jobs")
    cfg.download.provider = "fake"
    cfg.asr.strategy.mode = "fixed_chunks"
    cfg.asr.backend = "mlx_audio"
    cfg.asr.quality.retry_attempts = 0
    monkeypatch.setattr(
        pipeline_mod,
        "build_backend",
        lambda _asr_cfg, backend_override=None: WordTimingBackend(),
    )
    pipeline = Pipeline(base_dir=base_dir, config=cfg)

    job = pipeline.run("fake://video")
    job_dir = pipeline.store.job_dir(job)
    words_path = job_dir / job["artifacts"]["words"]
    words = json.loads(words_path.read_text(encoding="utf-8"))

    assert words == [
        {
            "id": 0,
            "word": "你",
            "segment_index": 0,
            "unit": "char",
            "source": "aligned_segment",
            "start": 0.0,
            "end": 0.12,
            "chunk_index": 1,
        },
        {
            "id": 1,
            "word": "好",
            "segment_index": 0,
            "unit": "char",
            "source": "aligned_segment",
            "start": 0.12,
            "end": 0.24,
            "chunk_index": 1,
        },
    ]


def test_pipeline_auto_language_uses_selected_audio_metadata(
    tmp_path: Path,
    monkeypatch,
) -> None:
    class TinyBackend:
        name = "mlx_audio"
        last_quality_events: list[dict[str, object]] = []
        last_alignment_detail: dict[str, object] = {"words": []}

        def transcribe(
            self,
            audio_file: Path,
            language: str | None = None,
        ) -> list[Segment]:
            return [Segment(start=0.0, end=0.5, text="hello")]

    languages: list[str] = []

    def fake_build_backend(asr_cfg, backend_override=None):
        languages.append(asr_cfg.mlx_audio.language)
        return TinyBackend()

    base_dir = tmp_path / "base"
    cfg = load_config(Path.cwd(), profile="default")
    cfg.workspace_dir = str(tmp_path / "jobs")
    cfg.asr.strategy.mode = "fixed_chunks"
    monkeypatch.setattr(pipeline_mod, "build_backend", fake_build_backend)
    pipeline = Pipeline(base_dir=base_dir, config=cfg)
    job = pipeline.store.create(url="fake://english", asr_backend="mlx_audio")
    job_dir = pipeline.store.job_dir(job)
    audio_path = job_dir / "asr_input_16k_mono.wav"
    _write_tone_wav(audio_path, seconds=1.0)
    pipeline_mod.set_artifact(job, "normalized_audio", audio_path, job_dir)
    job["duration_sec"] = 1.0
    job["source_metadata"] = {"language": "en-US"}
    pipeline.store.save(job)

    pipeline._step_transcribe(job)  # noqa: SLF001

    detail = pipeline.store.load(str(job["job_id"]))
    assert languages == ["English"]
    assert detail["asr_status"]["language"] == "English"


def test_effective_asr_language_preserves_explicit_and_unknown() -> None:
    assert pipeline_mod._effective_asr_language("French", {"language": "en-US"}) == "French"
    assert pipeline_mod._effective_asr_language("auto", {"language": "it-IT"}) == "auto"
    assert pipeline_mod._effective_asr_language("auto", {}) == "auto"


def test_pipeline_cloud_api_parallel_chunks_merge_in_chunk_index_order(
    tmp_path: Path,
    monkeypatch,
) -> None:
    class OrderedBackend:
        name = "ordered"

        def __init__(self) -> None:
            self.last_quality_events: list[dict[str, object]] = []
            self.last_alignment_detail: dict[str, object] = {"words": []}

        def transcribe(
            self,
            audio_file: Path,
            language: str | None = None,
        ) -> list[Segment]:
            return [Segment(start=0.0, end=0.5, text=f"{audio_file.stem}_content")]

    base_dir = tmp_path / "base"
    templates = base_dir / "templates"
    templates.mkdir(parents=True)
    (templates / "questions.default.md").write_text("## Questions\n- Summarize.\n", encoding="utf-8")
    cfg = load_config(Path.cwd(), profile="default")
    cfg.workspace_dir = str(tmp_path / "jobs")
    cfg.asr.backend = "qwen_api"
    cfg.asr.strategy.mode = "fixed_chunks"
    cfg.asr.strategy.max_chunk_sec = 1.0
    cfg.asr.strategy.parallel_chunks = 2
    monkeypatch.setattr(
        pipeline_mod,
        "build_backend",
        lambda _asr_cfg, backend_override=None: OrderedBackend(),
    )
    pipeline = Pipeline(base_dir=base_dir, config=cfg)
    job = pipeline.store.create(
        url="fake://parallel",
        asr_backend="qwen_api",
    )
    job_dir = pipeline.store.job_dir(job)
    audio_path = job_dir / "asr_input_16k_mono.wav"
    _write_tone_wav(audio_path, seconds=3.0)
    pipeline_mod.set_artifact(job, "normalized_audio", audio_path, job_dir)
    job["duration_sec"] = 3.0
    pipeline.store.save(job)

    pipeline._step_transcribe(job)  # noqa: SLF001

    detail = pipeline.store.load(str(job["job_id"]))
    timed = json.loads((job_dir / detail["artifacts"]["timed_segments"]).read_text(encoding="utf-8"))
    assert [item["text"] for item in timed] == [
        "chunk_001_content chunk_002_content chunk_003_content"
    ]
    srt = (job_dir / detail["artifacts"]["srt"]).read_text(encoding="utf-8")
    assert srt.count("-->") == 1
    assert detail["asr_status"]["parallel_chunks"] == 2


def test_pipeline_removes_transient_audio_after_transcribe(tmp_path: Path, monkeypatch) -> None:
    class TinyBackend:
        name = "tiny"
        last_quality_events: list[dict[str, object]] = []
        last_alignment_detail: dict[str, object] = {"words": []}

        def transcribe(self, audio_file: Path, language: str | None = None) -> list[Segment]:
            return [Segment(start=0.0, end=0.5, text=audio_file.stem)]

    base_dir = tmp_path / "base"
    templates = base_dir / "templates"
    templates.mkdir(parents=True)
    (templates / "questions.default.md").write_text("## Questions\n- Summarize.\n", encoding="utf-8")
    cfg = load_config(Path.cwd(), profile="default")
    cfg.workspace_dir = str(tmp_path / "jobs")
    cfg.asr.backend = "mlx_audio"
    cfg.asr.strategy.mode = "fixed_chunks"
    cfg.asr.strategy.max_chunk_sec = 1.0
    cfg.asr.strategy.parallel_chunks = 2
    monkeypatch.setattr(pipeline_mod, "build_backend", lambda *_args, **_kwargs: TinyBackend())
    pipeline = Pipeline(base_dir=base_dir, config=cfg)
    job = pipeline.store.create("fake://cleanup", "mlx_audio")
    job_dir = pipeline.store.job_dir(job)
    source_path = job_dir / "source.wav"
    audio_path = job_dir / "asr_input_16k_mono.wav"
    _write_tone_wav(source_path, seconds=3.0)
    _write_tone_wav(audio_path, seconds=3.0)
    pipeline_mod.set_artifact(job, "source_media", source_path, job_dir)
    pipeline_mod.set_artifact(job, "normalized_audio", audio_path, job_dir)
    job["duration_sec"] = 3.0
    job["asr_status"] = {"parallel_chunks": 2}
    pipeline.store.save(job)

    pipeline._step_transcribe(job)  # noqa: SLF001
    detail = pipeline.store.load(str(job["job_id"]))

    assert detail["asr_status"]["parallel_chunks"] == 1
    assert source_path.exists()
    assert not audio_path.exists()
    assert not (job_dir / "asr_input_16k_mono.normalized.wav").exists()
    assert not (job_dir / "asr_audio_chunks").exists()
    for key in (
        "transcript",
        "srt",
        "timed_segments",
        "transcript_md",
        "semantic_segments",
        "verbose_transcript",
        "asr_chunks",
        "asr_quality_report",
    ):
        assert (job_dir / detail["artifacts"][key]).exists()


def test_pipeline_skips_and_records_empty_asr_chunk(tmp_path: Path, monkeypatch) -> None:
    class EmptyMiddleBackend:
        name = "empty-middle"

        def __init__(self) -> None:
            self.last_quality_events: list[dict[str, object]] = []
            self.last_alignment_detail: dict[str, object] = {"words": []}

        def transcribe(self, audio_file: Path, language: str | None = None) -> list[Segment]:
            self.last_quality_events = []
            self.last_alignment_detail = {"words": []}
            if audio_file.name == "chunk_002.wav":
                return []
            return [Segment(start=0.0, end=0.5, text=audio_file.stem)]

    base_dir = tmp_path / "base"
    templates = base_dir / "templates"
    templates.mkdir(parents=True)
    (templates / "questions.default.md").write_text(
        "## Questions\n- Summarize.\n",
        encoding="utf-8",
    )
    cfg = load_config(Path.cwd(), profile="default")
    cfg.workspace_dir = str(tmp_path / "jobs")
    cfg.asr.backend = "empty-middle"
    cfg.asr.strategy.mode = "fixed_chunks"
    cfg.asr.strategy.max_chunk_sec = 1.0
    cfg.asr.strategy.parallel_chunks = 1
    monkeypatch.setattr(
        pipeline_mod,
        "build_backend",
        lambda *_args, **_kwargs: EmptyMiddleBackend(),
    )
    pipeline = Pipeline(base_dir=base_dir, config=cfg)
    job = pipeline.store.create("fake://empty-chunk", "empty-middle")
    job_dir = pipeline.store.job_dir(job)
    audio_path = job_dir / "asr_input_16k_mono.wav"
    _write_tone_wav(audio_path, seconds=3.0)
    pipeline_mod.set_artifact(job, "normalized_audio", audio_path, job_dir)
    job["duration_sec"] = 3.0
    pipeline.store.save(job)

    pipeline._step_transcribe(job)  # noqa: SLF001

    detail = pipeline.store.load(str(job["job_id"]))
    timed = json.loads(
        (job_dir / detail["artifacts"]["timed_segments"]).read_text(encoding="utf-8")
    )
    report = json.loads(
        (job_dir / detail["artifacts"]["asr_quality_report"]).read_text(encoding="utf-8")
    )
    assert [item["text"] for item in timed] == ["chunk_001", "chunk_003"]
    assert detail["asr_status"]["completed_chunks"][1]["segments_count"] == 0
    assert report["warning_count"] == 1
    assert report["events"][1]["warnings"] == [
        {
            "code": "empty_asr_chunk",
            "message": "ASR returned no text for this chunk; the chunk was skipped",
        }
    ]


@pytest.mark.parametrize(
    ("timestamps", "cut_reason"),
    [
        (
            lambda kwargs: [
                {"start": 0, "end": int(kwargs["max_speech_duration_s"] * 16_000)},
                {
                    "start": int(kwargs["max_speech_duration_s"] * 16_000),
                    "end": int(kwargs["max_speech_duration_s"] * 2 * 16_000),
                },
            ],
            "silero_vad",
        ),
        ([], "fixed_midpoint"),
    ],
)
def test_pipeline_recursively_splits_quality_failure(
    tmp_path: Path,
    monkeypatch,
    timestamps,
    cut_reason: str,
) -> None:
    class RepeatedThenOkBackend:
        name = "retry"

        def __init__(self) -> None:
            self.last_quality_events: list[dict[str, object]] = []
            self.last_alignment_detail: dict[str, object] = {"words": []}

        def transcribe(self, audio_file: Path, language: str | None = None) -> list[Segment]:
            self.last_alignment_detail = {"words": []}
            if audio_file.name == "chunk_002.wav" or audio_file.name.startswith("chunk_002_retry_1_1_"):
                result = analyze_text_quality(
                    "天地" * 12,
                    ASRQualityConfig(retry_attempts=0),
                    stage="raw_text",
                    duration_sec=1.0,
                )
                self.last_quality_events = [result.to_dict()]
                raise ASRQualityError("raw_text", result)
            self.last_quality_events = []
            return [Segment(start=0.0, end=0.5, text=audio_file.stem)]

    base_dir = tmp_path / "base"
    templates = base_dir / "templates"
    templates.mkdir(parents=True)
    (templates / "questions.default.md").write_text("## Questions\n- Summarize.\n", encoding="utf-8")
    cfg = load_config(Path.cwd(), profile="default")
    cfg.workspace_dir = str(tmp_path / "jobs")
    cfg.asr.backend = "retry"
    cfg.asr.strategy.mode = "fixed_chunks"
    cfg.asr.strategy.max_chunk_sec = 1.0
    cfg.asr.strategy.parallel_chunks = 1
    silero_calls = _install_fake_silero(
        monkeypatch,
        timestamps=timestamps,
    )
    monkeypatch.setattr(pipeline_mod, "build_backend", lambda *_args, **_kwargs: RepeatedThenOkBackend())
    pipeline = Pipeline(base_dir=base_dir, config=cfg)
    job = pipeline.store.create("fake://retry", "retry")
    job_dir = pipeline.store.job_dir(job)
    audio_path = job_dir / "asr_input_16k_mono.wav"
    _write_tone_wav(audio_path, seconds=3.0)
    pipeline_mod.set_artifact(job, "normalized_audio", audio_path, job_dir)
    job["duration_sec"] = 3.0
    pipeline.store.save(job)

    pipeline._step_transcribe(job)  # noqa: SLF001
    detail = pipeline.store.load(str(job["job_id"]))
    chunks = json.loads((job_dir / detail["artifacts"]["asr_chunks"]).read_text(encoding="utf-8"))
    report = json.loads((job_dir / detail["artifacts"]["asr_quality_report"]).read_text(encoding="utf-8"))

    fallback = chunks["chunk_fallbacks"][0]
    assert fallback["chunk_index"] == 2
    assert fallback["selected"] == "recursive_split"
    assert max(attempt["depth"] for attempt in fallback["attempts"]) == 2
    assert {attempt["cut_reason"] for attempt in fallback["attempts"]} == {
        cut_reason
    }
    assert any(name == "detect" for name, _value in silero_calls)
    assert report["failure_count"] == 0
    assert report["chunk_fallbacks"][0]["selected"] == "recursive_split"
    chunking_mod._shared_silero_vad.cache_clear()


def test_pipeline_promotes_failed_4bit_job_once_and_keeps_8bit(
    tmp_path: Path,
    monkeypatch,
) -> None:
    calls: list[tuple[str, str]] = []
    builds: list[str] = []

    class PrecisionBackend:
        name = "mlx_audio"

        def __init__(self, model: str) -> None:
            self.model_name = model
            self.last_quality_events: list[dict[str, object]] = []
            self.last_alignment_detail: dict[str, object] = {"words": []}

        def transcribe(
            self,
            audio_file: Path,
            language: str | None = None,
        ) -> list[Segment]:
            calls.append((self.model_name, audio_file.name))
            self.last_alignment_detail = {"words": []}
            if self.model_name == QWEN_ASR_4BIT_MODEL and "chunk_002" in audio_file.name:
                result = ASRQualityResult(
                    ok=False,
                    stage="raw_text",
                    metrics={"compression_ratio": 29.765},
                    issues=[
                        ASRQualityIssue(
                            "compression_ratio",
                            "transcription is excessively repetitive",
                        )
                    ],
                )
                self.last_quality_events = [result.to_dict()]
                raise ASRQualityError("raw_text", result)
            self.last_quality_events = []
            return [
                Segment(
                    start=0.0,
                    end=0.5,
                    text=f"{audio_file.stem}-{self.model_name.rsplit('-', 1)[-1]}",
                )
            ]

    def build_precision_backend(asr_cfg, backend_override=None):
        builds.append(asr_cfg.mlx_audio.model)
        return PrecisionBackend(asr_cfg.mlx_audio.model)

    base_dir = tmp_path / "base"
    templates = base_dir / "templates"
    templates.mkdir(parents=True)
    (templates / "questions.default.md").write_text(
        "## Questions\n- Summarize.\n",
        encoding="utf-8",
    )
    cfg = load_config(Path.cwd(), profile="mlx_audio_4bit_bf16")
    cfg.workspace_dir = str(tmp_path / "jobs")
    cfg.asr.strategy.mode = "fixed_chunks"
    cfg.asr.strategy.max_chunk_sec = 1.0
    cfg.asr.strategy.parallel_chunks = 1
    _install_fake_silero(
        monkeypatch,
        timestamps=lambda kwargs: [
            {"start": 0, "end": int(kwargs["max_speech_duration_s"] * 16_000)},
            {
                "start": int(kwargs["max_speech_duration_s"] * 16_000),
                "end": int(kwargs["max_speech_duration_s"] * 2 * 16_000),
            },
        ],
    )
    monkeypatch.setattr(pipeline_mod, "build_backend", build_precision_backend)
    pipeline = Pipeline(base_dir=base_dir, config=cfg)
    job = pipeline.store.create("fake://precision-upgrade", "mlx_audio")
    job_dir = pipeline.store.job_dir(job)
    audio_path = job_dir / "asr_input_16k_mono.wav"
    _write_tone_wav(audio_path, seconds=3.0)
    pipeline_mod.set_artifact(job, "normalized_audio", audio_path, job_dir)
    job["duration_sec"] = 3.0
    pipeline.store.save(job)

    pipeline._step_transcribe(job)  # noqa: SLF001

    detail = pipeline.store.load(str(job["job_id"]))
    timed = json.loads(
        (job_dir / detail["artifacts"]["timed_segments"]).read_text(encoding="utf-8")
    )
    report = json.loads(
        (job_dir / detail["artifacts"]["asr_quality_report"]).read_text(encoding="utf-8")
    )
    assert builds == [QWEN_ASR_4BIT_MODEL, QWEN_ASR_8BIT_MODEL]
    assert " ".join(item["text"] for item in timed).split() == [
        "chunk_001-4bit",
        "chunk_002-8bit",
        "chunk_003-8bit",
    ]
    assert not any(
        model == QWEN_ASR_4BIT_MODEL and name == "chunk_003.wav"
        for model, name in calls
    )
    assert detail["asr_status"]["model"] == QWEN_ASR_8BIT_MODEL
    assert any(
        item.get("selected") == "precision_upgrade"
        for item in report["chunk_fallbacks"]
    )
    chunking_mod._shared_silero_vad.cache_clear()


def test_resume_rebuilds_missing_normalized_audio(tmp_path: Path, monkeypatch) -> None:
    class TinyBackend:
        name = "tiny"
        last_quality_events: list[dict[str, object]] = []
        last_alignment_detail: dict[str, object] = {"words": []}

        def transcribe(self, audio_file: Path, language: str | None = None) -> list[Segment]:
            return [Segment(start=0.0, end=0.5, text="rebuilt")]

    base_dir = tmp_path / "base"
    templates = base_dir / "templates"
    templates.mkdir(parents=True)
    (templates / "questions.default.md").write_text("## Questions\n- Summarize.\n", encoding="utf-8")
    cfg = load_config(Path.cwd(), profile="default")
    cfg.workspace_dir = str(tmp_path / "jobs")
    cfg.asr.backend = "tiny"
    cfg.asr.strategy.mode = "fixed_chunks"
    cfg.asr.strategy.max_chunk_sec = 1.0
    monkeypatch.setattr(pipeline_mod, "build_backend", lambda *_args, **_kwargs: TinyBackend())
    monkeypatch.setattr(
        pipeline_mod,
        "normalize_audio",
        lambda _source, output: _write_tone_wav(output, seconds=2.0),
    )
    pipeline = Pipeline(base_dir=base_dir, config=cfg)
    job = pipeline.store.create("fake://resume", "tiny")
    job_dir = pipeline.store.job_dir(job)
    source_path = job_dir / "source.wav"
    missing_normalized = job_dir / "asr_input_16k_mono.wav"
    _write_tone_wav(source_path, seconds=2.0)
    pipeline_mod.set_artifact(job, "source_media", source_path, job_dir)
    pipeline_mod.set_artifact(job, "normalized_audio", missing_normalized, job_dir)
    job["steps"]["download"] = "completed"
    job["steps"]["normalize_audio"] = "completed"
    pipeline.store.save(job)

    finished = pipeline.resume(str(job["job_id"]))

    assert finished["status"] == "completed"
    assert not missing_normalized.exists()
    assert source_path.exists()
    assert any("normalized_audio missing" in item["message"] for item in finished["warnings"])


def test_pipeline_quality_rejects_dense_zero_duration_fallback(tmp_path: Path, monkeypatch) -> None:
    class DenseFallbackBackend:
        name = "dense_fallback"

        def transcribe(
            self,
            audio_file: Path,
            language: str | None = None,
        ) -> list[Segment]:
            return [
                Segment(start=0.0, end=0.0, text=_high_speed_cjk_text()[:80]),
                Segment(start=0.0, end=0.0, text=_high_speed_cjk_text()[80:160]),
                Segment(start=0.0, end=0.0, text=_high_speed_cjk_text()[160:240]),
                Segment(start=2.0, end=3.0, text="这是一个正常片段"),
            ]

    base_dir = tmp_path / "base"
    templates = base_dir / "templates"
    templates.mkdir(parents=True)
    (templates / "questions.default.md").write_text("## Questions\n- Summarize.\n", encoding="utf-8")
    cfg = load_config(Path.cwd(), profile="default")
    cfg.workspace_dir = str(tmp_path / "jobs")
    cfg.download.provider = "fake"
    cfg.asr.strategy.mode = "fixed_chunks"
    cfg.asr.backend = "dense_fallback"
    cfg.asr.quality.retry_attempts = 0
    monkeypatch.setattr(
        pipeline_mod,
        "build_backend",
        lambda _asr_cfg, backend_override=None: DenseFallbackBackend(),
    )
    pipeline = Pipeline(base_dir=base_dir, config=cfg)

    try:
        pipeline.run("https://www.youtube.com/watch?v=fake123")
    except ASRQualityError as exc:
        assert exc.stage == "pipeline_segments"
        assert any(issue.code == "dense_segment_rate" for issue in exc.result.issues)
    else:
        raise AssertionError("dense zero-duration fallback transcript should fail quality")

    job = pipeline.store.list()[0]
    assert job["status"] == "failed"


def test_prepare_subtitle_segments_repairs_collapsed_timestamps() -> None:
    segments = [
        Segment(start=142.72, end=142.72, text="这一次说什么也不去了"),
        Segment(start=142.72, end=142.72, text="你以为我想去啊那一让"),
        Segment(start=142.72, end=142.72, text="肖师傅吕后期安排活动"),
        Segment(start=142.72, end=142.72, text="那就是徒步完全不考虑"),
        Segment(start=142.72, end=142.72, text="我这个年纪完全没考虑"),
    ]

    prepared = prepare_subtitle_segments(segments, duration_sec=30)

    assert len({item.start for item in prepared}) > 1
    assert all(item.end > item.start for item in prepared)
    assert prepared[0].start == 0
    assert prepared[-1].end <= 30
    assert any(len(item.text) > 12 for item in prepared)


def test_prepare_subtitle_segments_removes_overlap() -> None:
    segments = [
        Segment(start=0.0, end=5.0, text="第一段字幕"),
        Segment(start=4.8, end=8.0, text="第二段字幕"),
    ]

    prepared = prepare_subtitle_segments(segments, duration_sec=10)

    assert prepared[1].start >= prepared[0].end


def test_prepare_subtitle_segments_does_not_guess_split_timestamps() -> None:
    text = "这是一条超过字幕字符限制但只有整体对齐时间的完整句子。"
    prepared = prepare_subtitle_segments(
        [Segment(start=2.0, end=8.0, text=text)],
        max_chars=12,
    )

    assert [(item.start, item.end, item.text) for item in prepared] == [
        (2.0, 8.0, text)
    ]


def test_markdown_transcript_uses_natural_paragraphs(tmp_path: Path) -> None:
    out_path = tmp_path / "transcript.md"
    segments = [
        Segment(start=0.0, end=2.0, text=f"{'前' * 278}我们终"),
        Segment(start=2.0, end=4.0, text="于来点评一个真正网红的豪宅好吧"),
        Segment(start=4.2, end=6.0, text="这里继续讲设计问题"),
    ]

    write_transcript_markdown(
        segments,
        out_path,
        title="测试视频",
        source_url="https://example.com/video",
        author="tester",
    )

    text = out_path.read_text(encoding="utf-8")
    assert "我们终于来点评一个真正网红的豪宅好吧" in text
    assert "这里继续讲设计问题" in text
    assert "我们终\n\n" not in text
    assert "```json" not in text


def test_plain_transcript_uses_natural_paragraphs(tmp_path: Path) -> None:
    out_path = tmp_path / "transcript.txt"
    segments = [
        Segment(start=0.0, end=1.0, text="这是一段很长内容的开头"),
        Segment(start=1.0, end=2.0, text="它不应该被字幕长度切碎"),
        Segment(start=2.0, end=3.0, text="而应该给 LLM 作为段落上下文"),
    ]

    write_transcript(prepare_subtitle_segments(segments, max_chars=12), out_path)

    text = out_path.read_text(encoding="utf-8")
    assert "这是一段很长内容的开头它不应该被字幕长度切碎而应该给 LLM 作为段落上下文" in text
    assert "\n\n" not in text.strip()


def _high_speed_cjk_text() -> str:
    return "".join(chr(0x4E00 + idx) for idx in range(240))


def _write_pattern_wav(path: Path) -> None:
    rate = 16_000
    parts = [
        (1.2, 440.0, 7000),
        (0.6, 0.0, 0),
        (1.3, 550.0, 7000),
        (0.6, 0.0, 0),
        (1.2, 660.0, 7000),
    ]
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        for seconds, frequency, amplitude in parts:
            frames = int(rate * seconds)
            for idx in range(frames):
                if amplitude == 0:
                    value = 0
                else:
                    value = int(amplitude * math.sin(2 * math.pi * frequency * (idx / rate)))
                wav.writeframesraw(value.to_bytes(2, byteorder="little", signed=True))


def _write_tone_wav(path: Path, *, seconds: float) -> None:
    rate = 16_000
    frames = int(rate * seconds)
    amplitude = 7000
    frequency = 440.0
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        for idx in range(frames):
            value = int(amplitude * math.sin(2 * math.pi * frequency * (idx / rate)))
            wav.writeframesraw(value.to_bytes(2, byteorder="little", signed=True))


def _write_silence_wav(path: Path, *, seconds: float) -> None:
    rate = 16_000
    frames = int(rate * seconds)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(b"\0\0" * frames)
