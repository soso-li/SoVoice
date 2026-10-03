from __future__ import annotations

import pytest
import yt_dlp

import sovoice.platform_captions as platform_module
from sovoice.download.base import DownloadError as MediaDownloadError

from sovoice.platform_captions import (
    _MAX_PLATFORM_METADATA_BYTES,
    _MAX_PLATFORM_SUBTITLE_BYTES,
    PlatformSourceUnavailableError,
    YtDlpCaptionAdapter,
    _apply_bilibili_subtitle_provenance,
    _extract_info_with_ytdlp,
    _read_response_limited,
)


def _srt(text: str, *, end: str = "00:01:30,000") -> str:
    return f"1\n00:00:00,000 --> {end}\n{text}\n"


def test_real_ytdlp_adapter_requests_subtitle_metadata(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class FakeYdl:
        def __init__(self, options):
            captured.update(options)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def extract_info(self, _url, *, download):
            assert download is False
            return {"id": "video", "subtitles": {}}

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYdl)

    assert _extract_info_with_ytdlp("https://youtu.be/gated")["id"] == "video"
    assert captured["skip_download"] is True
    assert captured["listsubtitles"] is True


@pytest.mark.parametrize(
    "limit",
    [_MAX_PLATFORM_METADATA_BYTES, _MAX_PLATFORM_SUBTITLE_BYTES],
)
def test_platform_response_size_limit_rejects_extra_byte(limit: int) -> None:
    class OversizedResponse:
        @staticmethod
        def read(size):
            assert size == limit + 1
            return b"x" * size

    with pytest.raises(ValueError, match="size limit"):
        _read_response_limited(OversizedResponse(), max_bytes=limit)


def test_inline_platform_subtitle_uses_same_size_limit(monkeypatch) -> None:
    monkeypatch.setattr(platform_module, "_MAX_PLATFORM_SUBTITLE_BYTES", 16)
    adapter = YtDlpCaptionAdapter(
        extract_info=lambda _url: {
            "language": "en",
            "duration": 90,
            "subtitles": {"en": [{"ext": "srt", "data": "x" * 17}]},
        }
    )

    assert adapter.fetch("https://youtu.be/inline-too-large", platform="youtube") is None


def test_youtube_prefers_human_original_language_caption() -> None:
    documents = {
        "https://caption.test/human-en": _srt("Human caption"),
        "https://caption.test/auto-en": _srt("Automatic caption"),
    }
    adapter = YtDlpCaptionAdapter(
        extract_info=lambda _url: {
            "language": "en",
            "duration": 100,
            "subtitles": {
                "en": [
                    {
                        "ext": "srt",
                        "url": "https://caption.test/human-en",
                        "name": "English",
                    }
                ]
            },
            "automatic_captions": {
                "en": [
                    {
                        "ext": "srt",
                        "url": "https://caption.test/auto-en",
                        "name": "English (auto-generated)",
                    }
                ]
            },
        },
        fetch_text=lambda url: documents[url],
    )

    result = adapter.fetch("https://youtu.be/captioned", platform="youtube")

    assert result is not None
    assert result.subtitle_source == "platform_human"
    assert result.language == "en"
    assert result.main_transcript == "Human caption\n"
    assert "Human caption" in result.srt
    assert result.raw_format == "srt"


def test_youtube_tries_every_human_candidate_before_auto_caption() -> None:
    adapter = YtDlpCaptionAdapter(
        extract_info=lambda _url: {
            "language": "en",
            "duration": 100,
            "subtitles": {
                "en": [
                    {"ext": "srt", "data": "malformed", "name": "A"},
                    {"ext": "vtt", "data": (
                        "WEBVTT\n\n00:00:00.000 --> 00:01:20.000\n"
                        "Second human candidate\n"
                    ), "name": "B"},
                ]
            },
            "automatic_captions": {
                "en": [{"ext": "srt", "data": _srt("Automatic contender")}]
            },
        },
    )

    result = adapter.fetch("https://youtu.be/multiple-human", platform="youtube")

    assert result is not None
    assert result.subtitle_source == "platform_human"
    assert result.main_transcript == "Second human candidate\n"



def test_youtube_uses_original_auto_caption_but_never_translation() -> None:
    documents = {
        "https://caption.test/auto-es": _srt("Texto original"),
        "https://caption.test/translated-en?tlang=en": _srt("Translated text"),
    }
    adapter = YtDlpCaptionAdapter(
        extract_info=lambda _url: {
            "language": "es",
            "duration": 100,
            "subtitles": {},
            "automatic_captions": {
                "es": [
                    {
                        "ext": "srt",
                        "url": "https://caption.test/auto-es",
                        "name": "Spanish (auto-generated)",
                    }
                ],
                "en": [
                    {
                        "ext": "srt",
                        "url": "https://caption.test/translated-en?tlang=en",
                        "name": "English (translated)",
                    }
                ],
            },
        },
        fetch_text=lambda url: documents[url],
    )

    result = adapter.fetch("https://youtu.be/auto-captioned", platform="youtube")

    assert result is not None
    assert result.subtitle_source == "platform_auto"
    assert result.language == "es"
    assert result.main_transcript == "Texto original\n"
    assert "Translated text" not in result.raw_subtitle


def test_bilibili_accepts_ai_caption_for_original_chinese() -> None:
    vtt = """WEBVTT

00:00:00.000 --> 00:01:20.000
哔哩哔哩自动字幕
"""
    adapter = YtDlpCaptionAdapter(
        extract_info=lambda _url: {
            "language": "zh-Hans",
            "duration": 90,
            "subtitles": {},
            "automatic_captions": {
                "ai-zh": [
                    {
                        "ext": "vtt",
                        "url": "https://caption.test/bili-ai",
                        "name": "中文（AI 生成）",
                    }
                ]
            },
        },
        fetch_text=lambda _url: vtt,
    )

    result = adapter.fetch(
        "https://www.bilibili.com/video/BV1PubFixtBB/",
        platform="bilibili",
    )

    assert result is not None
    assert result.subtitle_source == "platform_auto"
    assert result.language == "zh-Hans"
    assert result.main_transcript == "哔哩哔哩自动字幕\n"
    assert result.srt.startswith("1\n00:00:00,000 --> 00:01:20,000")


def test_bilibili_real_extractor_shape_preserves_human_over_ai_priority() -> None:
    info = {
        "duration": 90,
        "subtitles": {
            "zh-Hans": [
                {"ext": "srt", "data": _srt("AI caption")},
                {"ext": "srt", "data": _srt("Human caption")},
            ]
        },
    }
    _apply_bilibili_subtitle_provenance(
        info,
        [
            {"lan": "zh-Hans", "lan_doc": "中文 AI", "ai_type": 1},
            {"lan": "zh-Hans", "lan_doc": "中文", "ai_type": 0},
        ],
    )
    adapter = YtDlpCaptionAdapter(extract_info=lambda _url: info)

    result = adapter.fetch(
        "https://www.bilibili.com/video/BV1realshape",
        platform="bilibili",
    )

    assert result is not None
    assert result.subtitle_source == "platform_human"
    assert result.main_transcript == "Human caption\n"


def test_bilibili_unclassified_subtitle_falls_back() -> None:
    adapter = YtDlpCaptionAdapter(
        extract_info=lambda _url: {
            "language": "zh-Hans",
            "duration": 90,
            "subtitles": {
                "zh-Hans": [{"ext": "srt", "data": _srt("Unclassified")}]
            },
        }
    )

    assert adapter.fetch(
        "https://www.bilibili.com/video/BV1unknown",
        platform="bilibili",
    ) is None


@pytest.mark.parametrize("language_key", ["en-orig", "ai-zh"])
def test_auto_original_track_works_without_top_level_language(language_key: str) -> None:
    adapter = YtDlpCaptionAdapter(
        extract_info=lambda _url: {
            "duration": 90,
            "automatic_captions": {
                language_key: [{"ext": "srt", "data": _srt("Original auto")}],
                "fr": [{"ext": "srt", "data": _srt("Traduction")}],
            },
        },
    )

    result = adapter.fetch("https://youtu.be/no-language", platform="youtube")

    assert result is not None
    assert result.subtitle_source == "platform_auto"
    assert result.main_transcript == "Original auto\n"


def test_unique_normal_auto_track_works_without_top_level_language() -> None:
    adapter = YtDlpCaptionAdapter(
        extract_info=lambda _url: {
            "duration": 90,
            "automatic_captions": {
                "en": [{"ext": "srt", "data": _srt("Original auto")}],
                "fr": [
                    {
                        "ext": "srt",
                        "url": "https://caption.test/fr?tlang=fr",
                        "name": "French translated",
                    }
                ],
            },
        },
    )

    result = adapter.fetch("https://youtu.be/normal-key", platform="youtube")

    assert result is not None
    assert result.language == "en"
    assert result.main_transcript == "Original auto\n"


def test_explicit_auto_original_language_beats_unverified_human_translation() -> None:
    adapter = YtDlpCaptionAdapter(
        extract_info=lambda _url: {
            "duration": 90,
            "subtitles": {
                "en": [{"ext": "srt", "data": _srt("Human translation")}]
            },
            "automatic_captions": {
                "ai-zh": [{"ext": "srt", "data": _srt("自动原文")}]
            },
        },
    )

    result = adapter.fetch("https://youtu.be/inferred-original", platform="youtube")

    assert result is not None
    assert result.subtitle_source == "platform_auto"
    assert result.main_transcript == "自动原文\n"


def test_ambiguous_normal_auto_tracks_without_top_level_language_fall_back() -> None:
    adapter = YtDlpCaptionAdapter(
        extract_info=lambda _url: {
            "duration": 90,
            "automatic_captions": {
                "en": [{"ext": "srt", "data": _srt("English")}],
                "zh": [{"ext": "srt", "data": _srt("中文")}],
            },
        },
    )

    assert adapter.fetch("https://youtu.be/ambiguous", platform="youtube") is None


def test_unexpected_caption_candidate_error_is_not_silently_swallowed() -> None:
    adapter = YtDlpCaptionAdapter(
        extract_info=lambda _url: {
            "language": "en",
            "duration": 90,
            "subtitles": {
                "en": [{"ext": "srt", "url": "https://caption.test/bug"}]
            },
        },
        fetch_text=lambda _url: (_ for _ in ()).throw(TypeError("programming bug")),
    )

    with pytest.raises(TypeError, match="programming bug"):
        adapter.fetch("https://youtu.be/bug", platform="youtube")


def test_wrong_language_or_obviously_incomplete_caption_falls_back() -> None:
    wrong_language = YtDlpCaptionAdapter(
        extract_info=lambda _url: {
            "language": "ja",
            "duration": 100,
            "subtitles": {
                "en": [
                    {
                        "ext": "srt",
                        "url": "https://caption.test/en?tlang=en",
                        "name": "English translated",
                    }
                ]
            },
            "automatic_captions": {},
        },
        fetch_text=lambda _url: _srt("English translation"),
    )
    incomplete = YtDlpCaptionAdapter(
        extract_info=lambda _url: {
            "language": "en",
            "duration": 600,
            "subtitles": {
                "en": [
                    {
                        "ext": "srt",
                        "url": "https://caption.test/incomplete",
                        "name": "English",
                    }
                ]
            },
            "automatic_captions": {},
        },
        fetch_text=lambda _url: _srt("Only the opening", end="00:00:10,000"),
    )

    assert wrong_language.fetch("https://youtu.be/wrong", platform="youtube") is None
    assert incomplete.fetch("https://youtu.be/incomplete", platform="youtube") is None


def test_wrong_script_caption_falls_back() -> None:
    adapter = YtDlpCaptionAdapter(
        extract_info=lambda _url: {
            "language": "zh-Hans",
            "duration": 90,
            "subtitles": {
                "zh-Hant": [{"ext": "srt", "data": _srt("繁體字幕")}]
            },
        }
    )

    assert adapter.fetch("https://youtu.be/wrong-script", platform="youtube") is None


def test_platform_caption_without_verifiable_duration_falls_back() -> None:
    adapter = YtDlpCaptionAdapter(
        extract_info=lambda _url: {
            "language": "en",
            "subtitles": {"en": [{"ext": "srt", "data": _srt("Caption")}]},
        }
    )

    assert adapter.fetch("https://youtu.be/no-duration", platform="youtube") is None


def test_short_media_with_tiny_caption_coverage_falls_back() -> None:
    adapter = YtDlpCaptionAdapter(
        extract_info=lambda _url: {
            "language": "en",
            "duration": 29,
            "subtitles": {
                "en": [{"ext": "srt", "data": _srt("Opening", end="00:00:01,000")}]
            },
        }
    )

    assert adapter.fetch("https://youtu.be/short-incomplete", platform="youtube") is None


def test_lone_human_track_without_original_language_provenance_falls_back() -> None:
    adapter = YtDlpCaptionAdapter(
        extract_info=lambda _url: {
            "duration": 90,
            "subtitles": {
                "en": [{"ext": "srt", "data": _srt("Possible translation")}]
            },
        }
    )

    assert adapter.fetch("https://youtu.be/unknown-original", platform="youtube") is None


@pytest.mark.parametrize(
    "caption",
    [
        _srt("Only the ending", end="00:01:40,000").replace(
            "00:00:00,000", "00:01:30,000"
        ),
        (
            "1\n00:00:00,000 --> 00:00:05,000\nOpening\n\n"
            "2\n00:01:30,000 --> 00:01:40,000\nEnding\n"
        ),
    ],
)
def test_obviously_late_or_gapped_caption_falls_back(caption: str) -> None:
    adapter = YtDlpCaptionAdapter(
        extract_info=lambda _url: {
            "language": "en",
            "duration": 100,
            "subtitles": {"en": [{"ext": "srt", "data": caption}]},
        },
    )

    assert adapter.fetch("https://youtu.be/gapped", platform="youtube") is None


def test_out_of_order_caption_falls_back() -> None:
    adapter = YtDlpCaptionAdapter(
        extract_info=lambda _url: {
            "language": "en",
            "duration": 100,
            "subtitles": {
                "en": [{
                    "ext": "srt",
                    "data": (
                        "1\n00:01:00,000 --> 00:01:20,000\nLater\n\n"
                        "2\n00:00:00,000 --> 00:00:20,000\nEarlier\n"
                    ),
                }]
            },
        },
    )

    assert adapter.fetch("https://youtu.be/out-of-order", platform="youtube") is None


def test_platform_404_is_reported_as_source_unavailable() -> None:
    adapter = YtDlpCaptionAdapter(
        extract_info=lambda _url: (_ for _ in ()).throw(
            MediaDownloadError("HTTP Error 404: video is not available")
        )
    )

    with pytest.raises(PlatformSourceUnavailableError):
        adapter.fetch("https://youtu.be/removed", platform="youtube")


def test_probe_tool_unavailable_is_not_reported_as_source_removal() -> None:
    adapter = YtDlpCaptionAdapter(
        extract_info=lambda _url: (_ for _ in ()).throw(
            RuntimeError("yt-dlp unavailable")
        )
    )

    with pytest.raises(RuntimeError, match="yt-dlp unavailable") as failure:
        adapter.fetch("https://youtu.be/still-present", platform="youtube")
    assert not isinstance(failure.value, PlatformSourceUnavailableError)


def test_requested_format_unavailable_is_not_source_removal() -> None:
    adapter = YtDlpCaptionAdapter(
        extract_info=lambda _url: (_ for _ in ()).throw(
            MediaDownloadError("Requested format is not available")
        )
    )

    with pytest.raises(Exception, match="Requested format") as failure:
        adapter.fetch("https://youtu.be/format", platform="youtube")
    assert not isinstance(failure.value, PlatformSourceUnavailableError)
