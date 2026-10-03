from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from html import unescape
import json
import re
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

from .download.base import DownloadError as MediaDownloadError
from .subtitle_timeline import (
    parse_srt_timeline,
    parts_to_ms,
    positive_float,
    timeline_is_obviously_incomplete,
)


_VTT_TIMELINE_RE = re.compile(
    r"^(?:(\d{1,}):)?([0-5]?\d):([0-5]\d)[.,](\d{3})\s+-->\s+"
    r"(?:(\d{1,}):)?([0-5]?\d):([0-5]\d)[.,](\d{3})(?:\s+.*)?$"
)
_FORMAT_PRIORITY = {"srt": 0, "vtt": 1, "json3": 2}
_MAX_PLATFORM_METADATA_BYTES = 2 * 1024 * 1024
_MAX_PLATFORM_SUBTITLE_BYTES = 32 * 1024 * 1024
_TRANSLATION_MARKERS = (
    "translated",
    "translation",
    "auto-translate",
    "自动翻译",
    "翻译",
)


class PlatformSourceUnavailableError(RuntimeError):
    pass


class PlatformCaptionProbeError(RuntimeError):
    pass


@dataclass(frozen=True)
class PlatformCaption:
    main_transcript: str
    srt: str
    subtitle_source: str
    language: str
    raw_subtitle: str
    raw_format: str
    media_duration_seconds: float | None = None
    original_language: str = ""
    track_language: str = ""
    platform: str = ""
    track_id: str = ""
    fetched_at: str = ""
    selection_basis: str = ""


@dataclass(frozen=True)
class _ParsedCaption:
    transcript: str
    srt: str
    first_start_ms: int
    last_end_ms: int
    max_gap_ms: int


class YtDlpCaptionAdapter:
    def __init__(
        self,
        *,
        extract_info: Callable[[str], dict[str, Any]] | None = None,
        fetch_text: Callable[[str], str] | None = None,
    ) -> None:
        self._extract_info = extract_info or _extract_info_with_ytdlp
        self._fetch_text = fetch_text or _fetch_caption_text

    def fetch(
        self,
        url: str,
        *,
        platform: str,
        allow_automatic: bool = True,
    ) -> PlatformCaption | None:
        if platform not in {"youtube", "bilibili"}:
            return None
        try:
            info = self._extract_info(url)
        except Exception as exc:
            if is_download_source_unavailable_error(exc):
                raise PlatformSourceUnavailableError(str(exc)) from exc
            if _is_expected_probe_error(exc):
                raise PlatformCaptionProbeError(str(exc)) from exc
            raise
        if not isinstance(info, dict):
            raise ValueError("platform metadata must be an object")

        original_value = str(
            info.get("language") or info.get("original_language") or ""
        ).strip()
        original_language = _normalize_language(original_value)
        if original_language is None:
            original_language = _explicit_auto_original_language(info, platform)
        duration = positive_float(info.get("duration"))
        if duration is None:
            return None

        for source, tracks in _platform_track_groups(info, platform):
            if source == "platform_auto" and not allow_automatic:
                continue
            candidates = _candidate_tracks(
                tracks,
                original_language=original_language,
                allow_unique_unknown=source == "platform_auto",
            )
            for language_key, item in candidates:
                raw_format = str(item.get("ext") or "").strip().lower()
                raw_subtitle = str(item.get("data") or "")
                try:
                    if not raw_subtitle:
                        caption_url = str(item.get("url") or "").strip()
                        if not caption_url:
                            continue
                        raw_subtitle = self._fetch_text(caption_url)
                    if (
                        len(raw_subtitle.encode("utf-8"))
                        > _MAX_PLATFORM_SUBTITLE_BYTES
                    ):
                        raise ValueError("platform response exceeds size limit")
                    parsed = _parse_caption(raw_subtitle, raw_format)
                except (OSError, UnicodeError, ValueError):
                    continue
                if not _caption_is_usable(parsed, duration):
                    continue
                language = original_value or _display_language(language_key)
                return PlatformCaption(
                    main_transcript=parsed.transcript,
                    srt=parsed.srt,
                    subtitle_source=source,
                    language=language,
                    raw_subtitle=raw_subtitle,
                    raw_format=raw_format,
                    media_duration_seconds=duration,
                    original_language=original_value or original_language or language,
                    track_language=_display_language(language_key),
                    platform=platform,
                    track_id=str(
                        item.get("id")
                        or item.get("name")
                        or f"{language_key}:{raw_format}"
                    ),
                    fetched_at=datetime.now(UTC).isoformat(),
                    selection_basis=(
                        "human_original_priority"
                        if source == "platform_human"
                        else "auto_original_fallback"
                    ),
                )
        return None


def fetch_platform_caption(
    *,
    url: str,
    platform: str,
    allow_automatic: bool = True,
) -> PlatformCaption | None:
    return YtDlpCaptionAdapter().fetch(
        url,
        platform=platform,
        allow_automatic=allow_automatic,
    )


def validate_platform_caption_submission(
    *,
    raw_subtitle: str,
    raw_format: str,
    main_transcript: str,
    srt: str,
    original_language: str,
    track_language: str,
    is_translated: bool,
) -> None:
    if is_translated:
        raise ValueError("translated platform subtitles are not accepted")
    original = _normalize_language(original_language)
    track = _normalize_language(track_language)
    if not _languages_match(track, original):
        raise ValueError("platform subtitle track is not in the original language")
    parsed = _parse_caption(raw_subtitle, raw_format)
    if re.sub(r"\s+", "", parsed.transcript) != re.sub(r"\s+", "", main_transcript):
        raise ValueError("platform source subtitle does not match main_transcript")
    if parsed.srt != srt:
        raise ValueError("platform source subtitle does not match normalized srt")


def _extract_info_with_ytdlp(url: str) -> dict[str, Any]:
    from yt_dlp import YoutubeDL

    options = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "listsubtitles": True,
    }
    with YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=False)
        if isinstance(info, dict) and urlparse(url).hostname in {
            "bilibili.com",
            "www.bilibili.com",
        }:
            _annotate_bilibili_subtitle_provenance(ydl, info)
    if not isinstance(info, dict):
        raise ValueError("yt-dlp did not return media metadata")
    return info


def _annotate_bilibili_subtitle_provenance(ydl: Any, info: dict[str, Any]) -> None:
    video_id = str(info.get("id") or "").split("_p", 1)[0]
    if not video_id:
        return
    try:
        with ydl.urlopen(
            f"https://api.bilibili.com/x/player/pagelist?bvid={video_id}&jsonp=jsonp"
        ) as page_response:
            pages = json.loads(
                _read_response_limited(
                    page_response,
                    max_bytes=_MAX_PLATFORM_METADATA_BYTES,
                ).decode("utf-8")
            ).get("data")
        if not isinstance(pages, list) or not pages:
            return
        part_match = re.search(r"_p(\d+)$", str(info.get("id") or ""))
        part_index = max(0, int(part_match.group(1)) - 1) if part_match else 0
        cid = pages[min(part_index, len(pages) - 1)].get("cid")
        with ydl.urlopen(
            f"https://api.bilibili.com/x/player/v2?bvid={video_id}&cid={cid}"
        ) as player_response:
            player = json.loads(
                _read_response_limited(
                    player_response,
                    max_bytes=_MAX_PLATFORM_METADATA_BYTES,
                ).decode("utf-8")
            )
        records = player.get("data", {}).get("subtitle", {}).get("subtitles", [])
    except (AttributeError, IndexError, OSError, TypeError, ValueError):
        return
    if isinstance(records, list):
        _apply_bilibili_subtitle_provenance(info, records)


def _apply_bilibili_subtitle_provenance(
    info: dict[str, Any],
    records: list[Any],
) -> None:
    tracks = info.get("subtitles")
    if not isinstance(tracks, dict):
        return
    offsets: dict[str, int] = {}
    for record in records:
        if not isinstance(record, dict):
            continue
        language = str(record.get("lan") or "")
        items = tracks.get(language)
        if not isinstance(items, list):
            continue
        index = offsets.get(language, 0)
        offsets[language] = index + 1
        if index >= len(items) or not isinstance(items[index], dict):
            continue
        ai_type = record.get("ai_type")
        if isinstance(ai_type, int) and not isinstance(ai_type, bool):
            items[index]["bilibili_ai_type"] = ai_type
            if ai_type not in {0, 1}:
                items[index]["is_translated"] = True
        if record.get("lan_doc"):
            items[index]["name"] = str(record["lan_doc"])


def _platform_track_groups(
    info: dict[str, Any],
    platform: str,
) -> list[tuple[str, dict[str, Any]]]:
    subtitles = info.get("subtitles")
    automatic = info.get("automatic_captions")
    human_tracks = subtitles if isinstance(subtitles, dict) else {}
    auto_tracks = automatic if isinstance(automatic, dict) else {}
    if platform != "bilibili":
        return [
            ("platform_human", human_tracks),
            ("platform_auto", auto_tracks),
        ]

    bilibili_human: dict[str, list[dict[str, Any]]] = {}
    bilibili_auto: dict[str, list[dict[str, Any]]] = {
        str(language): list(items)
        for language, items in auto_tracks.items()
        if isinstance(items, list)
    }
    for language, items in human_tracks.items():
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            target = (
                bilibili_human
                if item.get("bilibili_ai_type") == 0
                else bilibili_auto
                if item.get("bilibili_ai_type") == 1
                else None
            )
            if target is not None:
                target.setdefault(str(language), []).append(item)
    return [
        ("platform_human", bilibili_human),
        ("platform_auto", bilibili_auto),
    ]


def _fetch_caption_text(url: str) -> str:
    request = Request(url, headers={"User-Agent": "SoVoice/0.1"})
    with urlopen(request, timeout=30) as response:
        return _read_response_limited(
            response,
            max_bytes=_MAX_PLATFORM_SUBTITLE_BYTES,
        ).decode("utf-8-sig")


def _read_response_limited(response: Any, *, max_bytes: int) -> bytes:
    data = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("platform response exceeds size limit")
    return data


def _candidate_tracks(
    tracks: dict[str, Any],
    *,
    original_language: str | None,
    allow_unique_unknown: bool,
) -> list[tuple[str, dict[str, Any]]]:
    candidates: list[tuple[str, dict[str, Any]]] = []
    for language_key, raw_items in tracks.items():
        if not isinstance(raw_items, list):
            continue
        normalized_language = _normalize_language(str(language_key))
        if original_language is not None and not _languages_match(
            normalized_language,
            original_language,
        ):
            continue
        for raw in raw_items:
            if not isinstance(raw, dict) or _is_translated_track(str(language_key), raw):
                continue
            ext = str(raw.get("ext") or "").strip().lower()
            if ext not in _FORMAT_PRIORITY:
                continue
            candidates.append((str(language_key), raw))

    if original_language is None:
        explicit_originals = [
            candidate
            for candidate in candidates
            if _is_explicit_original_track(candidate[0])
            or candidate[1].get("bilibili_ai_type") in {0, 1}
        ]
        if explicit_originals:
            candidates = explicit_originals
        language_set = {
            _normalize_language(language_key)
            for language_key, _ in candidates
            if _normalize_language(language_key) is not None
        }
        if not explicit_originals and (
            not allow_unique_unknown or len(language_set) != 1
        ):
            return []
    candidates.sort(
        key=lambda candidate: (
            _FORMAT_PRIORITY[str(candidate[1].get("ext") or "").lower()],
            str(candidate[1].get("name") or ""),
            str(candidate[1].get("url") or ""),
        )
    )
    return candidates


def _is_explicit_original_track(language_key: str) -> bool:
    normalized = str(language_key or "").strip().lower()
    return normalized.startswith("ai-") or normalized.endswith("-orig")


def _normalize_language(value: str) -> str | None:
    normalized = str(value or "").strip().lower().replace("_", "-")
    if not normalized:
        return None
    if normalized.startswith("ai-"):
        normalized = normalized[3:]
    if normalized.endswith("-orig"):
        normalized = normalized[:-5]
    return normalized or None


def _display_language(language_key: str) -> str:
    value = str(language_key or "").strip()
    if value.lower().startswith("ai-"):
        return value[3:]
    if value.lower().endswith("-orig"):
        return value[:-5]
    return value


def _languages_match(candidate: str | None, original: str | None) -> bool:
    if candidate is None or original is None:
        return False
    if candidate == original:
        return True
    candidate_parts = candidate.split("-")
    original_parts = original.split("-")
    return (
        candidate_parts[0] == original_parts[0]
        and (len(candidate_parts) == 1 or len(original_parts) == 1)
    )


def _is_translated_track(language_key: str, item: dict[str, Any]) -> bool:
    if item.get("is_translated") is True:
        return True
    source_language = _normalize_language(str(item.get("source_language") or ""))
    item_language = _normalize_language(language_key)
    if source_language is not None and item_language is not None:
        if source_language != item_language:
            return True
    caption_url = str(item.get("url") or "")
    if parse_qs(urlparse(caption_url).query).get("tlang"):
        return True
    label = f"{language_key} {item.get('name') or ''}".lower()
    return any(marker in label for marker in _TRANSLATION_MARKERS)


def _explicit_auto_original_language(
    info: dict[str, Any],
    platform: str,
) -> str | None:
    track_sets: list[dict[str, Any]] = []
    tracks = info.get("automatic_captions")
    if isinstance(tracks, dict):
        track_sets.append(tracks)
    if platform == "bilibili" and isinstance(info.get("subtitles"), dict):
        track_sets.append(
            {
                language: [
                    item
                    for item in items
                    if isinstance(item, dict) and item.get("bilibili_ai_type") == 1
                ]
                for language, items in info["subtitles"].items()
                if isinstance(items, list)
            }
        )
    languages = {
        language
        for track_set in track_sets
        for key, items in track_set.items()
        if items and (
            _is_explicit_original_track(str(key)) or platform == "bilibili"
        )
        if (language := _normalize_language(str(key))) is not None
    }
    return next(iter(languages)) if len(languages) == 1 else None


def _caption_is_usable(parsed: _ParsedCaption, duration: float | None) -> bool:
    if not parsed.transcript.strip() or parsed.last_end_ms <= 0:
        return False
    return not timeline_is_obviously_incomplete(
        first_start_ms=parsed.first_start_ms,
        last_end_ms=parsed.last_end_ms,
        max_gap_ms=parsed.max_gap_ms,
        media_duration_seconds=duration,
    )


def _parse_caption(raw: str, raw_format: str) -> _ParsedCaption:
    if raw_format == "srt":
        return _parse_srt(raw)
    if raw_format == "vtt":
        return _parse_vtt(raw)
    if raw_format == "json3":
        return _parse_json3(raw)
    raise ValueError(f"unsupported caption format: {raw_format}")


def _parse_srt(raw: str) -> _ParsedCaption:
    blocks = re.split(r"\n\s*\n", raw.replace("\r\n", "\n").strip())
    cues: list[tuple[int, int, str]] = []
    for block in blocks:
        lines = block.splitlines()
        if len(lines) < 3:
            raise ValueError("platform SRT contains an invalid cue")
        timeline = parse_srt_timeline(lines[1])
        if timeline is None:
            raise ValueError("platform SRT contains an invalid cue")
        start, end = timeline
        text = _plain_caption_text(lines[2:])
        if text and end > start:
            cues.append((start, end, text))
    return _build_parsed_caption(cues)


def _parse_vtt(raw: str) -> _ParsedCaption:
    blocks = re.split(r"\n\s*\n", raw.replace("\r\n", "\n").lstrip("\ufeff").strip())
    cues: list[tuple[int, int, str]] = []
    for block in blocks:
        lines = block.splitlines()
        if not lines or lines[0].strip().upper().startswith(("WEBVTT", "NOTE", "STYLE")):
            continue
        timeline_index = next(
            (index for index, line in enumerate(lines) if "-->" in line),
            None,
        )
        if timeline_index is None:
            continue
        timeline = _VTT_TIMELINE_RE.fullmatch(lines[timeline_index].strip())
        if timeline is None:
            raise ValueError("platform WebVTT contains an invalid cue")
        values = [int(value or 0) for value in timeline.groups()]
        start = parts_to_ms(values[:4])
        end = parts_to_ms(values[4:])
        text = _plain_caption_text(lines[timeline_index + 1 :])
        if text and end > start:
            cues.append((start, end, text))
    return _build_parsed_caption(cues)


def _parse_json3(raw: str) -> _ParsedCaption:
    payload = json.loads(raw)
    events = payload.get("events") if isinstance(payload, dict) else None
    if not isinstance(events, list):
        raise ValueError("platform JSON3 caption has no events")
    cues: list[tuple[int, int, str]] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        try:
            start = int(event["tStartMs"])
            duration = int(event.get("dDurationMs") or 1)
        except (KeyError, TypeError, ValueError):
            continue
        segments = event.get("segs")
        if not isinstance(segments, list):
            continue
        text = _plain_caption_text(
            [str(segment.get("utf8") or "") for segment in segments if isinstance(segment, dict)]
        )
        if text:
            cues.append((start, start + max(1, duration), text))
    return _build_parsed_caption(cues)


def _plain_caption_text(lines: list[str]) -> str:
    text = " ".join(" ".join(lines).split())
    return " ".join(unescape(re.sub(r"<[^>]+>", "", text)).split())


def _build_parsed_caption(cues: list[tuple[int, int, str]]) -> _ParsedCaption:
    if not cues:
        raise ValueError("platform caption contains no usable cues")
    if any(cues[index][0] < cues[index - 1][0] for index in range(1, len(cues))):
        raise ValueError("platform caption cues are not ordered")
    srt_blocks = [
        f"{index}\n{_format_srt_time(start)} --> {_format_srt_time(end)}\n{text}"
        for index, (start, end, text) in enumerate(cues, start=1)
    ]
    return _ParsedCaption(
        transcript="\n".join(text for _, _, text in cues) + "\n",
        srt="\n\n".join(srt_blocks) + "\n",
        first_start_ms=min(start for start, _, _ in cues),
        last_end_ms=max(end for _, end, _ in cues),
        max_gap_ms=_maximum_cue_gap(cues),
    )


def _maximum_cue_gap(cues: list[tuple[int, int, str]]) -> int:
    ordered = sorted(cues, key=lambda cue: (cue[0], cue[1]))
    previous_end = ordered[0][1]
    maximum = 0
    for start, end, _ in ordered[1:]:
        maximum = max(maximum, start - previous_end)
        previous_end = max(previous_end, end)
    return maximum


def _format_srt_time(milliseconds: int) -> str:
    hours, remainder = divmod(max(0, milliseconds), 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def is_download_source_unavailable_error(exc: Exception) -> bool:
    message = str(exc).lower()
    if not isinstance(exc, MediaDownloadError) and not _is_ytdlp_download_error(exc):
        return False
    explicit_removal = any(
        marker in message
        for marker in (
            "http error 404",
            "404 not found",
            "private video",
            "video has been removed",
            "video unavailable",
            "this video is unavailable",
            "稿件不可见",
            "视频不存在",
        )
    )
    return explicit_removal


def _is_expected_probe_error(exc: Exception) -> bool:
    if isinstance(exc, (OSError, UnicodeError, ValueError)):
        return True
    return _is_ytdlp_download_error(exc)


def _is_ytdlp_download_error(exc: Exception) -> bool:
    return (
        exc.__class__.__name__ == "DownloadError"
        and exc.__class__.__module__.startswith("yt_dlp")
    )
