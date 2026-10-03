from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from .base import Segment


def normalize_dictionary(raw: Mapping[str, Any] | None) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        return {}
    terms: dict[str, str] = {}
    for source, target in raw.items():
        source_text = str(source or "").strip()
        target_text = str(target or "").strip()
        if source_text and target_text:
            terms[source_text] = target_text
    return terms


def parse_dictionary_value(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if isinstance(raw, Mapping):
        return normalize_dictionary(raw)
    text = str(raw).strip()
    if not text:
        return {}

    if text.startswith("{"):
        return parse_dictionary_value(json.loads(text))
    path = Path(text).expanduser()
    if path.exists():
        return parse_dictionary_value(json.loads(path.read_text(encoding="utf-8")))
    if "=" not in text:
        raise ValueError("dictionary must be a JSON object, JSON file, or OLD=NEW pair")
    source, target = text.split("=", 1)
    return normalize_dictionary({source: target})


def parse_dictionary_entries(entries: list[str] | tuple[str, ...] | None) -> dict[str, str]:
    terms: dict[str, str] = {}
    for entry in entries or []:
        terms.update(parse_dictionary_value(entry))
    return terms


def dictionary_hotwords(terms: Mapping[str, str] | None) -> list[str]:
    normalized = normalize_dictionary(terms)
    out: list[str] = []
    seen: set[str] = set()
    for word in normalized.values():
        if word not in seen:
            seen.add(word)
            out.append(word)
    return out


def apply_dictionary_to_text(text: str, terms: Mapping[str, str] | None) -> str:
    out = str(text or "")
    items = sorted(normalize_dictionary(terms).items(), key=lambda item: len(item[0]), reverse=True)
    for source, target in items:
        out = out.replace(source, target)
    return out


def apply_dictionary_to_segments(
    segments: list[Segment],
    terms: Mapping[str, str] | None,
) -> list[Segment]:
    normalized = normalize_dictionary(terms)
    if not normalized:
        return segments
    return [
        Segment(
            start=seg.start,
            end=seg.end,
            text=apply_dictionary_to_text(seg.text, normalized),
            speaker=seg.speaker,
        )
        for seg in segments
    ]


def apply_dictionary_to_words(
    words: list[dict[str, Any]],
    terms: Mapping[str, str] | None,
) -> list[dict[str, Any]]:
    normalized = normalize_dictionary(terms)
    if not normalized:
        return words
    out: list[dict[str, Any]] = []
    for word in words:
        updated = dict(word)
        for key in ("word", "text"):
            if key in updated:
                updated[key] = apply_dictionary_to_text(str(updated[key]), normalized)
        out.append(updated)
    return out
