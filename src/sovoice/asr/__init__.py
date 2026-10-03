from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

from sovoice.config import ASRConfig

from .base import ASRBackend, Segment
from .backends.fake import FakeASRBackend
from .mlx_audio_backend import MLXAudioSubprocessBackend
from .segmentation import build_configured_segments, build_semantic_segments


_CJK_RE = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_SENTENCE_END_RE = re.compile(r"[.!?。！？…]$")


def _normalize_backend_name(name: str) -> str:
    return str(name or "").strip().lower().replace("-", "_")


def build_backend(asr_cfg: ASRConfig, backend_override: str | None = None) -> ASRBackend:
    name = _normalize_backend_name(backend_override or asr_cfg.backend)
    if name == "fake":
        return FakeASRBackend()
    if name == "mlx_audio":
        cfg = asr_cfg.mlx_audio
        return MLXAudioSubprocessBackend(
            model=cfg.model,
            forced_aligner=cfg.forced_aligner,
            language=cfg.language,
            output_format=cfg.output_format,
            max_tokens=cfg.max_tokens,
            quality=asr_cfg.quality,
        )
    raise ValueError(f"unsupported ASR backend: {backend_override or asr_cfg.backend}")


def _format_markdown_timestamp(seconds: float) -> str:
    total = max(0, int(float(seconds)))
    hh, rem = divmod(total, 3600)
    mm, ss = divmod(rem, 60)
    if hh > 0:
        return f"{hh:02d}:{mm:02d}:{ss:02d}"
    return f"{mm:02d}:{ss:02d}"


def _clean_segment_text(text: str) -> str:
    return " ".join(str(text or "").strip().split())


def _is_cjk_text(text: str) -> bool:
    cleaned = re.sub(r"\s+", "", str(text or ""))
    if not cleaned:
        return False
    cjk_count = len(_CJK_RE.findall(cleaned))
    return cjk_count >= max(1, len(cleaned) // 3)


def _join_segment_texts(parts: list[str]) -> str:
    cleaned = [_clean_segment_text(part) for part in parts if _clean_segment_text(part)]
    if not cleaned:
        return ""
    joined_raw = "".join(cleaned)
    if _is_cjk_text(joined_raw):
        return joined_raw
    joined = " ".join(cleaned)
    joined = re.sub(r"\s+([,.;:!?])", r"\1", joined)
    joined = re.sub(r"([(\[{])\s+", r"\1", joined)
    return joined.strip()


def _timestamps_are_collapsed(segments: list[Segment]) -> bool:
    if len(segments) < 4:
        return False
    starts = [round(float(seg.start), 2) for seg in segments]
    unique_ratio = len(set(starts)) / len(starts)
    zero_duration = sum(1 for seg in segments if float(seg.end) <= float(seg.start) + 0.05)
    return unique_ratio <= 0.2 and zero_duration / len(segments) >= 0.75


def _spread_segments_over_duration(
    segments: list[Segment],
    duration_sec: float,
) -> list[Segment]:
    if duration_sec <= 0:
        return segments
    weights = [max(1, len(_clean_segment_text(seg.text))) for seg in segments]
    total_weight = float(sum(weights)) or 1.0
    cursor = 0.0
    repaired: list[Segment] = []
    for seg, weight in zip(segments, weights):
        span = duration_sec * (weight / total_weight)
        end = min(duration_sec, cursor + span)
        repaired.append(
            Segment(
                start=round(cursor, 3),
                end=round(end, 3),
                text=seg.text,
                speaker=seg.speaker,
            )
        )
        cursor = end
    return repaired


def prepare_subtitle_segments(
    segments: list[Segment],
    *,
    duration_sec: float | None = None,
    max_chars: int = 32,
    max_duration_sec: float = 6.0,
    max_gap_sec: float = 1.2,
) -> list[Segment]:
    cleaned = [
        Segment(start=float(seg.start), end=float(seg.end), text=_clean_segment_text(seg.text))
        for seg in segments
        if _clean_segment_text(seg.text)
    ]
    if not cleaned:
        return []

    timestamps_collapsed = duration_sec is not None and _timestamps_are_collapsed(cleaned)
    if timestamps_collapsed:
        cleaned = _spread_segments_over_duration(cleaned, float(duration_sec))

    grouped: list[Segment] = []
    current: list[Segment] = []

    def flush() -> None:
        if not current:
            return
        text = _join_segment_texts([seg.text for seg in current])
        if not text:
            current.clear()
            return
        start = float(current[0].start)
        end = max(float(current[-1].end), start + 0.2)
        # Keep the aligner's boundary; splitting one segment would invent timestamps.
        grouped.append(Segment(start=round(start, 3), end=round(end, 3), text=text))
        current.clear()

    for seg in cleaned:
        if not current:
            current.append(seg)
            continue

        candidate_text = _join_segment_texts([item.text for item in [*current, seg]])
        gap = float(seg.start) - float(current[-1].end)
        duration = max(float(seg.end), float(current[-1].end)) - float(current[0].start)
        should_break = (
            (not timestamps_collapsed and gap >= max_gap_sec)
            or (not timestamps_collapsed and duration > max_duration_sec)
            or len(candidate_text) > max_chars
            or bool(_SENTENCE_END_RE.search(str(current[-1].text).strip()))
        )
        if should_break:
            flush()
        current.append(seg)

    flush()
    return _enforce_monotonic_segments(grouped, duration_sec=duration_sec)


def _enforce_monotonic_segments(
    segments: list[Segment],
    *,
    duration_sec: float | None,
) -> list[Segment]:
    normalized: list[Segment] = []
    cursor = 0.0
    limit = float(duration_sec) if duration_sec is not None and duration_sec > 0 else None
    for seg in segments:
        text = _clean_segment_text(seg.text)
        if not text:
            continue
        start = max(float(seg.start), cursor)
        end = max(float(seg.end), start + 0.2)
        if limit is not None:
            if start >= limit:
                break
            end = min(end, limit)
            if end <= start:
                end = min(limit, start + 0.2)
        normalized.append(Segment(start=round(start, 3), end=round(end, 3), text=text))
        cursor = max(cursor, end)
    return normalized


def write_transcript_markdown(
    segments: list[Segment],
    out_path: Path,
    *,
    title: str,
    source_url: str,
    author: str,
) -> None:
    safe_title = str(title or "Untitled").strip() or "Untitled"
    safe_url = str(source_url or "").strip() or "N/A"
    safe_author = str(author or "").strip() or "无作者"

    lines: list[str] = [
        f"# {safe_title}",
        "",
        f"> {safe_url}",
        ">",
        f"> {safe_author}",
        "",
        "## transcript",
        "",
    ]

    has_content = False
    for seg in _build_markdown_paragraphs(segments):
        text = " ".join(str(seg.text or "").strip().split())
        if not text:
            continue
        lines.append(f"{_format_markdown_timestamp(seg.start)} {text}")
        lines.append("")
        has_content = True

    if not has_content:
        lines.append("(空内容)")
        lines.append("")

    lines.extend(
        [
            "--- 由 SoVoice 生成 ---",
            "",
        ]
    )
    out_path.write_text("\n".join(lines), encoding="utf-8")


def _build_markdown_paragraphs(
    segments: list[Segment],
    *,
    max_chars: int = 900,
    max_duration_sec: float = 180.0,
    max_gap_sec: float = 3.0,
) -> list[Segment]:
    paragraphs: list[Segment] = []
    current: list[Segment] = []

    def flush() -> None:
        if not current:
            return
        text = _join_segment_texts([seg.text for seg in current])
        if text:
            paragraphs.append(
                Segment(
                    start=round(float(current[0].start), 3),
                    end=round(max(float(current[-1].end), float(current[0].start) + 0.2), 3),
                    text=text,
                )
            )
        current.clear()

    for raw in segments:
        seg = Segment(
            start=float(raw.start),
            end=float(raw.end),
            text=_clean_segment_text(raw.text),
        )
        if not seg.text:
            continue
        if not current:
            current.append(seg)
            continue

        gap = float(seg.start) - float(current[-1].end)
        if gap >= max_gap_sec:
            flush()
            current.append(seg)
            continue

        candidate_text = _join_segment_texts([item.text for item in [*current, seg]])
        duration = max(float(seg.end), float(current[-1].end)) - float(current[0].start)
        if duration > max_duration_sec or len(candidate_text) > max_chars:
            current.append(seg)
            flush()
            continue
        current.append(seg)

    flush()
    return paragraphs


def write_transcript(segments: list[Segment], out_path: Path) -> None:
    text = "\n\n".join(seg.text for seg in _build_markdown_paragraphs(segments))
    out_path.write_text(text + "\n", encoding="utf-8")



def write_srt(segments: list[Segment], out_path: Path) -> None:
    lines: list[str] = []
    for idx, seg in enumerate(segments, start=1):
        text = str(seg.text or "").strip()
        if not text:
            continue
        lines.extend(
            [
                str(idx),
                f"{_format_srt_timestamp(seg.start)} --> {_format_srt_timestamp(seg.end)}",
                text,
                "",
            ]
        )
    out_path.write_text("\n".join(lines), encoding="utf-8")


def _format_srt_timestamp(seconds: float) -> str:
    millis_total = max(0, int(round(float(seconds) * 1000)))
    hours, rem = divmod(millis_total, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def write_timed_segments(segments: list[Segment], out_path: Path) -> None:
    payload = [
        {
            "start": round(seg.start, 3),
            "end": round(seg.end, 3),
            "text": seg.text,
            "speaker": str(seg.speaker or ""),
        }
        for seg in segments
    ]
    out_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def segment_payload(
    segments: list[Segment],
    *,
    words_by_segment: dict[int, list[dict[str, Any]]] | None = None,
    include_words: bool = False,
) -> list[dict[str, Any]]:
    payload: list[dict[str, Any]] = []
    for idx, seg in enumerate(segments):
        item: dict[str, Any] = {
            "id": idx,
            "start": round(float(seg.start), 3),
            "end": round(float(seg.end), 3),
            "text": str(seg.text or ""),
            "speaker": str(seg.speaker or ""),
        }
        if include_words:
            item["words"] = list((words_by_segment or {}).get(idx, []))
        payload.append(item)
    return payload


def write_semantic_segments(segments: list[Segment], out_path: Path) -> None:
    out_path.write_text(
        json.dumps(segment_payload(segments), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def write_words(words: list[dict[str, Any]], out_path: Path) -> None:
    payload = []
    for idx, word in enumerate(words):
        payload.append({"id": idx, **word})
    out_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def write_verbose_transcript(
    *,
    out_path: Path,
    duration: float | None,
    language: str,
    text: str,
    segments: list[Segment],
    words_by_segment: dict[int, list[dict[str, Any]]],
    pipeline: list[dict[str, Any]],
    quality: dict[str, Any],
) -> None:
    payload = {
        "task": "transcribe",
        "duration": round(float(duration), 3) if duration is not None else None,
        "language": str(language or "auto"),
        "text": str(text or ""),
        "segments": segment_payload(
            segments,
            words_by_segment=words_by_segment,
            include_words=True,
        ),
        "pipeline": pipeline,
        "quality": quality,
    }
    alignment = next((stage for stage in pipeline if stage.get("stage") == "align"), None)
    if alignment:
        payload["alignment"] = {key: value for key, value in alignment.items() if key != "stage"}
    out_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
