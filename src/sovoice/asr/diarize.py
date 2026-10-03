from __future__ import annotations

from dataclasses import dataclass
import importlib
from pathlib import Path
from typing import Any, Iterable, Mapping

from sovoice.config import DiarizationConfig

from .base import Segment


@dataclass(frozen=True)
class SpeakerTurn:
    start: float
    end: float
    speaker: str


@dataclass(frozen=True)
class DiarizationResult:
    backend: str
    status: str
    turns: list[SpeakerTurn]
    reason: str = ""


def diarize_audio(audio_file: Path, config: DiarizationConfig) -> DiarizationResult:
    backend = _normalize_backend(config.backend)
    if not config.enabled:
        return DiarizationResult(backend=backend, status="disabled", turns=[])
    if backend in {"sherpa_onnx", "sherpa", "3d_speaker"}:
        return _diarize_with_sherpa_onnx(audio_file, config)
    raise ValueError(f"unsupported diarization backend: {config.backend}")


def assign_speakers_to_segments(
    segments: list[Segment],
    turns: Iterable[SpeakerTurn | Mapping[str, Any]],
) -> list[Segment]:
    normalized_turns = normalize_speaker_turns(turns)
    if not normalized_turns:
        return [
            Segment(start=seg.start, end=seg.end, text=seg.text, speaker="")
            for seg in segments
        ]
    return [
        Segment(
            start=seg.start,
            end=seg.end,
            text=seg.text,
            speaker=_speaker_for_segment(seg, normalized_turns),
        )
        for seg in segments
    ]


def normalize_speaker_turns(turns: Iterable[SpeakerTurn | Mapping[str, Any]]) -> list[SpeakerTurn]:
    normalized: list[SpeakerTurn] = []
    for turn in turns:
        if isinstance(turn, SpeakerTurn):
            start = turn.start
            end = turn.end
            speaker = turn.speaker
        else:
            start = turn.get("start", 0.0)
            end = turn.get("end", start)
            speaker = turn.get("speaker") or turn.get("label") or turn.get("speaker_id")
        try:
            start_value = max(0.0, float(start))
            end_value = max(start_value, float(end))
        except (TypeError, ValueError):
            continue
        speaker_text = str(speaker or "").strip()
        if not speaker_text or end_value <= start_value:
            continue
        normalized.append(
            SpeakerTurn(
                start=round(start_value, 3),
                end=round(end_value, 3),
                speaker=speaker_text,
            )
        )
    return sorted(normalized, key=lambda item: (item.start, item.end, item.speaker))


def diarization_stage(result: DiarizationResult, enabled: bool) -> dict[str, Any]:
    speakers = {turn.speaker for turn in result.turns if turn.speaker}
    return {
        "stage": "diarize",
        "enabled": bool(enabled),
        "backend": result.backend,
        "status": result.status,
        "speaker_count": len(speakers),
        "segments_count": len(result.turns),
        **({"reason": result.reason} if result.reason else {}),
    }


def _speaker_for_segment(segment: Segment, turns: list[SpeakerTurn]) -> str:
    start = float(segment.start)
    end = max(start, float(segment.end))
    best_speaker = ""
    best_overlap = 0.0
    for turn in turns:
        overlap = min(end, turn.end) - max(start, turn.start)
        if overlap > best_overlap:
            best_overlap = overlap
            best_speaker = turn.speaker
    return best_speaker


def _diarize_with_sherpa_onnx(
    _audio_file: Path,
    config: DiarizationConfig,
) -> DiarizationResult:
    try:
        sherpa_onnx = importlib.import_module("sherpa_onnx")
    except ImportError:
        return DiarizationResult(
            backend="sherpa_onnx",
            status="dependency_missing",
            turns=[],
            reason="install the diarization extra to enable local speaker labels",
        )
    if not getattr(sherpa_onnx, "OfflineSpeakerDiarization", None):
        return DiarizationResult(
            backend="sherpa_onnx",
            status="unsupported_api",
            turns=[],
            reason="installed sherpa_onnx does not expose OfflineSpeakerDiarization",
        )
    if not str(config.model or "").strip():
        return DiarizationResult(
            backend="sherpa_onnx",
            status="model_missing",
            turns=[],
            reason="diarization.model is not configured",
        )
    return DiarizationResult(
        backend="sherpa_onnx",
        status="unconfigured",
        turns=[],
        reason="sherpa_onnx model wiring is optional and must provide local turns",
    )


def _normalize_backend(name: str) -> str:
    return str(name or "").strip().lower().replace("-", "_")
