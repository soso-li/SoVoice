from __future__ import annotations

from array import array
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache
import json
from pathlib import Path
import sys
from typing import Iterable
import wave

from sovoice.config import ASRStrategyConfig

from .base import Segment


@dataclass(frozen=True)
class AudioChunk:
    index: int
    path: Path
    start: float
    end: float


@dataclass(frozen=True)
class ChunkPlan:
    mode: str
    chunks: list[AudioChunk]
    manifest: dict


def build_chunk_plan(audio_file: Path, work_dir: Path, strategy: ASRStrategyConfig) -> ChunkPlan:
    mode = _normalized_mode(strategy.mode)
    duration = _probe_wav_duration(audio_file)
    max_chunk_sec = float(strategy.max_chunk_sec)
    if max_chunk_sec <= 0:
        raise ValueError("asr.strategy.max_chunk_sec must be greater than zero")

    if mode == "silero_vad":
        boundaries = silero_boundaries(
            audio_file,
            strategy=strategy,
            duration=duration,
        )
        split_mode = "silero_vad"
    else:
        boundaries = _fixed_boundaries(duration, max_chunk_sec)
        split_mode = "fixed"

    chunks_dir = work_dir / "asr_audio_chunks"
    chunks = _write_chunks(audio_file, chunks_dir, boundaries)
    return ChunkPlan(
        mode=mode,
        chunks=chunks,
        manifest={
            "mode": mode,
            "duration_sec": duration,
            "strategy": _strategy_record(strategy, mode),
            "max_chunk_sec": max_chunk_sec,
            "split_mode": split_mode,
            "chunks": [_chunk_record(chunk) for chunk in chunks],
        },
    )


def silero_boundaries(
    audio_file: Path,
    *,
    strategy: ASRStrategyConfig,
    duration: float | None = None,
    max_chunk_sec: float | None = None,
) -> list[tuple[float, float]]:
    from silero_vad import get_speech_timestamps

    source_duration = _probe_wav_duration(audio_file) if duration is None else float(duration)
    chunk_limit = float(max_chunk_sec or strategy.max_chunk_sec)
    if chunk_limit <= 0:
        raise ValueError("asr.strategy.max_chunk_sec must be greater than zero")
    timestamps = get_speech_timestamps(
        _read_silero_wav(audio_file),
        _shared_silero_vad(),
        sampling_rate=16_000,
        return_seconds=False,
        threshold=float(strategy.silero_threshold),
        min_speech_duration_ms=int(strategy.silero_min_speech_duration_ms),
        max_speech_duration_s=chunk_limit,
        min_silence_duration_ms=int(strategy.silero_min_silence_duration_ms),
        speech_pad_ms=int(strategy.silero_speech_pad_ms),
    )
    speech: list[tuple[float, float]] = []
    for item in timestamps or []:
        parsed = _parse_timestamp_pair(item)
        if parsed is None:
            continue
        start, end = parsed
        start = max(0.0, min(source_duration, start / 16_000))
        end = max(0.0, min(source_duration, end / 16_000))
        if end > start:
            speech.append((start, end))

    boundaries: list[tuple[float, float]] = []
    max_gap = max(0.0, float(strategy.silero_max_gap_sec))
    for start, end in sorted(speech):
        if (
            boundaries
            and start - boundaries[-1][1] <= max_gap
            and end - boundaries[-1][0] <= chunk_limit
        ):
            boundaries[-1] = (boundaries[-1][0], round(end, 3))
        else:
            boundaries.append((round(start, 3), round(end, 3)))
    return boundaries


@lru_cache(maxsize=1)
def _shared_silero_vad():
    try:
        from silero_vad import load_silero_vad
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            "Silero VAD is unavailable; install the locked sovoice dependencies"
        ) from exc
    return load_silero_vad(onnx=True)


def _read_silero_wav(audio_file: Path) -> array:
    with wave.open(str(audio_file), "rb") as wav:
        if wav.getnchannels() != 1 or wav.getsampwidth() != 2 or wav.getframerate() != 16_000:
            raise RuntimeError("Silero VAD expects normalized 16 kHz mono PCM s16le wav")
        samples = array("h")
        samples.frombytes(wav.readframes(wav.getnframes()))
    if sys.byteorder != "little":
        samples.byteswap()
    return array("f", (sample / 32768.0 for sample in samples))


def _parse_timestamp_pair(item: object) -> tuple[float, float] | None:
    try:
        if isinstance(item, dict):
            start = item.get("start", item.get("start_time"))
            end = item.get("end", item.get("end_time"))
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            start, end = item[0], item[1]
        else:
            return None
        return float(start), float(end)
    except (TypeError, ValueError):
        return None


def offset_segments(segments: Iterable[Segment], offset_sec: float) -> list[Segment]:
    offset = float(offset_sec)
    return [
        Segment(
            start=round(max(0.0, float(seg.start) + offset), 3),
            end=round(max(0.0, float(seg.end) + offset), 3),
            text=seg.text,
        )
        for seg in segments
    ]


def merge_overlapping_segments(segments: Iterable[Segment]) -> list[Segment]:
    ordered = sorted(
        (seg for seg in segments if str(seg.text or "").strip()),
        key=lambda item: (float(item.start), float(item.end), item.text),
    )
    merged: list[Segment] = []
    for seg in ordered:
        text_key = _text_key(seg.text)
        if merged:
            prev = merged[-1]
            prev_key = _text_key(prev.text)
            overlaps = float(seg.start) <= float(prev.end) + 0.05
            if overlaps and _near_duplicate_text(prev_key, text_key):
                if seg.end > prev.end:
                    merged[-1] = Segment(start=prev.start, end=seg.end, text=prev.text)
                continue
        merged.append(seg)
    return merged


def write_chunk_manifest(plan: ChunkPlan, path: Path) -> None:
    path.write_text(json.dumps(plan.manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _normalized_mode(value: str) -> str:
    mode = str(value or "silero_vad").strip().lower()
    if mode in {"fixed", "fixed_chunks"}:
        return "fixed_chunks"
    if mode in {"silero_vad", "qwen_silero_vad"}:
        return "silero_vad"
    raise ValueError("asr.strategy.mode must be silero_vad or fixed_chunks")


def _probe_wav_duration(path: Path) -> float:
    try:
        with wave.open(str(path), "rb") as wav:
            rate = wav.getframerate()
            frames = wav.getnframes()
            return round(frames / float(rate), 3) if rate > 0 else 0.0
    except Exception:
        return 0.0


def _fixed_boundaries(duration: float, max_chunk_sec: float) -> list[tuple[float, float]]:
    boundaries: list[tuple[float, float]] = []
    start = 0.0
    while start < duration:
        end = min(duration, start + max_chunk_sec)
        boundaries.append((round(start, 3), round(end, 3)))
        start = end
    return boundaries


def _write_chunks(
    audio_file: Path,
    chunks_dir: Path,
    boundaries: list[tuple[float, float]],
) -> list[AudioChunk]:
    chunks_dir.mkdir(parents=True, exist_ok=True)
    chunks: list[AudioChunk] = []
    with wave.open(str(audio_file), "rb") as src:
        params = src.getparams()
        rate = src.getframerate()
        total_frames = src.getnframes()
        for index, (start, end) in enumerate(boundaries, start=1):
            first_frame = min(total_frames, max(0, int(start * rate)))
            last_frame = min(total_frames, max(first_frame, int(end * rate)))
            src.setpos(first_frame)
            raw = src.readframes(last_frame - first_frame)
            path = chunks_dir / f"chunk_{index:03d}.wav"
            with wave.open(str(path), "wb") as out:
                out.setparams(params)
                out.writeframes(raw)
            chunks.append(
                AudioChunk(
                    index=index,
                    path=path,
                    start=round(start, 3),
                    end=round(end, 3),
                )
            )
    return chunks


def _text_key(text: str) -> str:
    return " ".join(str(text or "").lower().split())


def _near_duplicate_text(left: str, right: str) -> bool:
    if min(len(left), len(right)) < 4:
        return False
    if left == right:
        return True
    shorter, longer = sorted((left, right), key=len)
    if shorter in longer and len(shorter) / max(1, len(longer)) >= 0.6:
        return True
    return SequenceMatcher(None, left, right).ratio() >= 0.88


def _chunk_record(chunk: AudioChunk) -> dict:
    return {
        "index": chunk.index,
        "path": str(chunk.path),
        "start": chunk.start,
        "end": chunk.end,
        "duration_sec": round(max(0.0, float(chunk.end) - float(chunk.start)), 3),
        "copied": True,
    }


def _strategy_record(strategy: ASRStrategyConfig, mode: str) -> dict:
    record = {
        "mode": mode,
        "max_chunk_sec": strategy.max_chunk_sec,
        "parallel_chunks": strategy.parallel_chunks,
    }
    if mode == "silero_vad":
        record.update(
            {
                "silero_threshold": strategy.silero_threshold,
                "silero_min_speech_duration_ms": strategy.silero_min_speech_duration_ms,
                "silero_min_silence_duration_ms": strategy.silero_min_silence_duration_ms,
                "silero_speech_pad_ms": strategy.silero_speech_pad_ms,
                "silero_max_gap_sec": strategy.silero_max_gap_sec,
            }
        )
    return record
