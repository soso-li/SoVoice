from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


def active_word_at(
    words: Sequence[Mapping[str, Any]],
    timestamp_sec: float,
) -> Mapping[str, Any] | None:
    """Return the single word active at timestamp_sec, if any."""

    try:
        timestamp = float(timestamp_sec)
    except (TypeError, ValueError):
        return None
    for word in words:
        span = _span(word)
        if span is None:
            continue
        start, end = span
        if start <= timestamp < end:
            return word
    return None


def validate_word_timeline(
    words: Sequence[Mapping[str, Any]],
    *,
    segments: Sequence[Mapping[str, Any]] | None = None,
    tolerance_sec: float = 0.12,
) -> None:
    spans: list[tuple[float, float, Mapping[str, Any]]] = []
    previous_start: float | None = None
    previous_end: float | None = None
    tolerance = max(0.0, float(tolerance_sec))

    for index, word in enumerate(words):
        span = _span(word)
        if span is None:
            raise ValueError(f"word {index} has invalid start/end")
        start, end = span
        if end <= start:
            raise ValueError(f"word {index} end must be greater than start")
        if previous_start is not None and start < previous_start:
            raise ValueError(f"word {index} starts before previous word")
        if previous_end is not None and start < previous_end - tolerance:
            raise ValueError(f"word {index} overlaps previous word")
        spans.append((start, end, word))
        previous_start = start
        previous_end = end

    for segment_index, segment in enumerate(segments or []):
        segment_span = _span(segment)
        if segment_span is None:
            continue
        seg_start, seg_end = segment_span
        inside = [
            (start, end)
            for start, end, _word in spans
            if start >= seg_start - tolerance and end <= seg_end + tolerance
        ]
        if not inside:
            raise ValueError(f"segment {segment_index} has no covering words")
        if inside[0][0] > seg_start + tolerance:
            raise ValueError(f"segment {segment_index} starts before first word")
        if inside[-1][1] < seg_end - tolerance:
            raise ValueError(f"segment {segment_index} ends after last word")
        for word_index, ((_, prev_end), (next_start, _)) in enumerate(zip(inside, inside[1:]), start=1):
            if next_start - prev_end > tolerance:
                raise ValueError(f"segment {segment_index} has a word gap before word {word_index}")


def _span(item: Mapping[str, Any]) -> tuple[float, float] | None:
    try:
        start = float(item.get("start"))
        end = float(item.get("end"))
    except (TypeError, ValueError):
        return None
    if not (start == start and end == end):
        return None
    return start, end
