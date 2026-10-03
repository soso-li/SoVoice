from __future__ import annotations

import re

from .base import Segment


_CJK_RE = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_SENTENCE_END_RE = re.compile(r"[.!?。！？…]$")
_SOFT_BREAK_RE = re.compile(r"([.!?。！？…；;，,、])")


def build_semantic_segments(
    segments: list[Segment],
    *,
    min_chars: int = 12,
    max_chars: int = 180,
    max_gap_sec: float = 1.5,
    max_duration_sec: float = 20.0,
) -> list[Segment]:
    cleaned = [
        Segment(start=float(seg.start), end=float(seg.end), text=_clean_text(seg.text))
        for seg in segments
        if _clean_text(seg.text)
    ]
    if not cleaned:
        return []

    grouped: list[Segment] = []
    current: list[Segment] = []

    def flush() -> None:
        if not current:
            return
        text = _join_texts([seg.text for seg in current])
        if not text:
            current.clear()
            return
        start = float(current[0].start)
        end = max(float(current[-1].end), start + 0.2)
        pieces = _split_text(text, max_chars=max_chars)
        if len(pieces) <= 1:
            grouped.append(Segment(start=round(start, 3), end=round(end, 3), text=text))
            current.clear()
            return
        total_chars = sum(max(1, len(piece)) for piece in pieces) or 1
        cursor = start
        span = max(0.2, end - start)
        for piece in pieces:
            part_span = span * (max(1, len(piece)) / total_chars)
            part_end = min(end, cursor + part_span)
            grouped.append(
                Segment(
                    start=round(cursor, 3),
                    end=round(max(part_end, cursor + 0.2), 3),
                    text=piece,
                )
            )
            cursor = part_end
        current.clear()

    for seg in cleaned:
        if not current:
            current.append(seg)
            continue

        gap = float(seg.start) - float(current[-1].end)
        candidate_text = _join_texts([item.text for item in [*current, seg]])
        current_text = _join_texts([item.text for item in current])
        duration = max(float(seg.end), float(current[-1].end)) - float(current[0].start)
        should_break = (
            gap >= max_gap_sec
            or duration > max_duration_sec
            or len(candidate_text) > max_chars
            or (
                len(current_text) >= min_chars
                and bool(_SENTENCE_END_RE.search(str(current[-1].text).strip()))
            )
        )
        if should_break:
            flush()
        current.append(seg)

    flush()
    return _enforce_monotonic(grouped)


def build_configured_segments(
    segments: list[Segment],
    *,
    enabled: bool = True,
    length_limits_enabled: bool = False,
    min_chars: int = 12,
    max_chars: int = 160,
    padding_enabled: bool = True,
    pad_start_sec: float = 0.2,
    pad_end_sec: float = 0.2,
    duration_sec: float | None = None,
) -> list[Segment]:
    source = _enforce_monotonic(
        [
            Segment(start=float(seg.start), end=float(seg.end), text=_clean_text(seg.text))
            for seg in segments
            if _clean_text(seg.text)
        ]
    )
    if not source:
        return []

    if enabled:
        semantic = build_semantic_segments(
            source,
            min_chars=max(1, int(min_chars)) if length_limits_enabled else 1,
            max_chars=max(1, int(max_chars)) if length_limits_enabled else 1_000_000,
        )
    else:
        semantic = source

    if not padding_enabled:
        return semantic

    return pad_segment_boundaries(
        semantic,
        pad_start_sec=pad_start_sec,
        pad_end_sec=pad_end_sec,
        duration_sec=duration_sec,
    )


def pad_segment_boundaries(
    segments: list[Segment],
    *,
    pad_start_sec: float,
    pad_end_sec: float,
    duration_sec: float | None = None,
) -> list[Segment]:
    start_pad = max(0.0, float(pad_start_sec))
    end_pad = max(0.0, float(pad_end_sec))
    limit = float(duration_sec) if duration_sec is not None and duration_sec > 0 else None
    padded: list[Segment] = []
    for seg in segments:
        start = max(0.0, float(seg.start) - start_pad)
        end = max(start + 0.2, float(seg.end) + end_pad)
        if limit is not None:
            end = min(end, limit)
            if end <= start:
                start = max(0.0, min(start, limit - 0.2))
                end = min(limit, start + 0.2)
        padded.append(
            Segment(
                start=round(start, 3),
                end=round(end, 3),
                text=str(seg.text or ""),
            )
        )
    return padded


def _clean_text(text: str) -> str:
    return " ".join(str(text or "").strip().split())


def _is_cjk_text(text: str) -> bool:
    cleaned = re.sub(r"\s+", "", str(text or ""))
    if not cleaned:
        return False
    return len(_CJK_RE.findall(cleaned)) >= max(1, len(cleaned) // 3)


def _join_texts(parts: list[str]) -> str:
    cleaned = [_clean_text(part) for part in parts if _clean_text(part)]
    if not cleaned:
        return ""
    joined_raw = "".join(cleaned)
    if _is_cjk_text(joined_raw):
        return joined_raw
    joined = " ".join(cleaned)
    joined = re.sub(r"\s+([,.;:!?])", r"\1", joined)
    return joined.strip()


def _split_text(text: str, *, max_chars: int) -> list[str]:
    cleaned = _clean_text(text)
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]
    tokens = [part for part in _SOFT_BREAK_RE.split(cleaned) if part]
    chunks: list[str] = []
    current = ""
    idx = 0
    while idx < len(tokens):
        part = tokens[idx]
        if idx + 1 < len(tokens) and _SOFT_BREAK_RE.fullmatch(tokens[idx + 1]):
            part = f"{part}{tokens[idx + 1]}"
            idx += 2
        else:
            idx += 1
        candidate = f"{current}{part}" if _is_cjk_text(f"{current}{part}") else f"{current} {part}".strip()
        if current and len(candidate) > max_chars:
            chunks.extend(_split_long_text(current, max_chars=max_chars))
            current = part
        else:
            current = candidate
    if current:
        chunks.extend(_split_long_text(current, max_chars=max_chars))
    return chunks


def _split_long_text(text: str, *, max_chars: int) -> list[str]:
    cleaned = _clean_text(text)
    if len(cleaned) <= max_chars:
        return [cleaned] if cleaned else []
    return [cleaned[idx : idx + max_chars] for idx in range(0, len(cleaned), max_chars)]


def _enforce_monotonic(segments: list[Segment]) -> list[Segment]:
    out: list[Segment] = []
    cursor = 0.0
    for seg in segments:
        text = _clean_text(seg.text)
        if not text:
            continue
        start = max(float(seg.start), cursor)
        end = max(float(seg.end), start + 0.2)
        out.append(Segment(start=round(start, 3), end=round(end, 3), text=text))
        cursor = max(cursor, end)
    return out
