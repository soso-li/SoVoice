from __future__ import annotations

import base64
from array import array
from collections.abc import Callable
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
import json
import math
from pathlib import Path
import re
import subprocess
import tempfile
from threading import RLock
from typing import Any
import wave

from .cosyvoice3_hardware_gate import (
    COSYVOICE3_DEPENDENCY_LOCK_SHA256,
    COSYVOICE3_FORK_COMMIT,
    COSYVOICE3_MODEL_ID,
    COSYVOICE3_MODEL_REVISION,
    COSYVOICE3_RUNTIME_VERSION,
    evaluate_hardware_gate,
)
from . import cosyvoice3_runtime


COSYVOICE3_OFFLINE_REVISION = (
    f"{COSYVOICE3_MODEL_ID}@{COSYVOICE3_MODEL_REVISION}"
    f"+{COSYVOICE3_FORK_COMMIT}+{COSYVOICE3_RUNTIME_VERSION}"
)
COSYVOICE3_OFFLINE_BACKEND = "cosyvoice3-offline"
COSYVOICE3_PROFILE_BACKEND = "cosyvoice3-profile-worker"
COSYVOICE3_DIARIZATION_MODEL_ID = "mlx-community/diar_sortformer_4spk-v1-fp32"
COSYVOICE3_DIARIZATION_MODEL_REVISION = (
    "fc9d52004347687da56318ecbb5ff5674709e297"
)
_COSYVOICE_MODEL_LOCK = RLock()


def offline_gate_passed(
    path: str,
    worker_id: str,
    *,
    live_identity: dict[str, Any] | None = None,
) -> bool:
    if not path:
        return False
    try:
        report = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(report, dict) or not evaluate_hardware_gate(report).passed:
        return False
    return _offline_identity_matches(
        report,
        live_identity or cosyvoice3_runtime.collect_cosyvoice3_worker_identity(worker_id),
        worker_id,
    )


def _offline_identity_matches(
    report: dict[str, Any], live: dict[str, Any], worker_id: str
) -> bool:
    hardware = report.get("hardware")
    runtime = report.get("runtime")
    if not isinstance(hardware, dict) or not isinstance(runtime, dict):
        return False
    try:
        enough_memory = float(live.get("memory_gib") or 0) >= float(
            hardware.get("memory_gib") or 0
        )
    except (TypeError, ValueError):
        enough_memory = False
    return (
        live.get("worker_id") == worker_id
        and live.get("chip") == hardware.get("chip") == "Apple M2 Max"
        and enough_memory
        and live.get("fork_commit")
        == runtime.get("fork_commit")
        == COSYVOICE3_FORK_COMMIT
        and live.get("runtime_version")
        == f"mlx-audio-plus=={runtime.get('mlx_audio_plus')}"
        == COSYVOICE3_RUNTIME_VERSION
        and live.get("model_revision")
        == runtime.get("model_revision")
        == COSYVOICE3_MODEL_REVISION
        and live.get("dependency_lock_sha256")
        == runtime.get("dependency_lock_sha256")
        == COSYVOICE3_DEPENDENCY_LOCK_SHA256
    )


def cosyvoice3_voice_generation_result(
    lease: dict[str, Any], reference_wav: bytes, speaker_feature: bytes
) -> dict[str, Any]:
    input_payload = lease.get("input")
    snapshot = (
        input_payload.get("snapshot") if isinstance(input_payload, dict) else None
    )
    if not isinstance(snapshot, dict):
        raise ValueError("CosyVoice generation snapshot is missing")
    if (
        snapshot.get("backend") != COSYVOICE3_OFFLINE_BACKEND
        or snapshot.get("backend_version") != COSYVOICE3_OFFLINE_REVISION
    ):
        raise ValueError(
            "CosyVoice generation backend does not match the production pin"
        )
    text = str(snapshot.get("spoken_text") or "").strip()
    voice_profile = snapshot.get("voice_profile")
    style = snapshot.get("style")
    speed = snapshot.get("speed")
    seed = snapshot.get("seed")
    if (
        not text
        or not isinstance(voice_profile, dict)
        or not str(voice_profile.get("reference_text") or "").strip()
        or not isinstance(style, dict)
        or not str(style.get("instruction") or "").strip()
        or not isinstance(speed, dict)
        or float(speed.get("multiplier") or 0) not in {0.9, 1.0, 1.1}
        or isinstance(seed, bool)
        or not isinstance(seed, int)
    ):
        raise ValueError("CosyVoice generation snapshot is incomplete")

    import numpy as np

    with wave.open(BytesIO(reference_wav), "rb") as handle:
        if (
            handle.getframerate() != 24_000
            or handle.getnchannels() != 1
            or handle.getsampwidth() != 2
        ):
            raise ValueError("CosyVoice reference must be 24 kHz mono PCM16 WAV")
        reference = (
            np.frombuffer(handle.readframes(handle.getnframes()), dtype="<i2")
            .astype(np.float32)
            / 32768.0
        )
    if not reference.size:
        raise ValueError("CosyVoice reference audio is empty")
    speaker_embedding = np.frombuffer(speaker_feature, dtype="<f4")
    if speaker_embedding.size != 192 or not np.isfinite(speaker_embedding).all():
        raise ValueError("CosyVoice speaker feature must contain 192 float32 values")
    speaker_embedding = speaker_embedding.reshape(1, 192).copy()

    with _COSYVOICE_MODEL_LOCK:
        model = _load_cosyvoice3_offline_model()
        ensure_model = getattr(model, "_ensure_model_loaded", None)
        ensure_tokenizers = getattr(model, "_ensure_tokenizers_loaded", None)
        if callable(ensure_model):
            ensure_model()
        if callable(ensure_tokenizers):
            ensure_tokenizers()
        original_encoder = getattr(model, "_speaker_encoder", None)
        if original_encoder is None:
            raise RuntimeError("CosyVoice speaker encoder is unavailable")

        import mlx.core as mx

        model._speaker_encoder = lambda *_args, **_kwargs: mx.array(
            speaker_embedding, dtype=mx.float32
        )
        try:
            results = list(
                model.generate(
                    text=text,
                    ref_audio=reference,
                    ref_text=str(voice_profile["reference_text"]).strip(),
                    instruct_text=str(style["instruction"]).strip(),
                    temperature=0.7,
                    speed=1.0,
                    seed=seed,
                    max_tokens=2400,
                    verbose=False,
                )
            )
        finally:
            model._speaker_encoder = original_encoder
    if not results:
        raise RuntimeError("CosyVoice produced no offline audio")
    samples = np.concatenate(
        [np.asarray(result.audio, dtype=np.float32).reshape(-1) for result in results]
    )
    if not samples.size or not np.isfinite(samples).all():
        raise RuntimeError("CosyVoice produced invalid offline audio")
    output = BytesIO()
    with wave.open(output, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(24_000)
        handle.writeframes(
            (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
        )
    data = _apply_speed(output.getvalue(), float(speed["multiplier"]))
    return {
        "audio_base64": base64.b64encode(data).decode("ascii"),
        "sha256": sha256(data).hexdigest(),
        "sample_rate": 24_000,
        "channels": 1,
        "sample_width": 2,
        "backend": COSYVOICE3_OFFLINE_BACKEND,
        "backend_version": COSYVOICE3_OFFLINE_REVISION,
    }


def cosyvoice3_voice_profile_result(
    lease: dict[str, Any],
    source_bytes: bytes,
    *,
    reference_transcriber: Callable[[bytes], str] | None = None,
) -> dict[str, Any]:
    input_payload = lease.get("input")
    if not isinstance(input_payload, dict):
        raise ValueError("Voice Profile lease input must be an object")
    speaker = input_payload.get("speaker")
    source = input_payload.get("source")
    if not isinstance(speaker, dict) or not isinstance(source, dict):
        raise ValueError("Voice Profile speaker and source are required")
    count = int(speaker.get("count") or 0)
    target_id = str(speaker.get("target_id") or "").strip()
    if count < 1 or not target_id or speaker.get("confirmed") is not True:
        raise ValueError("target speaker must be confirmed before extraction")
    if not source_bytes:
        raise ValueError("Voice Profile source is empty")
    target_segments = speaker.get("segments", [])
    isolation_required = count > 1 or bool(source.get("mixed_audio"))
    if isolation_required and not target_segments:
        target_segments = _automatic_target_segments(
            source_bytes, target_id, expected_speakers=count
        )
    reference = _prepare_profile_reference(source_bytes, target_segments)
    with wave.open(BytesIO(reference), "rb") as handle:
        duration_ms = int(handle.getnframes() * 1000 / handle.getframerate())
    reference_text = str(
        source.get("preview_text") or source.get("reference_text") or ""
    ).strip()
    if not reference_text and reference_transcriber is not None:
        reference_text = str(reference_transcriber(reference) or "").strip()
    if not reference_text:
        raise ValueError("Voice Profile reference transcript is unavailable")
    quality_score = _reference_quality_score(reference)
    feature = _cosyvoice3_speaker_embedding(reference)
    return {
        "target_speaker_id": target_id,
        "isolated": True,
        "denoised": True,
        "reference_text": reference_text,
        "source_sha256": sha256(source_bytes).hexdigest(),
        "reference_audio": _encoded_artifact(reference),
        "segments": [
            {
                "segment_id": "cosyvoice-reference-1",
                "speaker_id": target_id,
                "start_ms": 0,
                "end_ms": duration_ms,
                "quality_score": quality_score,
                "recommended": True,
                **_encoded_artifact(reference),
            }
        ],
        "feature": _encoded_artifact(feature),
        "cache": [
            {
                "name": "cosyvoice3-speaker-embedding.f32",
                **_encoded_artifact(feature),
            }
        ],
        "backend": COSYVOICE3_PROFILE_BACKEND,
        "backend_revision": COSYVOICE3_OFFLINE_REVISION,
    }


def cosyvoice3_speaker_candidate_result(
    lease: dict[str, Any], source_bytes: bytes
) -> dict[str, Any]:
    input_payload = lease.get("input")
    if (
        not isinstance(input_payload, dict)
        or input_payload.get("speaker_selection_required") is not True
    ):
        raise ValueError("Voice Profile lease is not waiting for speaker discovery")
    if not source_bytes:
        raise ValueError("Voice Profile source is empty")
    speakers = _diarized_speaker_segments(source_bytes)
    candidates = []
    for ordinal, segments in enumerate(speakers, start=1):
        preview = _prepare_profile_reference(source_bytes, segments)
        candidates.append(
            {
                "candidate_id": f"speaker-{ordinal}",
                "ordinal": ordinal,
                "segments": segments,
                **_encoded_artifact(preview),
            }
        )
    return {
        "speaker_candidates": candidates,
        "source_sha256": sha256(source_bytes).hexdigest(),
        "backend_revision": COSYVOICE3_OFFLINE_REVISION,
    }


@lru_cache(maxsize=1)
def _load_cosyvoice3_offline_model() -> Any:
    from mlx_audio.tts.utils import load_model

    return load_model(cosyvoice3_runtime.cosyvoice3_model_snapshot())


@lru_cache(maxsize=1)
def _load_cosyvoice3_diarization_model() -> Any:
    from mlx_audio.vad import load

    return load(
        COSYVOICE3_DIARIZATION_MODEL_ID,
        revision=COSYVOICE3_DIARIZATION_MODEL_REVISION,
    )


def _automatic_target_segments(
    source_bytes: bytes, target_id: str, *, expected_speakers: int
) -> list[dict[str, int]]:
    speakers = _diarized_speaker_segments(source_bytes)
    if len(speakers) < expected_speakers:
        raise ValueError(
            "speaker diarization found fewer speakers than the confirmed count"
        )
    return speakers[_confirmed_target_index(target_id, len(speakers))]


def _diarized_speaker_segments(
    source_bytes: bytes,
) -> list[list[dict[str, int]]]:
    with tempfile.TemporaryDirectory(prefix="sovoice-cosyvoice-diarization-") as root:
        source = Path(root) / "source"
        audio = Path(root) / "diarization.wav"
        source.write_bytes(source_bytes)
        try:
            subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-i",
                    str(source),
                    "-ar",
                    "16000",
                    "-ac",
                    "1",
                    "-c:a",
                    "pcm_s16le",
                    str(audio),
                ],
                check=True,
                capture_output=True,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise ValueError("Voice Profile source could not be diarized") from exc
        with _COSYVOICE_MODEL_LOCK:
            result = _load_cosyvoice3_diarization_model().generate(
                str(audio),
                threshold=0.5,
                min_duration=0.25,
                merge_gap=0.5,
                verbose=False,
            )

    raw_segments = getattr(result, "segments", None)
    if not isinstance(raw_segments, list):
        raise RuntimeError("speaker diarization produced an invalid result")
    detected: list[tuple[float, float, str]] = []
    for segment in raw_segments:
        try:
            start = float(segment.start)
            end = float(segment.end)
            speaker = str(segment.speaker)
        except (AttributeError, TypeError, ValueError):
            continue
        if math.isfinite(start) and math.isfinite(end) and start >= 0 and end > start:
            detected.append((start, end, speaker))
    detected.sort(key=lambda item: (item[0], item[1], item[2]))
    speakers = list(dict.fromkeys(segment[2] for segment in detected))
    if not speakers:
        raise ValueError("speaker diarization found no usable speech")
    grouped: list[list[dict[str, int]]] = []
    for speaker in speakers:
        merged: list[dict[str, int]] = []
        for start, end, detected_speaker in detected:
            if detected_speaker != speaker:
                continue
            start_ms = round(start * 1000)
            end_ms = round(end * 1000)
            if merged and start_ms <= merged[-1]["end_ms"]:
                merged[-1]["end_ms"] = max(merged[-1]["end_ms"], end_ms)
            else:
                merged.append({"start_ms": start_ms, "end_ms": end_ms})
        if len(merged) > 100:
            raise ValueError("speaker diarization produced too many target segments")
        grouped.append(merged)
    return grouped


def _confirmed_target_index(target_id: str, speaker_count: int) -> int:
    normalized = target_id.strip().lower().replace("_", "-")
    match = re.fullmatch(r"speaker-([1-9][0-9]*|[a-z])", normalized)
    if match is None:
        raise ValueError(
            "confirmed target must use speaker-1, speaker-2, speaker-a, and so on"
        )
    suffix = match.group(1)
    index = int(suffix) - 1 if suffix.isdigit() else ord(suffix) - ord("a")
    if index >= speaker_count:
        raise ValueError("confirmed target speaker was not found by diarization")
    return index


def _cosyvoice3_speaker_embedding(reference_wav: bytes) -> bytes:
    import mlx.core as mx
    import numpy as np
    from scipy.signal import resample_poly

    samples = _pcm16_wav_samples(reference_wav)
    reference_16k = resample_poly(samples, 2, 3).astype(np.float32, copy=False)
    with _COSYVOICE_MODEL_LOCK:
        model = _load_cosyvoice3_offline_model()
        ensure_model = getattr(model, "_ensure_model_loaded", None)
        ensure_tokenizers = getattr(model, "_ensure_tokenizers_loaded", None)
        if callable(ensure_model):
            ensure_model()
        if callable(ensure_tokenizers):
            ensure_tokenizers()
        encoder = getattr(model, "_speaker_encoder", None)
        if encoder is None:
            raise RuntimeError("CosyVoice speaker encoder is unavailable")
        embedding = encoder(mx.array(reference_16k), sample_rate=16_000)
        mx.eval(embedding)
        feature = np.asarray(embedding, dtype="<f4").reshape(-1)
    if feature.size != 192 or not np.isfinite(feature).all():
        raise RuntimeError("CosyVoice speaker encoder produced an invalid feature")
    return feature.tobytes()


def _pcm16_wav_samples(data: bytes) -> Any:
    import numpy as np

    with wave.open(BytesIO(data), "rb") as handle:
        if (
            handle.getframerate() != 24_000
            or handle.getnchannels() != 1
            or handle.getsampwidth() != 2
        ):
            raise ValueError("CosyVoice reference must be 24 kHz mono PCM16 WAV")
        samples = (
            np.frombuffer(handle.readframes(handle.getnframes()), dtype="<i2")
            .astype(np.float32)
            / 32768.0
        )
    if not samples.size:
        raise ValueError("CosyVoice reference audio is empty")
    return samples


def _apply_speed(data: bytes, multiplier: float) -> bytes:
    if multiplier == 1.0:
        return data
    with tempfile.TemporaryDirectory(prefix="sovoice-cosyvoice-speed-") as root:
        source = Path(root) / "source.wav"
        output = Path(root) / "output.wav"
        source.write_bytes(data)
        try:
            subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-i",
                    str(source),
                    "-filter:a",
                    f"atempo={multiplier}",
                    "-ar",
                    "24000",
                    "-ac",
                    "1",
                    "-c:a",
                    "pcm_s16le",
                    str(output),
                ],
                check=True,
                capture_output=True,
            )
            adjusted = output.read_bytes()
        except (OSError, subprocess.CalledProcessError) as exc:
            raise RuntimeError("CosyVoice speed adjustment failed") from exc
    with wave.open(BytesIO(adjusted), "rb") as handle:
        if (
            handle.getframerate() != 24_000
            or handle.getnchannels() != 1
            or handle.getsampwidth() != 2
            or handle.getnframes() < 1
        ):
            raise RuntimeError("CosyVoice speed adjustment produced invalid audio")
    return adjusted


def _prepare_profile_reference(
    source_bytes: bytes, target_segments: Any
) -> bytes:
    with tempfile.TemporaryDirectory(prefix="sovoice-cosyvoice-profile-") as root:
        source = Path(root) / "source"
        output = Path(root) / "reference.wav"
        source.write_bytes(source_bytes)
        cleanup = (
            "highpass=f=80,lowpass=f=11000,afftdn=nf=-25,"
            "loudnorm=I=-19:TP=-2:LRA=11,atrim=0:30"
        )
        command = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(source),
        ]
        if target_segments:
            if not isinstance(target_segments, list):
                raise ValueError("target speaker segments are invalid")
            filters = []
            labels = []
            for index, segment in enumerate(target_segments):
                if not isinstance(segment, dict):
                    raise ValueError("target speaker segments are invalid")
                start = int(segment["start_ms"]) / 1000
                end = int(segment["end_ms"]) / 1000
                label = f"target{index}"
                filters.append(
                    f"[0:a]atrim=start={start}:end={end},"
                    f"asetpts=PTS-STARTPTS[{label}]"
                )
                labels.append(f"[{label}]")
            filters.append(
                f"{''.join(labels)}concat=n={len(labels)}:v=0:a=1,{cleanup}[out]"
            )
            command.extend(["-filter_complex", ";".join(filters), "-map", "[out]"])
        else:
            command.extend(["-af", cleanup])
        command.extend(
            [
                "-ar",
                "24000",
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                str(output),
            ]
        )
        try:
            subprocess.run(
                command,
                check=True,
                capture_output=True,
            )
            reference = output.read_bytes()
        except (OSError, subprocess.CalledProcessError) as exc:
            raise ValueError("Voice Profile source could not be decoded") from exc
    with wave.open(BytesIO(reference), "rb") as handle:
        if (
            handle.getframerate() != 24_000
            or handle.getnchannels() != 1
            or handle.getsampwidth() != 2
            or handle.getnframes() < 1
        ):
            raise ValueError("Voice Profile reference audio is invalid")
    return reference


def _reference_quality_score(reference: bytes) -> float:
    with wave.open(BytesIO(reference), "rb") as handle:
        frames = handle.readframes(handle.getnframes())
        duration = handle.getnframes() / handle.getframerate()
    samples = array("h")
    samples.frombytes(frames)
    if duration < 1.0 or not samples:
        raise ValueError("Voice Profile has no suitable speech segment")
    mean_square = sum(float(sample) ** 2 for sample in samples) / len(samples)
    rms = mean_square**0.5 / 32768.0
    if rms < 0.001:
        raise ValueError("Voice Profile has no suitable speech segment")
    clipping = sum(abs(sample) >= 32760 for sample in samples) / len(samples)
    return round(max(0.0, min(1.0, (rms / 0.12) * (1.0 - clipping))), 4)


def _encoded_artifact(data: bytes) -> dict[str, str]:
    return {
        "data_base64": base64.b64encode(data).decode("ascii"),
        "sha256": sha256(data).hexdigest(),
    }
