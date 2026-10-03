from __future__ import annotations

import re
import math


SRT_TIMELINE_RE = re.compile(
    r"^(\d{2,}):([0-5]\d):([0-5]\d),(\d{3})\s+-->\s+"
    r"(\d{2,}):([0-5]\d):([0-5]\d),(\d{3})$"
)


def parse_srt_timeline(value: str) -> tuple[int, int] | None:
    match = SRT_TIMELINE_RE.fullmatch(value.strip())
    if match is None:
        return None
    parts = [int(part) for part in match.groups()]
    return parts_to_ms(parts[:4]), parts_to_ms(parts[4:])


def parts_to_ms(parts: list[int]) -> int:
    hours, minutes, seconds, milliseconds = parts
    return (((hours * 60 + minutes) * 60 + seconds) * 1000) + milliseconds


def timeline_is_obviously_incomplete(
    *,
    first_start_ms: int,
    last_end_ms: int,
    max_gap_ms: int,
    media_duration_seconds: float | None,
) -> bool:
    if media_duration_seconds is None:
        return False
    duration_ms = media_duration_seconds * 1000
    return (
        last_end_ms < duration_ms * 0.6
        or first_start_ms > duration_ms * 0.2
        or max_gap_ms > duration_ms * 0.4
    )


def positive_float(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 and math.isfinite(parsed) else None
