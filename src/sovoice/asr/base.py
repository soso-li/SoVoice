from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass
class Segment:
    start: float
    end: float
    text: str
    speaker: str | None = None


class ASRBackend(Protocol):
    name: str

    def transcribe(self, audio_file: Path, language: str | None = None) -> list[Segment]:
        ...
