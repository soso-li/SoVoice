"""Hub atomic capability services shared by HTTP, CLI, and MCP adapters."""

from __future__ import annotations

import json
import re
import tempfile
from copy import deepcopy
from pathlib import Path
from typing import Any

from .asr import (
    build_backend,
    build_configured_segments,
    build_semantic_segments,
    prepare_subtitle_segments,
    segment_payload,
)
from .asr.base import Segment
from .audio import normalize_audio
from .config import AppConfig, load_config
from .pipeline import Pipeline


DIRECT_MODEL_PROFILES = ("default", "mlx_audio_4bit_bf16", "mlx_audio_8bit_bf16")


def transcribe_file(
    *,
    base_dir: Path,
    config: AppConfig,
    media_file: Path,
    asr_override: str | None = None,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="sovoice-atomic-transcribe-") as workspace:
        atomic_config = deepcopy(config)
        atomic_config.workspace_dir = workspace
        pipeline = Pipeline(base_dir=base_dir, config=atomic_config)
        job = pipeline.run(
            url=media_file.resolve().as_uri(),
            asr_override=asr_override,
        )
        job_dir = pipeline.store.job_dir(job)
        rel = (job.get("artifacts") or {}).get("verbose_transcript")
        if not rel:
            raise RuntimeError("transcribe finished without verbose_transcript artifact")
        payload = json.loads((job_dir / rel).read_text(encoding="utf-8"))
    if isinstance(payload, dict):
        payload.setdefault("profile", (job.get("settings") or {}).get("profile"))
    return payload


def align_file_text(
    *,
    config: AppConfig,
    audio_file: Path,
    text: str,
    asr_override: str | None = None,
    language: str | None = None,
) -> dict[str, Any]:
    cleaned = str(text or "").strip()
    if not cleaned:
        raise ValueError("text is required")
    backend = build_backend(config.asr, backend_override=asr_override)
    lang = str(language or config.asr.mlx_audio.language or "auto").strip() or "auto"
    if getattr(backend, "name", "") == "fake":
        segments, words = _fake_alignment(cleaned)
        return _align_payload(
            backend="fake",
            language=lang,
            forced_aligner=None,
            segments=segments,
            words=words,
            fake=True,
        )

    if not hasattr(backend, "align_text"):
        raise RuntimeError(f"ASR backend does not support align-only mode: {getattr(backend, 'name', type(backend).__name__)}")

    with tempfile.TemporaryDirectory(prefix="sovoice-align-") as tmpdir:
        normalized = Path(tmpdir) / "audio_16k_mono.wav"
        normalize_audio(audio_file, normalized)
        segments = backend.align_text(normalized, cleaned, language=lang)  # type: ignore[attr-defined]
        detail = getattr(backend, "last_alignment_detail", {}) or {}
        words = list(detail.get("words") or [])
    return _align_payload(
        backend=str(getattr(backend, "name", "")) or "unknown",
        language=lang,
        forced_aligner=config.asr.mlx_audio.forced_aligner,
        segments=segments,
        words=words,
        fake=False,
    )


def segment_text_or_segments(payload: dict[str, Any], config: AppConfig | None = None) -> dict[str, Any]:
    segments = _segments_from_payload(payload)
    subtitle_segments = prepare_subtitle_segments(segments)
    if config is None:
        semantic = build_semantic_segments(subtitle_segments)
    else:
        duration = max((float(seg.end) for seg in subtitle_segments), default=0.0)
        seg_cfg = config.segmentation
        semantic = build_configured_segments(
            subtitle_segments,
            enabled=seg_cfg.enabled,
            length_limits_enabled=seg_cfg.length_limits_enabled,
            min_chars=seg_cfg.min_chars,
            max_chars=seg_cfg.max_chars,
            padding_enabled=seg_cfg.padding_enabled,
            pad_start_sec=seg_cfg.pad_start_sec,
            pad_end_sec=seg_cfg.pad_end_sec,
            duration_sec=duration or None,
        )
    return {
        "task": "segment",
        "segments": segment_payload(semantic),
        "segments_count": len(semantic),
    }


def models_payload(base_dir: Path) -> dict[str, Any]:
    models = []
    for profile in DIRECT_MODEL_PROFILES:
        cfg = load_config(base_dir, profile=profile)
        models.append(
            {
                "profile": profile,
                "backend": cfg.asr.backend,
                "model": cfg.asr.mlx_audio.model,
                "forced_aligner": cfg.asr.mlx_audio.forced_aligner,
                "language": cfg.asr.mlx_audio.language,
                "strategy": cfg.asr.strategy.mode,
            }
        )
    return {"task": "models", "profiles": models}


def _align_payload(
    *,
    backend: str,
    language: str,
    forced_aligner: str | None,
    segments: list[Segment],
    words: list[dict[str, Any]],
    fake: bool,
) -> dict[str, Any]:
    words_by_segment = _words_by_segment(segments, words)
    return {
        "task": "align",
        "backend": backend,
        "language": language,
        "forced_aligner": forced_aligner,
        "segments": segment_payload(segments, words_by_segment=words_by_segment, include_words=True),
        "words": [{"id": idx, **word} for idx, word in enumerate(words)],
        "words_count": len(words),
        "status": "words_present" if words else "no_words_from_backend",
        "fake": fake,
    }


def _segments_from_payload(payload: dict[str, Any]) -> list[Segment]:
    raw_segments = payload.get("segments")
    if isinstance(raw_segments, list) and raw_segments:
        segments = []
        for item in raw_segments:
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            start = _float_or(item.get("start"), 0.0)
            end = _float_or(item.get("end"), start + _estimated_duration(text))
            segments.append(Segment(start=start, end=max(end, start + 0.2), text=text))
        if segments:
            return segments

    text = str(payload.get("text") or "").strip()
    if not text:
        raise ValueError("text or segments is required")
    return [Segment(start=0.0, end=_estimated_duration(text), text=text)]


def _words_by_segment(segments: list[Segment], words: list[dict[str, Any]]) -> dict[int, list[dict[str, Any]]]:
    grouped: dict[int, list[dict[str, Any]]] = {}
    for word in words:
        idx = word.get("segment_index")
        if idx is None:
            idx = _segment_index_for_word(segments, word)
        try:
            idx_value = int(idx)
        except (TypeError, ValueError):
            continue
        grouped.setdefault(idx_value, []).append(word)
    return grouped


def _segment_index_for_word(segments: list[Segment], word: dict[str, Any]) -> int | None:
    start = _float_or(word.get("start"), -1.0)
    end = _float_or(word.get("end"), start)
    midpoint = start + max(0.0, end - start) / 2.0
    for idx, seg in enumerate(segments):
        if float(seg.start) <= midpoint <= float(seg.end):
            return idx
    return None


def _fake_alignment(text: str) -> tuple[list[Segment], list[dict[str, Any]]]:
    units = _split_words(text)
    cursor = 0.0
    words = []
    for unit in units:
        duration = max(0.12, min(0.6, len(unit) * 0.12))
        words.append(
            {
                "word": unit,
                "start": round(cursor, 3),
                "end": round(cursor + duration, 3),
                "segment_index": 0,
                "score": 1.0,
            }
        )
        cursor += duration
    return [Segment(start=0.0, end=round(max(0.2, cursor), 3), text=text)], words


def _split_words(text: str) -> list[str]:
    if re.search(r"\s", text):
        return [item for item in re.split(r"\s+", text.strip()) if item]
    return [ch for ch in text if not ch.isspace()]


def _estimated_duration(text: str) -> float:
    return round(max(0.2, len(str(text or "").strip()) / 12.0), 3)


def _float_or(value: Any, fallback: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return fallback
