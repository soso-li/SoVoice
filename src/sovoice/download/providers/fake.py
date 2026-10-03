from __future__ import annotations

import math
from pathlib import Path
import wave

from ..base import DownloadResult
from ..urls import normalize_media_url


class FakeDownloadProvider:
    name = "fake"
    priority = 10

    def supports(self, url: str) -> bool:
        return str(url or "").startswith(("fake://", "http://", "https://"))

    def download(self, url: str, output_dir: Path) -> DownloadResult:
        output_dir.mkdir(parents=True, exist_ok=True)
        source = output_dir / "fake_source.wav"
        _write_test_wav(source)
        effective_url = normalize_media_url(url)
        return DownloadResult(
            source_file=source,
            effective_url=effective_url,
            title="Fake Local Video",
            provider_name=self.name,
            metadata={"author": "Local fixture", "test_fixture": True},
        )


def _write_test_wav(path: Path) -> None:
    sample_rate = 16_000
    seconds = 1.0
    frames = int(sample_rate * seconds)
    amplitude = 8000
    frequency = 440.0
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        for idx in range(frames):
            value = int(amplitude * math.sin(2 * math.pi * frequency * (idx / sample_rate)))
            wav.writeframesraw(value.to_bytes(2, byteorder="little", signed=True))
