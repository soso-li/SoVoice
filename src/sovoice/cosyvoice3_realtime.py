from __future__ import annotations

from collections.abc import Iterator
import argparse
from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
import math
import json
from pathlib import Path
from typing import Any
import wave

from . import cosyvoice3_runtime
from .cosyvoice3_hardware_gate import (
    COSYVOICE3_FORK_COMMIT,
    COSYVOICE3_MODEL_ID,
    COSYVOICE3_MODEL_REVISION,
    COSYVOICE3_RUNTIME_VERSION,
    COSYVOICE3_DEPENDENCY_LOCK_SHA256,
)
from .voice_studio_catalog import SPEEDS


REALTIME_SAMPLE_RATE = 24_000
LOW_LEVEL_STREAM_METHOD = "generate_tokens+tokens_to_mel+mel_to_audio"
REQUIRED_SPEED_PRESETS = {
    name: definition[1] for name, definition in SPEEDS.items()
}
SUPPORTED_SPEED_PRESETS = frozenset({"normal"})
COSYVOICE3_REALTIME_REVISION = (
    f"cosyvoice3@{COSYVOICE3_MODEL_REVISION}+{COSYVOICE3_FORK_COMMIT}"
)


@dataclass(frozen=True)
class RealtimeGateVerdict:
    passed: bool
    failures: tuple[str, ...]


def realtime_gate_passed(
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
    if not isinstance(report, dict) or not evaluate_realtime_gate(report).passed:
        return False
    return cosyvoice3_realtime_contract_supported() and _identity_matches(
        report,
        live_identity or cosyvoice3_runtime.collect_cosyvoice3_worker_identity(worker_id),
        worker_id,
    )


def cosyvoice3_realtime_contract_supported() -> bool:
    return SUPPORTED_SPEED_PRESETS == frozenset(REQUIRED_SPEED_PRESETS)


def _identity_matches(
    report: dict[str, Any], live: dict[str, Any], worker_id: str
) -> bool:
    hardware = _mapping(report.get("hardware"))
    runtime = _mapping(report.get("runtime"))
    return (
        report.get("worker_id") == worker_id == live.get("worker_id")
        and live.get("chip") == hardware.get("chip") == "Apple M2 Max"
        and _at_least(live.get("memory_gib"), float(hardware.get("memory_gib") or 0))
        and live.get("fork_commit") == runtime.get("fork_commit")
        == COSYVOICE3_FORK_COMMIT
        and live.get("runtime_version") == runtime.get("runtime_version")
        == COSYVOICE3_RUNTIME_VERSION
        and live.get("model_revision") == runtime.get("model_revision")
        == COSYVOICE3_MODEL_REVISION
        and live.get("dependency_lock_sha256")
        == runtime.get("dependency_lock_sha256")
        == COSYVOICE3_DEPENDENCY_LOCK_SHA256
    )


def cosyvoice3_realtime_pcm_chunks(
    snapshot: dict[str, Any], reference_wav: bytes
) -> Iterator[bytes]:
    """Prepare conditioning only, then stream from the pinned low-level runtime."""
    text = str(snapshot.get("spoken_text") or "").strip()
    style = snapshot.get("style")
    speed = snapshot.get("speed")
    if not text or not isinstance(style, dict) or not isinstance(speed, dict):
        raise ValueError("realtime CosyVoice snapshot is incomplete")
    if float(speed.get("multiplier") or 0) != 1.0:
        raise RuntimeError("pinned CosyVoice streaming does not support speed changes")
    instruction = str(style.get("instruction") or "").strip()
    if not instruction:
        raise ValueError("realtime CosyVoice style instruction is missing")

    import numpy as np

    with wave.open(BytesIO(reference_wav), "rb") as handle:
        if (
            handle.getframerate() != REALTIME_SAMPLE_RATE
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

    model = _load_cosyvoice3_realtime_model()
    inputs = _capture_streaming_inputs(
        model,
        text,
        instruction,
        int(snapshot.get("seed") or 0),
        reference,
    )
    yield from _pcm_chunks(_stream_instruct_audio(model._model, inputs))


def _pcm_chunks(audio_chunks: Iterator[Any]) -> Iterator[bytes]:
    import numpy as np

    produced = False
    for audio in audio_chunks:
        samples = np.asarray(audio, dtype=np.float32).reshape(-1)
        if not samples.size or not np.isfinite(samples).all():
            raise RuntimeError("CosyVoice produced an invalid realtime audio chunk")
        produced = True
        yield (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
    if not produced:
        raise RuntimeError("CosyVoice produced no realtime audio")


def _stream_instruct_audio(low_level: Any, inputs: dict[str, Any]) -> Iterator[Any]:
    """Stream instruct-mode tokens while keeping flow speaker conditioning."""
    import mlx.core as mx

    prompt_tokens = inputs["prompt_speech_token"]
    prompt_token_len = inputs["prompt_speech_token_len"]
    empty = mx.zeros((1, 0), dtype=mx.int32)
    empty_len = mx.array([0], dtype=mx.int32)
    tokens: list[int] = []
    token_offset = 0
    speech_offset = 0
    mel_cache = None
    chunk_size = 25
    current_chunk_size = chunk_size
    max_chunk_size = chunk_size * 4
    lookahead = int(low_level.flow.pre_lookahead_len)
    token_mel_ratio = int(low_level.flow.token_mel_ratio)
    prompt_len = int(prompt_token_len[0].item())
    prompt_pad = math.ceil(prompt_len / chunk_size) * chunk_size - prompt_len

    generated = low_level.generate_tokens(
        text=inputs["text"],
        text_len=inputs["text_len"],
        prompt_text=inputs["prompt_text"],
        prompt_text_len=inputs["prompt_text_len"],
        prompt_speech_token=empty,
        prompt_speech_token_len=empty_len,
        embedding=inputs["speaker_embedding"],
        sampling=inputs.get("sampling", 25),
        max_token_text_ratio=inputs.get("max_token_text_ratio", 20.0),
        min_token_text_ratio=inputs.get("min_token_text_ratio", 2.0),
    )
    for token in generated:
        tokens.append(int(token))
        hop = current_chunk_size + prompt_pad if token_offset == 0 else current_chunk_size
        if len(tokens) - token_offset < hop + lookahead:
            continue
        end = token_offset + hop + lookahead
        mel, _ = low_level.tokens_to_mel(
            tokens=mx.array(tokens[:end], dtype=mx.int32).reshape(1, -1),
            token_len=mx.array([end], dtype=mx.int32),
            prompt_token=prompt_tokens,
            prompt_token_len=prompt_token_len,
            prompt_feat=inputs["prompt_mel"],
            prompt_feat_len=inputs["prompt_mel_len"],
            embedding=inputs["speaker_embedding"],
            finalize=False,
            streaming=True,
        )
        mel_new = mel[:, :, token_offset * token_mel_ratio :]
        mel_cache = (
            mx.concatenate([mel_cache, mel_new], axis=2)
            if mel_cache is not None
            else mel_new
        )
        audio = low_level.mel_to_audio(mel_cache, finalize=False)
        if audio.shape[-1] > speech_offset:
            chunk = audio[:, speech_offset:]
            speech_offset += chunk.shape[-1]
            yield chunk.squeeze(0)
        token_offset += hop
        current_chunk_size = min(max_chunk_size, current_chunk_size * 2)

    if len(tokens) <= token_offset:
        return
    total = len(tokens)
    mel, _ = low_level.tokens_to_mel(
        tokens=mx.array(tokens, dtype=mx.int32).reshape(1, -1),
        token_len=mx.array([total], dtype=mx.int32),
        prompt_token=prompt_tokens,
        prompt_token_len=prompt_token_len,
        prompt_feat=inputs["prompt_mel"],
        prompt_feat_len=inputs["prompt_mel_len"],
        embedding=inputs["speaker_embedding"],
        finalize=True,
        streaming=False,
    )
    mel_new = mel[:, :, token_offset * token_mel_ratio :]
    mel_cache = (
        mx.concatenate([mel_cache, mel_new], axis=2)
        if mel_cache is not None
        else mel_new
    )
    audio = low_level.mel_to_audio(mel_cache, finalize=True)
    if audio.shape[-1] > speech_offset:
        yield audio.squeeze(0)[speech_offset:]


def _capture_streaming_inputs(
    model: Any,
    text: str,
    instruction: str,
    seed: int,
    reference: Any,
) -> dict[str, Any]:
    """Reuse the pinned frontend without allowing its whole-audio synthesizer."""
    model._ensure_model_loaded()
    model._ensure_tokenizers_loaded()
    low_level = getattr(model, "_model", None)
    original = getattr(low_level, "synthesize_instruct", None)
    if not callable(original):
        raise RuntimeError("pinned CosyVoice instruct frontend is unavailable")

    prepared: dict[str, Any] = {}

    def capture(**inputs: Any) -> Any:
        import mlx.core as mx

        prepared.update(inputs)
        return mx.zeros((1, 2), dtype=mx.float32)

    low_level.synthesize_instruct = capture
    try:
        next(
            iter(
                model.generate(
                    text=text,
                    ref_audio=reference,
                    instruct_text=instruction,
                    seed=seed,
                    verbose=False,
                    stream=False,
                )
            )
        )
    finally:
        low_level.synthesize_instruct = original
    if not prepared:
        raise RuntimeError("CosyVoice frontend bypassed low-level preparation")
    inputs = dict(prepared)
    inputs["prompt_text"] = inputs.pop("instruct_text")
    inputs["prompt_text_len"] = inputs.pop("instruct_text_len")
    return inputs


@lru_cache(maxsize=1)
def _load_cosyvoice3_realtime_model() -> Any:
    from mlx_audio.tts.utils import load

    return load(COSYVOICE3_MODEL_ID, revision=COSYVOICE3_MODEL_REVISION)


def evaluate_realtime_gate(report: dict[str, Any]) -> RealtimeGateVerdict:
    failures: list[str] = []
    hardware = _mapping(report.get("hardware"))
    runtime = _mapping(report.get("runtime"))
    streaming = _mapping(report.get("streaming"))
    stability = _mapping(report.get("stability"))
    npm = _mapping(report.get("npm_https"))
    offline = _mapping(report.get("offline_checkpoint_load"))
    concurrent = _mapping(report.get("concurrent_asr_tts"))
    fallbacks = _mapping(report.get("fallbacks"))
    speed_presets = _mapping(report.get("speed_presets"))

    if report.get("schema_version") != 1:
        failures.append("realtime gate report schema_version must be 1")
    if hardware.get("chip") != "Apple M2 Max" or not _at_least(
        hardware.get("memory_gib"), 32
    ):
        failures.append("realtime gate requires an Apple M2 Max with 32 GiB memory")
    if (
        runtime.get("fork_commit") != COSYVOICE3_FORK_COMMIT
        or runtime.get("model_revision") != COSYVOICE3_MODEL_REVISION
        or runtime.get("dependency_lock_verified") is not True
    ):
        failures.append("realtime gate runtime pins were not verified")

    if streaming.get("low_level_method") != LOW_LEVEL_STREAM_METHOD or not _at_least(
        streaming.get("playable_chunk_count"), 2
    ):
        failures.append("true low-level playable chunk streaming was not verified")
    first_chunks = _numbers(streaming.get("first_chunk_ms"))
    if first_chunks is None:
        failures.append(
            "hot first playable chunks must be a non-empty finite numeric array"
        )
    elif max(first_chunks) > 800:
        failures.append("hot first playable chunk exceeds 800 ms")
    rtfs = _numbers(streaming.get("rtf"))
    if rtfs is None:
        failures.append("streaming RTF must be a non-empty finite numeric array")
    elif _p95(rtfs) >= 1:
        failures.append("streaming RTF p95 must be below 1")

    for name, multiplier in REQUIRED_SPEED_PRESETS.items():
        evidence = _mapping(speed_presets.get(name))
        if (
            evidence.get("multiplier") != multiplier
            or evidence.get("streaming_verified") is not True
            or not _at_most(evidence.get("first_chunk_ms"), 800)
            or not _below(evidence.get("rtf_p95"), 1)
        ):
            failures.append(f"{name} speed preset evidence did not pass")

    if (
        not _at_least(stability.get("duration_seconds"), 1800)
        or stability.get("crashes") != 0
        or stability.get("slot_leaks") != 0
        or stability.get("unbounded_memory_growth") is not False
    ):
        failures.append("30-minute streaming stability evidence did not pass")

    if (
        not str(npm.get("url") or "").startswith("https://")
        or npm.get("proxy_buffering") is not False
        or not _at_least(npm.get("playable_chunk_count"), 2)
        or npm.get("disconnect_canceled") is not True
    ):
        failures.append("real NPM HTTPS evidence is missing")

    if (
        offline.get("checkpoint_yielded") is not True
        or offline.get("checkpoint_resumed") is not True
        or not _at_most(offline.get("first_chunk_ms"), 800)
        or not _below(offline.get("rtf_p95"), 1)
        or offline.get("stability_passed") is not True
    ):
        failures.append("offline checkpoint load gate did not pass")

    if (
        concurrent.get("interim_transcript_latency_passed") is not True
        or not _at_most(concurrent.get("first_chunk_ms"), 800)
        or not _below(concurrent.get("rtf_p95"), 1)
        or concurrent.get("memory_passed") is not True
        or not _at_least(concurrent.get("duration_seconds"), 1800)
        or concurrent.get("crashes") != 0
        or concurrent.get("slot_leaks") != 0
    ):
        failures.append("concurrent realtime ASR/TTS gate did not pass")

    if any(fallbacks.get(name) is not False for name in (
        "qwen_base",
        "dots_tts",
        "whole_response",
        "offline_generation",
    )):
        failures.append("realtime TTS fallback exclusion evidence did not pass")
    return RealtimeGateVerdict(not failures, tuple(failures))


def _mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _numbers(value: object) -> list[float] | None:
    if not isinstance(value, list) or not value:
        return None
    numbers: list[float] = []
    for item in value:
        number = _number(item)
        if number is None:
            return None
        numbers.append(number)
    return numbers


def _at_least(value: object, minimum: float) -> bool:
    number = _number(value)
    return number is not None and number >= minimum


def _at_most(value: object, maximum: float) -> bool:
    number = _number(value)
    return number is not None and number <= maximum


def _below(value: object, maximum: float) -> bool:
    number = _number(value)
    return number is not None and number < maximum


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[math.ceil(len(ordered) * 0.95) - 1]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Evaluate the fail-closed CosyVoice realtime report."
    )
    parser.add_argument("report", type=Path)
    args = parser.parse_args(argv)
    try:
        report = json.loads(args.report.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        parser.error(str(exc))
    if not isinstance(report, dict):
        parser.error("realtime gate report must be a JSON object")
    verdict = evaluate_realtime_gate(report)
    print(
        json.dumps(
            {"passed": verdict.passed, "failures": list(verdict.failures)},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if verdict.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
