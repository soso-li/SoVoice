from __future__ import annotations

import json
import math
from pathlib import Path
import wave

import sovoice.pipeline as pipeline_module
from sovoice.asr.base import Segment
from sovoice.asr.diarize import (
    DiarizationResult,
    SpeakerTurn,
    assign_speakers_to_segments,
    diarize_audio,
)
from sovoice.config import DiarizationConfig, load_config


def test_assign_speakers_to_segments_handles_two_and_single_speaker() -> None:
    segments = [
        Segment(start=0.0, end=1.0, text="first"),
        Segment(start=1.0, end=2.0, text="second"),
    ]

    two_speaker = assign_speakers_to_segments(
        segments,
        [
            SpeakerTurn(start=0.0, end=1.0, speaker="SPEAKER_00"),
            SpeakerTurn(start=1.0, end=2.0, speaker="SPEAKER_01"),
        ],
    )
    assert {segment.speaker for segment in two_speaker} == {"SPEAKER_00", "SPEAKER_01"}

    single_speaker = assign_speakers_to_segments(
        segments,
        [SpeakerTurn(start=0.0, end=2.0, speaker="SPEAKER_00")],
    )
    assert {segment.speaker for segment in single_speaker} == {"SPEAKER_00"}


def test_missing_diarization_dependency_returns_empty_speakers(tmp_path: Path) -> None:
    result = diarize_audio(
        tmp_path / "sample.wav",
        DiarizationConfig(enabled=True, backend="sherpa_onnx"),
    )

    assert result.turns == []
    assert result.status in {"dependency_missing", "model_missing", "unsupported_api", "unconfigured"}
    assigned = assign_speakers_to_segments([Segment(0.0, 1.0, "hello")], result.turns)
    assert assigned[0].speaker == ""


def test_pipeline_writes_diarization_speakers(monkeypatch, tmp_path: Path) -> None:
    class LocalFakeASRBackend:
        def transcribe(self, _audio_file: Path) -> list[Segment]:
            return [
                Segment(start=0.0, end=1.0, text="first speaker"),
                Segment(start=2.5, end=3.5, text="second speaker"),
            ]

    def fake_diarize(_audio_file: Path, _config: DiarizationConfig) -> DiarizationResult:
        return DiarizationResult(
            backend="test",
            status="speakers_present",
            turns=[
                SpeakerTurn(start=0.0, end=1.0, speaker="SPEAKER_00"),
                SpeakerTurn(start=2.5, end=3.5, speaker="SPEAKER_01"),
            ],
        )

    base_dir = _make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    monkeypatch.setattr(pipeline_module, "build_backend", lambda *_args, **_kwargs: LocalFakeASRBackend())
    monkeypatch.setattr(pipeline_module, "diarize_audio", fake_diarize)

    config = load_config(base_dir)
    config.workspace_dir = str(workspace)
    config.asr.backend = "fake"
    config.asr.strategy.mode = "fixed_chunks"
    pipeline = pipeline_module.Pipeline(base_dir, config)
    job = pipeline.store.create(
        url="fake://diarization",
        asr_backend="fake",
    )
    job_dir = pipeline.store.job_dir(job)
    audio_path = job_dir / "asr_input_16k_mono.wav"
    _write_test_wav(audio_path)
    pipeline_module.set_artifact(job, "normalized_audio", audio_path, job_dir)
    job["duration_sec"] = 4.0
    pipeline.store.save(job)

    pipeline._step_transcribe(job)  # noqa: SLF001

    verbose = json.loads((job_dir / "verbose_transcript.json").read_text(encoding="utf-8"))
    timed = json.loads((job_dir / "timed_segments.json").read_text(encoding="utf-8"))
    speakers = {item["speaker"] for item in verbose["segments"]}
    assert speakers == {"SPEAKER_00", "SPEAKER_01"}
    assert {item["speaker"] for item in timed} == speakers
    diarize_stage = next(stage for stage in verbose["pipeline"] if stage["stage"] == "diarize")
    assert diarize_stage["speaker_count"] == 2


def _make_base_dir(path: Path) -> Path:
    base_dir = path / "base"
    templates = base_dir / "templates"
    templates.mkdir(parents=True)
    (templates / "questions.default.md").write_text("## Questions\n- Summarize.\n", encoding="utf-8")
    return base_dir


def _write_test_wav(path: Path) -> None:
    sample_rate = 16_000
    frames = sample_rate
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        for idx in range(frames):
            value = int(8000 * math.sin(2 * math.pi * 440.0 * (idx / sample_rate)))
            wav.writeframesraw(value.to_bytes(2, byteorder="little", signed=True))
