from __future__ import annotations

from dataclasses import asdict, dataclass, field
import re
import zlib
from typing import Any, Iterable

from .base import Segment


_CJK_RE = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_SPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class ASRQualityIssue:
    code: str
    message: str


@dataclass(frozen=True)
class ASRQualityResult:
    ok: bool
    stage: str
    metrics: dict[str, Any]
    issues: list[ASRQualityIssue]
    warnings: list[ASRQualityIssue] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "stage": self.stage,
            "metrics": self.metrics,
            "issues": [asdict(issue) for issue in self.issues],
            "warnings": [asdict(issue) for issue in self.warnings],
        }


class ASRQualityError(RuntimeError):
    def __init__(
        self,
        stage: str,
        result: ASRQualityResult,
        *,
        chunk_index: int | None = None,
    ) -> None:
        self.stage = stage
        self.result = result
        self.chunk_index = chunk_index
        issue_codes = ", ".join(issue.code for issue in result.issues) or "unknown"
        chunk = f" chunk={chunk_index}" if chunk_index is not None else ""
        super().__init__(f"ASR quality failed at {stage}{chunk}: {issue_codes}")


def analyze_text_quality(
    text: str,
    quality_cfg: Any,
    *,
    stage: str,
    duration_sec: float | None = None,
) -> ASRQualityResult:
    if not _enabled(quality_cfg):
        return ASRQualityResult(ok=True, stage=stage, metrics={}, issues=[])

    raw_text = str(text or "")
    cleaned = _SPACE_RE.sub("", raw_text)
    cjk_chars = _CJK_RE.findall(cleaned)
    cjk_text = "".join(cjk_chars)
    encoded = raw_text.encode("utf-8")
    duration = float(duration_sec) if duration_sec and duration_sec > 0 else None
    max_repeated_unit_repeats = int(_cfg(quality_cfg, "max_repeated_unit_repeats", 12))
    metrics: dict[str, Any] = {
        "char_count": len(cleaned),
        "cjk_char_count": len(cjk_text),
        "compression_ratio": round(
            len(encoded) / max(1, len(zlib.compress(encoded))),
            3,
        )
        if encoded
        else 0.0,
        "max_same_char_run": _max_same_cjk_char_run(cleaned),
        "max_repeated_unit_repeats": _max_repeated_cjk_unit_repeats(
            cjk_text,
            min_repeats=max_repeated_unit_repeats,
        ),
        "dominant_char_ratio": _max_dominant_char_ratio(cjk_text),
    }
    if duration:
        metrics["duration_sec"] = round(duration, 3)
        metrics["cjk_chars_per_sec"] = round(len(cjk_text) / duration, 3)

    issues: list[ASRQualityIssue] = []
    warnings: list[ASRQualityIssue] = []
    if metrics["compression_ratio"] > 2.4:
        issues.append(
            ASRQualityIssue(
                code="compression_ratio",
                message="transcription is excessively repetitive",
            )
        )
    max_same_char_run = int(_cfg(quality_cfg, "max_same_char_run", 24))
    if metrics["max_same_char_run"] >= max_same_char_run:
        issues.append(
            ASRQualityIssue(
                code="same_char_run",
                message=f"same CJK character repeated {metrics['max_same_char_run']} times",
            )
        )

    if metrics["max_repeated_unit_repeats"] >= max_repeated_unit_repeats:
        issues.append(
            ASRQualityIssue(
                code="repeated_unit",
                message=(
                    "short CJK unit repeated "
                    f"{metrics['max_repeated_unit_repeats']} times"
                ),
            )
        )

    if (
        len(cjk_text) >= 120
        and metrics["dominant_char_ratio"] >= 0.65
        and len(set(cjk_text[: min(len(cjk_text), 400)])) <= 8
    ):
        issues.append(
            ASRQualityIssue(
                code="low_entropy_window",
                message="CJK text window has very low character diversity",
            )
        )

    max_chars_per_sec = float(_cfg(quality_cfg, "max_chars_per_sec", 12.0))
    if duration and metrics["cjk_chars_per_sec"] > max_chars_per_sec:
        warnings.append(
            ASRQualityIssue(
                code="chars_per_sec",
                message=f"CJK character rate exceeds {max_chars_per_sec:g}/sec",
            )
        )

    return ASRQualityResult(
        ok=not issues,
        stage=stage,
        metrics=metrics,
        issues=issues,
        warnings=warnings,
    )


def analyze_segments_quality(
    segments: Iterable[Segment],
    quality_cfg: Any,
    *,
    stage: str,
    duration_sec: float | None = None,
) -> ASRQualityResult:
    segment_list = list(segments)
    if segment_list:
        start = min(float(seg.start) for seg in segment_list)
        end = max(float(seg.end) for seg in segment_list)
        inferred_duration = max(0.0, end - start)
    else:
        inferred_duration = 0.0
    duration = duration_sec if duration_sec is not None else inferred_duration
    text_result = analyze_text_quality(
        "".join(str(seg.text or "") for seg in segment_list),
        quality_cfg,
        stage=stage,
        duration_sec=duration,
    )
    if not _enabled(quality_cfg):
        return text_result

    burst_len = _max_repetitive_short_segment_burst(segment_list, quality_cfg)
    dense_fast_count, max_segment_cps = _dense_fast_segment_stats(segment_list, quality_cfg)
    metrics = dict(text_result.metrics)
    metrics["segment_count"] = len(segment_list)
    metrics["max_repetitive_short_segment_burst"] = burst_len
    metrics["dense_fast_segment_count"] = dense_fast_count
    metrics["max_segment_cjk_chars_per_sec"] = max_segment_cps
    issues = list(text_result.issues)
    warnings = list(text_result.warnings)
    if burst_len >= 5:
        issues.append(
            ASRQualityIssue(
                code="repetitive_short_segments",
                message=f"{burst_len} consecutive dense repetitive short segments",
            )
        )
    if dense_fast_count:
        issues.append(
            ASRQualityIssue(
                code="dense_segment_rate",
                message=f"{dense_fast_count} short segment(s) exceed local CJK rate",
            )
        )

    return ASRQualityResult(
        ok=not issues,
        stage=stage,
        metrics=metrics,
        issues=issues,
        warnings=warnings,
    )


def _enabled(quality_cfg: Any) -> bool:
    return bool(_cfg(quality_cfg, "enabled", True))


def _cfg(quality_cfg: Any, key: str, default: Any) -> Any:
    if quality_cfg is None:
        return default
    if isinstance(quality_cfg, dict):
        return quality_cfg.get(key, default)
    return getattr(quality_cfg, key, default)


def _max_same_cjk_char_run(text: str) -> int:
    best = 0
    prev = ""
    run = 0
    for char in text:
        if not _CJK_RE.fullmatch(char):
            prev = ""
            run = 0
            continue
        if char == prev:
            run += 1
        else:
            prev = char
            run = 1
        best = max(best, run)
    return best


def _max_repeated_cjk_unit_repeats(text: str, *, min_repeats: int = 12) -> int:
    whole_text_repeats = _whole_text_repeat_count(text)
    min_repeats = max(2, int(min_repeats or 12))
    if whole_text_repeats >= min_repeats:
        return whole_text_repeats
    compressed_repeats = _compressed_repetition_repeats(text, min_repeats=min_repeats)
    if compressed_repeats >= min_repeats:
        return compressed_repeats

    best = 0
    max_unit_size = min(128, max(1, len(text) // min_repeats))
    hashes, powers = _rolling_hashes(text)

    def hash_slice(start: int, length: int) -> int:
        return (hashes[start + length] - hashes[start] * powers[length]) & 0xFFFFFFFFFFFFFFFF

    for unit_size in range(1, max_unit_size + 1):
        if len(text) < unit_size * 2:
            continue
        start = 0
        while start <= len(text) - unit_size:
            unit_hash = hash_slice(start, unit_size)
            if (
                start + (2 * unit_size) > len(text)
                or hash_slice(start + unit_size, unit_size) != unit_hash
            ):
                start += 1
                continue
            unit = text[start : start + unit_size]
            if text[start + unit_size : start + (2 * unit_size)] != unit:
                start += 1
                continue
            repeats = 1
            cursor = start + unit_size
            while (
                cursor + unit_size <= len(text)
                and hash_slice(cursor, unit_size) == unit_hash
                and text[cursor : cursor + unit_size] == unit
            ):
                repeats += 1
                cursor += unit_size
            best = max(best, repeats)
            start = max(start + 1, cursor - unit_size + 1)
    return max(best, whole_text_repeats)


def _rolling_hashes(text: str) -> tuple[list[int], list[int]]:
    base = 1_000_003
    mask = 0xFFFFFFFFFFFFFFFF
    hashes = [0] * (len(text) + 1)
    powers = [1] * (len(text) + 1)
    for idx, char in enumerate(text):
        hashes[idx + 1] = ((hashes[idx] * base) + ord(char)) & mask
        powers[idx + 1] = (powers[idx] * base) & mask
    return hashes, powers


def _compressed_repetition_repeats(text: str, *, min_repeats: int) -> int:
    if len(text) < max(240, min_repeats * 20):
        return 0
    raw = text.encode("utf-8")
    compressed = zlib.compress(raw, level=1)
    if len(compressed) / max(1, len(raw)) <= 0.35:
        return min_repeats
    return 0


def _whole_text_repeat_count(text: str) -> int:
    if len(text) < 2:
        return len(text)
    prefix = [0] * len(text)
    for idx in range(1, len(text)):
        cursor = prefix[idx - 1]
        while cursor > 0 and text[idx] != text[cursor]:
            cursor = prefix[cursor - 1]
        if text[idx] == text[cursor]:
            cursor += 1
        prefix[idx] = cursor
    period = len(text) - prefix[-1]
    if period < len(text) and len(text) % period == 0:
        return len(text) // period
    return 1


def _max_dominant_char_ratio(text: str, window_size: int = 200) -> float:
    if not text:
        return 0.0
    if len(text) <= window_size:
        return _dominant_char_ratio(text)
    best = 0.0
    step = max(1, window_size // 4)
    for start in range(0, len(text) - window_size + 1, step):
        best = max(best, _dominant_char_ratio(text[start : start + window_size]))
    return round(best, 3)


def _dominant_char_ratio(text: str) -> float:
    if not text:
        return 0.0
    counts: dict[str, int] = {}
    for char in text:
        counts[char] = counts.get(char, 0) + 1
    return max(counts.values()) / len(text)


def _max_repetitive_short_segment_burst(
    segments: list[Segment],
    quality_cfg: Any,
) -> int:
    max_same_char_run = int(_cfg(quality_cfg, "max_same_char_run", 24))
    burst = 0
    best = 0
    for seg in segments:
        text = _SPACE_RE.sub("", str(seg.text or ""))
        cjk_text = "".join(_CJK_RE.findall(text))
        duration = max(0.0, float(seg.end) - float(seg.start))
        dense_short = duration <= 0.35 and len(cjk_text) >= max(12, max_same_char_run // 2)
        repetitive = (
            _max_same_cjk_char_run(cjk_text) >= max(8, max_same_char_run // 2)
            or _dominant_char_ratio(cjk_text) >= 0.75
        )
        if dense_short and repetitive:
            burst += 1
            best = max(best, burst)
        else:
            burst = 0
    return best


def _dense_fast_segment_stats(
    segments: list[Segment],
    quality_cfg: Any,
) -> tuple[int, float]:
    max_chars_per_sec = float(_cfg(quality_cfg, "max_chars_per_sec", 12.0))
    local_limit = max_chars_per_sec * 4.0
    count = 0
    max_rate = 0.0
    for seg in segments:
        text = _SPACE_RE.sub("", str(seg.text or ""))
        cjk_len = len(_CJK_RE.findall(text))
        duration = max(0.0, float(seg.end) - float(seg.start))
        if duration <= 0:
            if cjk_len >= 12:
                count += 1
            continue
        rate = cjk_len / duration
        max_rate = max(max_rate, rate)
        if cjk_len >= 12 and rate > local_limit:
            count += 1
    return count, round(max_rate, 3)
