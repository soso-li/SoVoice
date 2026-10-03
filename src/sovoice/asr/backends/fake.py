from __future__ import annotations

from pathlib import Path
import wave

from ..base import Segment


class FakeASRBackend:
    name = "fake"
    model_revision = "fake-test"
    aligner_revision = "fake-align"

    def transcribe(self, audio_file: Path, language: str | None = None) -> list[Segment]:
        stem = Path(audio_file).stem
        return [
            Segment(start=0.0, end=2.4, text=f"Fake transcript generated from {stem}."),
            Segment(start=2.4, end=5.2, text="This local test path does not call any LLM API."),
            Segment(start=5.2, end=8.0, text="Timestamps are available for extension seek testing."),
        ]

    def align_text(
        self, audio_file: Path, text: str, language: str | None = None
    ) -> list[Segment]:
        cleaned = str(text or "").strip()
        if not cleaned:
            raise ValueError("text is required")
        with wave.open(str(audio_file), "rb") as audio:
            duration = audio.getnframes() / audio.getframerate()
        return [Segment(start=0.0, end=duration, text=cleaned)]
