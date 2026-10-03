from __future__ import annotations

import pytest

from sovoice.asr.wordsync import active_word_at, validate_word_timeline


WORDS = [
    {"word": "hello", "start": 0.0, "end": 0.5},
    {"word": "world", "start": 0.5, "end": 1.0},
    {"word": "again", "start": 1.0, "end": 1.4},
]


def test_active_word_at_is_strict_at_boundaries() -> None:
    assert active_word_at(WORDS, 0.0)["word"] == "hello"
    assert active_word_at(WORDS, 0.499)["word"] == "hello"
    assert active_word_at(WORDS, 0.5)["word"] == "world"
    assert active_word_at(WORDS, 1.4) is None


def test_word_timeline_validates_monotonic_non_overlapping_segment_coverage() -> None:
    validate_word_timeline(
        WORDS,
        segments=[{"start": 0.0, "end": 1.4, "text": "hello world again"}],
    )
    for timestamp in [idx / 100 for idx in range(0, 140)]:
        matches = [word for word in WORDS if word["start"] <= timestamp < word["end"]]
        assert len(matches) <= 1
        assert active_word_at(WORDS, timestamp) == (matches[0] if matches else None)


def test_word_timeline_allows_120ms_segment_edge_tolerance() -> None:
    validate_word_timeline(
        WORDS,
        segments=[{"start": -0.1, "end": 1.5, "text": "hello world again"}],
        tolerance_sec=0.12,
    )


@pytest.mark.parametrize(
    ("words", "message"),
    [
        ([{"word": "bad", "start": 0.2, "end": 0.1}], "end must be greater"),
        ([{"word": "a", "start": 0.0, "end": 0.5}, {"word": "b", "start": 0.3, "end": 0.8}], "overlaps"),
        ([{"word": "a", "start": 0.0, "end": 0.5}, {"word": "b", "start": 0.7, "end": 1.0}], "word gap"),
    ],
)
def test_word_timeline_rejects_bad_timing(words: list[dict[str, float | str]], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        validate_word_timeline(
            words,
            segments=[{"start": 0.0, "end": 1.0, "text": "bad timing"}],
        )
