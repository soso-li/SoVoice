from __future__ import annotations

from pathlib import Path

from sovoice.asr.base import Segment
from sovoice.asr.dictionary import apply_dictionary_to_segments, apply_dictionary_to_words
from sovoice.config import load_config


def test_dictionary_config_loads_terms(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text(
        '[dictionary.terms]\nmisheard = "SoVoice"\n',
        encoding="utf-8",
    )

    cfg = load_config(tmp_path)

    assert cfg.dictionary.terms == {"misheard": "SoVoice"}


def test_dictionary_correction_preserves_timestamps() -> None:
    segments = [Segment(start=0.0, end=1.2, text="misheard engine")]
    words = [{"word": "misheard", "text": "misheard", "start": 0.2, "end": 0.7, "score": 0.9}]

    corrected_segments = apply_dictionary_to_segments(segments, {"misheard": "SoVoice"})
    corrected_words = apply_dictionary_to_words(words, {"misheard": "SoVoice"})

    assert corrected_segments[0].text == "SoVoice engine"
    assert corrected_segments[0].start == 0.0
    assert corrected_segments[0].end == 1.2
    assert corrected_words[0]["word"] == "SoVoice"
    assert corrected_words[0]["text"] == "SoVoice"
    assert corrected_words[0]["start"] == 0.2
    assert corrected_words[0]["end"] == 0.7
    assert corrected_words[0]["score"] == 0.9


def test_empty_dictionary_leaves_payload_unchanged() -> None:
    segments = [Segment(start=0.0, end=1.2, text="misheard engine")]
    words = [{"word": "misheard", "start": 0.2, "end": 0.7}]

    assert apply_dictionary_to_segments(segments, [])[0].text == "misheard engine"
    assert apply_dictionary_to_words(words, [])[0]["word"] == "misheard"
