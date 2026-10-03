from __future__ import annotations

from pathlib import Path
import subprocess


class AudioError(RuntimeError):
    """Raised when ffmpeg/ffprobe operations fail."""



def normalize_audio(source_file: Path, output_file: Path) -> None:
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(source_file),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        str(output_file),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or "unknown ffmpeg error"
        raise AudioError(detail)



def probe_duration_seconds(media_file: Path) -> float | None:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(media_file),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        return None
    raw = proc.stdout.strip()
    if not raw:
        return None
    try:
        return round(float(raw), 3)
    except ValueError:
        return None
