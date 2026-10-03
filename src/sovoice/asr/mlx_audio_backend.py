from __future__ import annotations

import atexit
from dataclasses import asdict, is_dataclass
import gc
import logging
import multiprocessing
import os
from pathlib import Path
import sys
import tempfile
from threading import Lock, Timer
from time import monotonic
from typing import Any, Callable
from uuid import uuid4
from weakref import ref
import wave

from .base import Segment
from .quality import (
    ASRQualityError,
    ASRQualityIssue,
    ASRQualityResult,
    analyze_segments_quality,
    analyze_text_quality,
)


_MODEL_IDLE_RELEASE_SECONDS = 5 * 60
_SUBPROCESS_IDLE_SECONDS = 30.0
# Include cold model loading and allow slow alignment at ten times real time.
_SUBPROCESS_STARTUP_SECONDS = 300.0
_SUBPROCESS_SECONDS_PER_AUDIO_SECOND = 10.0
_LOGGER = logging.getLogger(__name__)


def _clear_mlx_cache() -> None:
    gc.collect()
    if "mlx.core" not in sys.modules:
        return
    try:
        import mlx.core as mx

        mx.clear_cache()
    except Exception:  # noqa: BLE001
        pass


def _release_idle_backend(backend_ref: Any) -> None:
    backend = backend_ref()
    if backend is None:
        _clear_mlx_cache()
    else:
        backend.release_models()


def _generate_with_model(*, model: Any, audio: str, **kwargs: Any) -> Any:
    kwargs.pop("output_path", None)
    kwargs.pop("format", None)
    return model.generate(audio, **kwargs)


def _patch_qwen3_asr_model(model: Any) -> None:
    try:
        import mlx.core as mx
        from mlx_audio.stt.models.qwen3_asr.qwen3_asr import AudioAttention
    except Exception:  # noqa: BLE001
        return

    current_attention = AudioAttention.__call__
    if not getattr(current_attention, "_sovoice_full_attention", False):
        original_attention = current_attention

        def full_attention(self: Any, hidden_states: Any, mask: Any = None) -> Any:
            return original_attention(self, hidden_states, mask=None)

        full_attention._sovoice_full_attention = True  # type: ignore[attr-defined]
        AudioAttention.__call__ = full_attention

    original_preprocess = getattr(model, "_preprocess_audio", None)
    if not callable(original_preprocess):
        return

    def preprocess_bfloat16(value: Any) -> tuple[Any, Any, int]:
        features, mask, count = original_preprocess(value)
        return features.astype(mx.bfloat16), mask, count

    model._preprocess_audio = preprocess_bfloat16


class MLXAudioASRBackend:
    name = "mlx_audio"

    def __init__(
        self,
        model: str,
        forced_aligner: str | None = None,
        language: str = "auto",
        output_format: str = "srt",
        max_tokens: int = 8192,
        quality: Any = None,
        load_model_fn: Callable[[str], Any] | None = None,
        generate_transcription_fn: Callable[..., Any] | None = None,
    ) -> None:
        self.model_name = str(model or "").strip()
        self.forced_aligner_name = str(forced_aligner or "").strip() or None
        self.language = str(language or "auto").strip() or "auto"
        self.output_format = str(output_format or "srt").strip().lower() or "srt"
        self.max_tokens = int(max_tokens or 8192)
        self.quality = quality
        self._load_model_fn = load_model_fn
        self._generate_transcription_fn = generate_transcription_fn
        self._model: Any = None
        self._forced_aligner: Any = None
        self._model_use_count = 0
        self._model_lock = Lock()
        self._idle_release_timer: Timer | None = None
        self._progress_callback: Any = None
        self.last_quality_events: list[dict[str, Any]] = []
        self.last_alignment_detail: dict[str, Any] = {"segments": [], "words": []}

    def set_progress_callback(self, callback: Any) -> None:
        self._progress_callback = callback

    def _emit(self, message: str) -> None:
        if self._progress_callback is not None:
            self._progress_callback(message)

    def _deps(self) -> tuple[Callable[[str], Any], Callable[..., Any]]:
        if self._load_model_fn is not None and self._generate_transcription_fn is not None:
            return self._load_model_fn, self._generate_transcription_fn
        try:
            _patch_transformers_tokenizer_register()
            from mlx_audio.stt import load
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                "mlx-audio backend requires the locked project environment. "
                "Sync requirements/qwen3-asr-macos.lock into .venv."
            ) from exc
        return load, _generate_with_model

    def _load_model(self) -> Any:
        if self._model is None:
            load_model, _ = self._deps()
            self._emit(f"loading mlx-audio model={self.model_name}")
            self._model = load_model(self.model_name)
            if self._load_model_fn is None and "qwen3-asr" in self.model_name.lower():
                _patch_qwen3_asr_model(self._model)
        return self._model

    def _load_forced_aligner(self) -> Any | None:
        if not self.forced_aligner_name:
            return None
        if self._forced_aligner is None:
            load_model, _ = self._deps()
            self._emit(f"loading mlx-audio forced_aligner={self.forced_aligner_name}")
            self._forced_aligner = load_model(self.forced_aligner_name)
        return self._forced_aligner

    def _begin_model_use(self) -> None:
        with self._model_lock:
            if self._idle_release_timer is not None:
                self._idle_release_timer.cancel()
                self._idle_release_timer = None
            self._model_use_count += 1

    def _end_model_use(self) -> None:
        with self._model_lock:
            self._model_use_count -= 1
            if self._model_use_count == 0:
                timer = Timer(
                    _MODEL_IDLE_RELEASE_SECONDS,
                    _release_idle_backend,
                    (ref(self),),
                )
                timer.daemon = True
                self._idle_release_timer = timer
                timer.start()

    def release_models(self) -> None:
        with self._model_lock:
            self._idle_release_timer = None
            if self._model_use_count:
                return
            self._model = None
            self._forced_aligner = None
        _clear_mlx_cache()

    def transcribe(self, audio_file: Path, language: str | None = None) -> list[Segment]:
        _, generate_transcription = self._deps()
        lang = str(language or self.language or "auto").strip() or "auto"
        duration_sec = _probe_wav_duration(audio_file)
        self.last_quality_events = []
        self.last_alignment_detail = {"segments": [], "words": []}
        self._emit(
            f"inference started (backend=mlx-audio model={self.model_name}, "
            f"forced_aligner={self.forced_aligner_name or '<none>'}, language={lang})"
        )
        with tempfile.TemporaryDirectory(prefix="video-learn-mlx-audio-") as tmpdir:
            tmp = Path(tmpdir)
            asr, text = self._generate_raw_text(
                generate_transcription,
                audio_file=audio_file,
                output_path=tmp / "asr",
                language=lang,
                duration_sec=duration_sec,
            )
            if not text:
                segments = self._segments_from_result(asr)
                if segments:
                    result = analyze_segments_quality(
                        segments,
                        self.quality,
                        stage="raw_segments",
                        duration_sec=duration_sec,
                    )
                    self._record_quality("raw_segments", 1, result)
                    if not result.ok and _quality_strict(self.quality):
                        raise ASRQualityError("raw_segments", result)
                    return segments
                self._emit("[transcribe] completed segments=0 (no text)")
                return []

            aligner = self._load_forced_aligner()
            if aligner is None:
                return [Segment(start=0.0, end=0.0, text=text)]

            segments = self._align_text(
                generate_transcription,
                aligner=aligner,
                audio_file=audio_file,
                output_path=tmp / "aligned",
                text=text,
                language=_alignment_language(lang, asr),
                duration_sec=duration_sec,
            )
            self._emit(f"[transcribe] completed segments={len(segments)}")
            return segments

    def align_text(self, audio_file: Path, text: str, language: str | None = None) -> list[Segment]:
        _, generate_transcription = self._deps()
        cleaned = str(text or "").strip()
        if not cleaned:
            raise ValueError("text is required")
        aligner = self._load_forced_aligner()
        if aligner is None:
            raise RuntimeError("mlx-audio forced aligner is not configured")
        lang = str(language or self.language or "auto").strip() or "auto"
        duration_sec = _probe_wav_duration(audio_file)
        self.last_quality_events = []
        self.last_alignment_detail = {"segments": [], "words": []}
        with tempfile.TemporaryDirectory(prefix="video-learn-mlx-align-") as tmpdir:
            return self._align_text(
                generate_transcription,
                aligner=aligner,
                audio_file=audio_file,
                output_path=Path(tmpdir) / "aligned",
                text=cleaned,
                language=_alignment_language(lang, None, cleaned),
                duration_sec=duration_sec,
            )

    def _generate_raw_text(
        self,
        generate_transcription: Callable[..., Any],
        *,
        audio_file: Path,
        output_path: Path,
        language: str,
        duration_sec: float | None,
    ) -> tuple[Any, str]:
        last_result = None
        warning_retry_used = False
        attempts = max(1, 1 + int(_quality_cfg(self.quality, "retry_attempts", 1)))
        for attempt in range(1, attempts + 1):
            max_tokens = self._max_tokens_for_attempt(duration_sec, attempt)
            self._begin_model_use()
            try:
                asr = generate_transcription(
                    model=self._load_model(),
                    audio=str(audio_file),
                    output_path=str(output_path),
                    format="txt",
                    verbose=False,
                    language=_generation_language(language),
                    max_tokens=max_tokens,
                )
            finally:
                self._end_model_use()
            text = str(getattr(asr, "text", "") or "").strip()
            result = analyze_text_quality(
                text,
                self.quality,
                stage="raw_text",
                duration_sec=duration_sec,
            )
            generation_tokens = getattr(asr, "generation_tokens", None)
            if generation_tokens is not None:
                generation_tokens = int(generation_tokens)
                issues = list(result.issues)
                if generation_tokens >= max_tokens:
                    issues.append(
                        ASRQualityIssue(
                            code="max_tokens",
                            message=f"generation reached the {max_tokens} token limit",
                        )
                    )
                result = ASRQualityResult(
                    ok=not issues,
                    stage=result.stage,
                    metrics={
                        **result.metrics,
                        "generation_tokens": generation_tokens,
                    },
                    issues=issues,
                    warnings=result.warnings,
                )
            self._record_quality("raw_text", attempt, result, max_tokens=max_tokens)
            if result.ok:
                if result.warnings and not warning_retry_used and attempt < attempts:
                    warning_retry_used = True
                    self._emit(
                        "[quality] raw_text warning "
                        f"attempt={attempt}/{attempts} warnings={_warning_codes(result)}"
                    )
                    continue
                return asr, text
            if not _quality_strict(self.quality):
                return asr, text
            last_result = result
            self._emit(
                "[quality] raw_text failed "
                f"attempt={attempt}/{attempts} issues={_issue_codes(result)}"
            )
            if any(
                issue.code in {"compression_ratio", "max_tokens"}
                for issue in result.issues
            ):
                break
        if last_result is not None:
            raise ASRQualityError("raw_text", last_result)
        raise RuntimeError("mlx-audio finished but returned empty transcription")

    def _align_text(
        self,
        generate_transcription: Callable[..., Any],
        *,
        aligner: Any,
        audio_file: Path,
        output_path: Path,
        text: str,
        language: str,
        duration_sec: float | None,
    ) -> list[Segment]:
        last_result = None
        attempts = max(1, 1 + int(_quality_cfg(self.quality, "retry_attempts", 1)))
        output_format = (
            self.output_format
            if self.output_format in {"srt", "vtt", "json", "txt"}
            else "srt"
        )
        for attempt in range(1, attempts + 1):
            self._begin_model_use()
            try:
                aligned = generate_transcription(
                    model=aligner,
                    audio=str(audio_file),
                    output_path=str(output_path),
                    format=output_format,
                    verbose=False,
                    text=text,
                    language=language,
                )
            finally:
                self._end_model_use()
            segments = _restore_aligned_text(text, self._segments_from_result(aligned))
            if not segments:
                raise RuntimeError("mlx-audio forced aligner finished but returned no segments")
            result = analyze_segments_quality(
                segments,
                self.quality,
                stage="aligned_segments",
                duration_sec=duration_sec,
            )
            self._record_quality("aligned_segments", attempt, result)
            if result.ok or not _quality_strict(self.quality):
                return segments
            last_result = result
            self._emit(
                "[quality] aligned_segments failed "
                f"attempt={attempt}/{attempts} issues={_issue_codes(result)}"
            )
        if last_result is not None:
            raise ASRQualityError("aligned_segments", last_result)
        raise RuntimeError("mlx-audio forced aligner finished but returned no segments")

    def _max_tokens_for_attempt(
        self,
        duration_sec: float | None,
        attempt: int,
    ) -> int:
        if not _quality_enabled(self.quality):
            return self.max_tokens
        duration = float(duration_sec or 0.0)
        if duration <= 0:
            dynamic_cap = min(self.max_tokens, 2048)
        else:
            max_chars_per_sec = float(_quality_cfg(self.quality, "max_chars_per_sec", 12.0))
            dynamic_cap = int(max(256, duration * max_chars_per_sec * 2.0))
            dynamic_cap = min(self.max_tokens, dynamic_cap)
        if attempt > 1:
            dynamic_cap = max(128, dynamic_cap // 2)
        return max(1, min(self.max_tokens, dynamic_cap))

    def _record_quality(
        self,
        stage: str,
        attempt: int,
        result: Any,
        *,
        max_tokens: int | None = None,
    ) -> None:
        payload = result.to_dict()
        payload["stage"] = stage
        payload["attempt"] = attempt
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        self.last_quality_events.append(payload)

    def _segments_from_result(self, result: Any) -> list[Segment]:
        raw_segments = getattr(result, "segments", None)
        if raw_segments is None and hasattr(result, "sentences"):
            raw_segments = getattr(result, "sentences", None)
        detail: dict[str, Any] = {"segments": [], "words": []}
        if not raw_segments:
            detail["words"] = self._extract_word_records(result)
            self.last_alignment_detail = detail
            return []

        segments: list[Segment] = []
        for item in raw_segments:
            if isinstance(item, dict):
                text = str(item.get("text", "")).strip()
                start = item.get("start", item.get("start_time", 0.0))
                end = item.get("end", item.get("end_time", start))
            else:
                text = str(getattr(item, "text", "")).strip()
                start = getattr(item, "start", getattr(item, "start_time", 0.0))
                end = getattr(item, "end", getattr(item, "end_time", start))
            if not text:
                continue
            try:
                start_value = round(float(start), 3)
                end_value = round(float(end), 3)
            except (TypeError, ValueError):
                continue
            if end_value < start_value:
                end_value = start_value
            segment_index = len(segments)
            words = self._extract_word_records(item, segment_index=segment_index)
            detail_segment: dict[str, Any] = {
                "index": segment_index,
                "start": start_value,
                "end": end_value,
                "text": text,
            }
            if words:
                detail_segment["words"] = words
                detail["words"].extend(words)
            else:
                record = _timing_record_from_segment(
                    text,
                    start_value,
                    end_value,
                    segment_index=segment_index,
                )
                if record is not None:
                    detail["words"].append(record)
            detail["segments"].append(detail_segment)
            segments.append(Segment(start=start_value, end=end_value, text=text))
        if not detail["words"]:
            detail["words"] = self._extract_word_records(result)
        self.last_alignment_detail = detail
        return segments

    def _extract_word_records(
        self,
        container: Any,
        *,
        segment_index: int | None = None,
    ) -> list[dict[str, Any]]:
        raw_words = _field(container, "words")
        if raw_words is None:
            raw_words = _field(container, "tokens")
        if raw_words is None:
            raw_words = _field(container, "characters")
        if raw_words is None:
            raw_words = _field(container, "chars")
        if not raw_words:
            return []

        records: list[dict[str, Any]] = []
        for raw in raw_words:
            record = _word_record(raw, segment_index=segment_index)
            if record is not None:
                records.append(record)
        return records


def _backend_state(backend: Any) -> dict[str, Any]:
    return {
        "quality_events": list(getattr(backend, "last_quality_events", []) or []),
        "alignment_detail": dict(
            getattr(backend, "last_alignment_detail", {}) or {}
        ),
    }


def _quality_config_payload(quality: Any) -> Any:
    if is_dataclass(quality):
        return asdict(quality)
    if isinstance(quality, dict) or quality is None:
        return quality
    return {
        key: value
        for key, value in vars(quality).items()
        if not key.startswith("_")
    }


def _mlx_process_main(
    connection: Any,
    idle_seconds: float,
    backend_factory: Callable[..., Any],
) -> None:
    backend: Any = None
    backend_config: dict[str, Any] | None = None
    pins: dict[str, float] = {}
    last_activity = monotonic()
    _LOGGER.info("mlx subprocess started pid=%s", os.getpid())
    try:
        while True:
            now = monotonic()
            pins = {
                session_id: deadline
                for session_id, deadline in pins.items()
                if deadline > now
            }
            idle_from = max([last_activity, *pins.values()])
            if not connection.poll(max(0.0, idle_from + idle_seconds - now)):
                _LOGGER.info("mlx subprocess exiting pid=%s reason=idle", os.getpid())
                return
            try:
                message = connection.recv()
            except EOFError:
                _LOGGER.info("mlx subprocess exiting pid=%s reason=parent_eof", os.getpid())
                return
            if not isinstance(message, dict):
                _LOGGER.info(
                    "mlx subprocess exiting pid=%s reason=invalid_message",
                    os.getpid(),
                )
                return
            kind = str(message.get("type") or "")
            if kind == "shutdown":
                _LOGGER.info(
                    "mlx subprocess exiting pid=%s reason=shutdown",
                    os.getpid(),
                )
                return
            if kind == "pin":
                session_id = str(message.get("session_id") or "")
                if session_id:
                    pins[session_id] = monotonic() + max(
                        0.0, float(message.get("seconds") or 0.0)
                    )
                continue
            if kind == "unpin":
                pins.pop(str(message.get("session_id") or ""), None)
                continue
            if kind != "request":
                _LOGGER.info(
                    "mlx subprocess exiting pid=%s reason=invalid_message_type",
                    os.getpid(),
                )
                return

            request_id = str(message.get("request_id") or "")
            operation = str(message.get("operation") or "")
            connection.send({"type": "started", "request_id": request_id})
            _LOGGER.info(
                "mlx subprocess request pid=%s request_id=%s operation=%s",
                os.getpid(),
                request_id,
                operation,
            )
            try:
                requested_config = dict(message.get("config") or {})
                if backend is None or requested_config != backend_config:
                    if backend is not None:
                        backend.release_models()
                    backend = backend_factory(**requested_config)
                    backend_config = requested_config
                backend.set_progress_callback(
                    lambda progress, request_id=request_id: connection.send(
                        {
                            "type": "progress",
                            "request_id": request_id,
                            "message": str(progress),
                        }
                    )
                )
                audio_file = Path(str(message.get("audio_file") or ""))
                language = message.get("language")
                if operation == "transcribe":
                    segments = backend.transcribe(audio_file, language=language)
                elif operation == "align_text":
                    segments = backend.align_text(
                        audio_file,
                        str(message.get("text") or ""),
                        language=language,
                    )
                else:
                    raise ValueError(f"unsupported MLX subprocess operation: {operation}")
                connection.send(
                    {
                        "type": "result",
                        "request_id": request_id,
                        "segments": [
                            {
                                "start": segment.start,
                                "end": segment.end,
                                "text": segment.text,
                                "speaker": segment.speaker,
                            }
                            for segment in segments
                        ],
                        **_backend_state(backend),
                    }
                )
                _LOGGER.info(
                    "mlx subprocess completed pid=%s request_id=%s operation=%s",
                    os.getpid(),
                    request_id,
                    operation,
                )
            except Exception as exc:  # noqa: BLE001
                error: dict[str, Any] = {
                    "type": "error",
                    "request_id": request_id,
                    "error_type": type(exc).__name__,
                    "message": str(exc),
                    **_backend_state(backend),
                }
                if isinstance(exc, ASRQualityError):
                    error.update(
                        {
                            "stage": exc.stage,
                            "result": exc.result.to_dict(),
                            "chunk_index": exc.chunk_index,
                        }
                    )
                connection.send(error)
                _LOGGER.info(
                    "mlx subprocess failed pid=%s request_id=%s operation=%s error=%s",
                    os.getpid(),
                    request_id,
                    operation,
                    type(exc).__name__,
                )
            finally:
                last_activity = monotonic()
    finally:
        if backend is not None:
            try:
                backend.release_models()
            except Exception:  # noqa: BLE001
                pass
        connection.close()


def _remote_error(message: dict[str, Any]) -> Exception:
    error_type = str(message.get("error_type") or "")
    detail = str(message.get("message") or "MLX subprocess failed")
    if error_type == "ASRQualityError":
        raw_result = dict(message.get("result") or {})
        stage = str(message.get("stage") or raw_result.get("stage") or "unknown")
        result = ASRQualityResult(
            ok=bool(raw_result.get("ok", False)),
            stage=str(raw_result.get("stage") or stage),
            metrics=dict(raw_result.get("metrics") or {}),
            issues=[
                ASRQualityIssue(
                    code=str(issue.get("code") or ""),
                    message=str(issue.get("message") or ""),
                )
                for issue in raw_result.get("issues") or []
                if isinstance(issue, dict)
            ],
            warnings=[
                ASRQualityIssue(
                    code=str(issue.get("code") or ""),
                    message=str(issue.get("message") or ""),
                )
                for issue in raw_result.get("warnings") or []
                if isinstance(issue, dict)
            ],
        )
        error: Exception = ASRQualityError(
            stage,
            result,
            chunk_index=message.get("chunk_index"),
        )
    elif error_type == "ValueError":
        error = ValueError(detail)
    else:
        error = RuntimeError(detail)
    error._mlx_state = message  # type: ignore[attr-defined]
    return error


class _MlxProcessClient:
    def __init__(
        self,
        *,
        idle_seconds: float = _SUBPROCESS_IDLE_SECONDS,
        backend_factory: Callable[..., Any] = MLXAudioASRBackend,
    ) -> None:
        self._context = multiprocessing.get_context("spawn")
        self._idle_seconds = float(idle_seconds)
        self._backend_factory = backend_factory
        self._request_lock = Lock()
        self._state_lock = Lock()
        self._process: Any = None
        self._connection: Any = None
        self._pins: dict[str, float] = {}
        self._reap_timer: Timer | None = None

    @property
    def start_method(self) -> str:
        return self._context.get_start_method()

    @property
    def is_alive(self) -> bool:
        with self._state_lock:
            if self._process is None:
                return False
            if self._process.is_alive():
                return True
            self._discard_locked(self._process, self._connection)
            return False

    def _discard_locked(
        self,
        process: Any,
        connection: Any,
        *,
        terminate: bool = False,
    ) -> None:
        if self._process is process and self._reap_timer is not None:
            self._reap_timer.cancel()
            self._reap_timer = None
        if connection is not None:
            connection.close()
        if process is not None:
            process.join(timeout=0.2)
            if terminate and process.is_alive():
                process.terminate()
                process.join(timeout=1.0)
                if process.is_alive():
                    process.kill()
                    process.join(timeout=1.0)
            process.close()
        if self._process is process:
            self._process = None
            self._connection = None

    def _schedule_reap_locked(
        self,
        process: Any,
        connection: Any,
        *,
        delay: float | None = None,
    ) -> None:
        if self._process is not process:
            return
        if self._reap_timer is not None:
            self._reap_timer.cancel()
        if delay is None:
            now = monotonic()
            latest_pin = max(
                (deadline for deadline in self._pins.values() if deadline > now),
                default=now,
            )
            delay = self._idle_seconds + max(0.0, latest_pin - now) + 0.05
        timer = Timer(
            max(0.05, delay),
            self._reap_process,
            (process, connection),
        )
        timer.daemon = True
        self._reap_timer = timer
        timer.start()

    def _schedule_reap(self, process: Any, connection: Any) -> None:
        with self._state_lock:
            self._schedule_reap_locked(process, connection)

    def _reap_process(self, process: Any, connection: Any) -> None:
        with self._state_lock:
            if self._process is not process:
                return
            self._reap_timer = None
            if process.is_alive():
                self._schedule_reap_locked(
                    process,
                    connection,
                    delay=min(max(self._idle_seconds / 4.0, 0.05), 1.0),
                )
                return
            self._discard_locked(process, connection)

    def _ensure_process_locked(self) -> tuple[Any, Any]:
        if self._process is not None and self._process.is_alive():
            if self._reap_timer is not None:
                self._reap_timer.cancel()
                self._reap_timer = None
            return self._process, self._connection
        if self._process is not None:
            self._discard_locked(self._process, self._connection)
        parent_connection, child_connection = self._context.Pipe(duplex=True)
        process = self._context.Process(
            target=_mlx_process_main,
            args=(child_connection, self._idle_seconds, self._backend_factory),
            name="sovoice-mlx",
        )
        process.start()
        child_connection.close()
        self._process = process
        self._connection = parent_connection
        now = monotonic()
        self._pins = {
            session_id: deadline
            for session_id, deadline in self._pins.items()
            if deadline > now
        }
        for session_id, deadline in self._pins.items():
            parent_connection.send(
                {
                    "type": "pin",
                    "session_id": session_id,
                    "seconds": deadline - now,
                }
            )
        _LOGGER.info("mlx subprocess launched pid=%s", process.pid)
        return process, parent_connection

    def _discard(self, process: Any, connection: Any) -> None:
        with self._state_lock:
            if self._process is process:
                self._discard_locked(process, connection, terminate=True)

    def request(
        self,
        payload: dict[str, Any],
        progress_callback: Callable[[str], None] | None,
    ) -> dict[str, Any]:
        with self._request_lock:
            for attempt in range(2):
                with self._state_lock:
                    process, connection = self._ensure_process_locked()
                started = False
                try:
                    duration = _probe_wav_duration(Path(payload.get("audio_file") or "")) or 0.0
                    budget = _SUBPROCESS_STARTUP_SECONDS + duration * _SUBPROCESS_SECONDS_PER_AUDIO_SECOND
                    deadline = monotonic() + budget
                    connection.send(payload)
                    while True:
                        remaining = deadline - monotonic()
                        if remaining <= 0:
                            raise TimeoutError("MLX subprocess inference timed out")
                        # Short polls also observe an explicit concurrent shutdown.
                        if not connection.poll(min(remaining, 0.25)):
                            continue
                        response = connection.recv()
                        if (
                            not isinstance(response, dict)
                            or response.get("request_id") != payload["request_id"]
                        ):
                            raise RuntimeError("invalid response from MLX subprocess")
                        response_type = str(response.get("type") or "")
                        if response_type == "started":
                            started = True
                            continue
                        if response_type == "progress" and started:
                            if progress_callback is not None:
                                progress_callback(str(response.get("message") or ""))
                            continue
                        if response_type == "result" and started:
                            return response
                        if response_type == "error" and started:
                            raise _remote_error(response)
                        raise RuntimeError("invalid response from MLX subprocess")
                except TimeoutError as exc:
                    self._discard(process, connection)
                    raise RuntimeError(str(exc)) from exc
                except (BrokenPipeError, EOFError, OSError) as exc:
                    self._discard(process, connection)
                    if not started and attempt == 0:
                        _LOGGER.info(
                            "mlx subprocess restarting request_id=%s operation=%s reason=pre_start_exit",
                            payload["request_id"],
                            payload["operation"],
                        )
                        continue
                    raise RuntimeError(
                        "MLX subprocess exited during inference"
                        if started
                        else "MLX subprocess exited before inference started"
                    ) from exc
                except RuntimeError as exc:
                    if str(exc) == "invalid response from MLX subprocess":
                        self._discard(process, connection)
                    raise
                finally:
                    if started:
                        self._schedule_reap(process, connection)
            raise RuntimeError("MLX subprocess could not start")

    def pin(self, session_id: str, seconds: float) -> None:
        session_id = str(session_id or "")
        if not session_id:
            return
        with self._request_lock:
            deadline = monotonic() + max(0.0, float(seconds))
            with self._state_lock:
                self._pins[session_id] = deadline
                process, connection = self._ensure_process_locked()
            try:
                connection.send(
                    {
                        "type": "pin",
                        "session_id": session_id,
                        "seconds": max(0.0, deadline - monotonic()),
                    }
                )
            except (BrokenPipeError, EOFError, OSError):
                self._discard(process, connection)
            else:
                self._schedule_reap(process, connection)

    def unpin(self, session_id: str) -> None:
        session_id = str(session_id or "")
        if not session_id:
            return
        with self._request_lock:
            with self._state_lock:
                self._pins.pop(session_id, None)
                process = self._process
                connection = self._connection
                if process is None or not process.is_alive():
                    if process is not None:
                        self._discard_locked(process, connection)
                    return
            try:
                connection.send({"type": "unpin", "session_id": session_id})
            except (BrokenPipeError, EOFError, OSError):
                self._discard(process, connection)
            else:
                with self._state_lock:
                    self._schedule_reap_locked(
                        process,
                        connection,
                        delay=0.05,
                    )

    def shutdown(self) -> None:
        request_idle = self._request_lock.acquire(blocking=False)
        try:
            with self._state_lock:
                self._pins.clear()
                process = self._process
                connection = self._connection
                if self._reap_timer is not None:
                    self._reap_timer.cancel()
                    self._reap_timer = None
            if process is None:
                return
            if request_idle:
                try:
                    connection.send({"type": "shutdown"})
                except (BrokenPipeError, EOFError, OSError):
                    pass
                process.join(timeout=5.0)
            with self._state_lock:
                if self._process is process:
                    self._discard_locked(
                        process,
                        connection,
                        terminate=process.is_alive(),
                    )
        finally:
            if request_idle:
                self._request_lock.release()


_SHARED_CLIENT_LOCK = Lock()
_SHARED_CLIENT: _MlxProcessClient | None = None


def _shared_client() -> _MlxProcessClient:
    global _SHARED_CLIENT
    with _SHARED_CLIENT_LOCK:
        if _SHARED_CLIENT is None:
            _SHARED_CLIENT = _MlxProcessClient()
        return _SHARED_CLIENT


def _shutdown_shared_client() -> None:
    with _SHARED_CLIENT_LOCK:
        client = _SHARED_CLIENT
    if client is not None:
        client.shutdown()


atexit.register(_shutdown_shared_client)


class MLXAudioSubprocessBackend:
    name = "mlx_audio"

    def __init__(
        self,
        model: str,
        forced_aligner: str | None = None,
        language: str = "auto",
        output_format: str = "srt",
        max_tokens: int = 8192,
        quality: Any = None,
        *,
        _client: _MlxProcessClient | None = None,
    ) -> None:
        self.model_name = str(model or "").strip()
        self.forced_aligner_name = str(forced_aligner or "").strip() or None
        self.language = str(language or "auto").strip() or "auto"
        self.output_format = str(output_format or "srt").strip().lower() or "srt"
        self.max_tokens = int(max_tokens or 8192)
        self.quality = quality
        self._client = _client
        self._progress_callback: Callable[[str], None] | None = None
        self.last_quality_events: list[dict[str, Any]] = []
        self.last_alignment_detail: dict[str, Any] = {"segments": [], "words": []}

    def set_progress_callback(self, callback: Any) -> None:
        self._progress_callback = callback

    def _process_client(self) -> _MlxProcessClient:
        return self._client or _shared_client()

    def _config(self) -> dict[str, Any]:
        return {
            "model": self.model_name,
            "forced_aligner": self.forced_aligner_name,
            "language": self.language,
            "output_format": self.output_format,
            "max_tokens": self.max_tokens,
            "quality": _quality_config_payload(self.quality),
        }

    def _invoke(
        self,
        operation: str,
        audio_file: Path,
        *,
        text: str | None = None,
        language: str | None = None,
    ) -> list[Segment]:
        self.last_quality_events = []
        self.last_alignment_detail = {"segments": [], "words": []}
        payload = {
            "type": "request",
            "request_id": uuid4().hex,
            "operation": operation,
            "audio_file": str(Path(audio_file).resolve()),
            "text": text,
            "language": str(language or self.language or "auto").strip() or "auto",
            "config": self._config(),
        }
        try:
            response = self._process_client().request(
                payload,
                self._progress_callback,
            )
        except Exception as exc:
            state = getattr(exc, "_mlx_state", {}) or {}
            self.last_quality_events = list(state.get("quality_events") or [])
            self.last_alignment_detail = dict(
                state.get("alignment_detail") or {"segments": [], "words": []}
            )
            raise
        self.last_quality_events = list(response.get("quality_events") or [])
        self.last_alignment_detail = dict(
            response.get("alignment_detail") or {"segments": [], "words": []}
        )
        return [
            Segment(
                start=float(segment.get("start") or 0.0),
                end=float(segment.get("end") or 0.0),
                text=str(segment.get("text") or ""),
                speaker=segment.get("speaker"),
            )
            for segment in response.get("segments") or []
            if isinstance(segment, dict)
        ]

    def transcribe(self, audio_file: Path, language: str | None = None) -> list[Segment]:
        return self._invoke("transcribe", audio_file, language=language)

    def align_text(
        self,
        audio_file: Path,
        text: str,
        language: str | None = None,
    ) -> list[Segment]:
        return self._invoke(
            "align_text",
            audio_file,
            text=str(text or ""),
            language=language,
        )

    def _pin_realtime_session(self, session_id: str, seconds: float) -> None:
        self._process_client().pin(session_id, seconds)

    def _unpin_realtime_session(self, session_id: str) -> None:
        self._process_client().unpin(session_id)

    def release_models(self) -> None:
        if self._client is not None:
            self._client.shutdown()
            return
        with _SHARED_CLIENT_LOCK:
            client = _SHARED_CLIENT
        if client is not None:
            client.shutdown()


def _probe_wav_duration(path: Path) -> float | None:
    try:
        with wave.open(str(path), "rb") as wav:
            rate = wav.getframerate()
            frames = wav.getnframes()
            return round(frames / float(rate), 3) if rate > 0 else None
    except Exception:
        return None


def _patch_transformers_tokenizer_register() -> None:
    try:
        from transformers.models.auto import tokenization_auto
    except Exception:
        return
    mapping = getattr(tokenization_auto, "TOKENIZER_MAPPING", None)
    register = getattr(mapping, "register", None)
    if register is None or getattr(register, "_sovoice_string_config_compat", False):
        return

    def register_compat(key: Any, value: Any, exist_ok: bool = False) -> Any:
        if isinstance(key, str):
            return None
        return register(key, value, exist_ok=exist_ok)

    register_compat._sovoice_string_config_compat = True  # type: ignore[attr-defined]
    mapping.register = register_compat


def _field(container: Any, key: str, default: Any = None) -> Any:
    if isinstance(container, dict):
        return container.get(key, default)
    return getattr(container, key, default)


def _generation_language(language: str) -> str | None:
    value = str(language or "").strip()
    return None if value.lower() == "auto" else value or None


def _alignment_tokenizer_language(language: str) -> str:
    value = str(language or "").strip()
    # ponytail: Korean uses the aligner's native whitespace tokenizer; add a
    # dedicated tokenizer only if measured alignment quality requires one.
    return "English" if value.lower() == "korean" else value


def _alignment_language(language: str, result: Any, text: str = "") -> str:
    configured = _generation_language(language)
    if configured:
        return _alignment_tokenizer_language(configured)
    detected = _field(result, "language")
    if isinstance(detected, (list, tuple)):
        detected = detected[0] if detected else None
    if detected:
        return _alignment_tokenizer_language(str(detected))
    if any("\u3040" <= char <= "\u30ff" for char in text):
        return "Japanese"
    if any("\uac00" <= char <= "\ud7af" for char in text):
        return "English"
    if any("\u3400" <= char <= "\u9fff" for char in text):
        return "Chinese"
    return "English"


def _restore_aligned_text(text: str, segments: list[Segment]) -> list[Segment]:
    raw = str(text or "").strip()
    if not raw or not segments:
        return segments

    def key(value: str) -> str:
        return "".join(char for char in value if char == "'" or char.isalnum())

    keys = [key(segment.text) for segment in segments]
    positions = [index for index, char in enumerate(raw) if char == "'" or char.isalnum()]
    if not all(keys) or "".join(keys) != "".join(raw[index] for index in positions):
        return segments

    ranges: list[tuple[int, int]] = []
    cursor = 0
    for value in keys:
        start = positions[cursor]
        cursor += len(value)
        ranges.append((start, positions[cursor - 1] + 1))

    boundaries = [0]
    for (_, end), (next_start, _) in zip(ranges, ranges[1:]):
        gap = raw[end:next_start]
        spaces = [index for index, char in enumerate(gap) if char.isspace()]
        boundaries.append(end + spaces[-1] + 1 if spaces else next_start)
    boundaries.append(len(raw))

    return [
        Segment(
            start=segment.start,
            end=segment.end,
            text=raw[start:end].strip(),
            speaker=segment.speaker,
        )
        for segment, start, end in zip(segments, boundaries, boundaries[1:])
    ]


def _word_record(raw: Any, *, segment_index: int | None) -> dict[str, Any] | None:
    text = (
        _field(raw, "word")
        or _field(raw, "text")
        or _field(raw, "token")
        or _field(raw, "char")
    )
    text_value = str(text or "").strip()
    if not text_value:
        return None

    start = _field(raw, "start", _field(raw, "start_time"))
    end = _field(raw, "end", _field(raw, "end_time"))
    timestamp = _field(raw, "timestamp")
    if (start is None or end is None) and isinstance(timestamp, (list, tuple)) and len(timestamp) >= 2:
        start = timestamp[0]
        end = timestamp[1]
    if start is None or end is None:
        return None

    try:
        start_value = round(float(start), 3)
        end_value = round(float(end), 3)
    except (TypeError, ValueError):
        return None
    if end_value < start_value:
        end_value = start_value

    record: dict[str, Any] = {
        "word": text_value,
        "start": start_value,
        "end": end_value,
    }
    if segment_index is not None:
        record["segment_index"] = segment_index
    score = _field(raw, "score", _field(raw, "confidence"))
    if score is not None:
        try:
            record["score"] = round(float(score), 6)
        except (TypeError, ValueError):
            pass
    return record


def _timing_record_from_segment(
    text: str,
    start: float,
    end: float,
    *,
    segment_index: int,
) -> dict[str, Any] | None:
    value = str(text or "").strip()
    compact = "".join(value.split())
    if not compact or end <= start or len(compact) > 8:
        return None
    return {
        "word": value,
        "start": start,
        "end": end,
        "segment_index": segment_index,
        "unit": "char" if len(compact) == 1 else "token",
        "source": "aligned_segment",
    }


def _quality_cfg(quality: Any, key: str, default: Any) -> Any:
    if quality is None:
        return default
    if isinstance(quality, dict):
        return quality.get(key, default)
    return getattr(quality, key, default)


def _quality_enabled(quality: Any) -> bool:
    return bool(_quality_cfg(quality, "enabled", True))


def _quality_strict(quality: Any) -> bool:
    return bool(_quality_cfg(quality, "strict", True))


def _issue_codes(result: Any) -> str:
    return ",".join(str(issue.code) for issue in getattr(result, "issues", []))


def _warning_codes(result: Any) -> str:
    return ",".join(str(issue.code) for issue in getattr(result, "warnings", []))
