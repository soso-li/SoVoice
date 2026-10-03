from __future__ import annotations

import json
import hashlib
import shutil
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
import re
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, unquote, urlparse, urlunparse
import wave

from .asr import (
    build_configured_segments,
    build_backend,
    prepare_subtitle_segments,
    write_semantic_segments,
    write_srt,
    write_timed_segments,
    write_transcript,
    write_transcript_markdown,
    write_verbose_transcript,
    write_words,
)
from .asr.base import Segment
from .asr.chunking import (
    build_chunk_plan,
    merge_overlapping_segments,
    offset_segments,
    silero_boundaries,
    write_chunk_manifest,
)
from .asr.dictionary import (
    apply_dictionary_to_segments,
    apply_dictionary_to_words,
    dictionary_hotwords,
    normalize_dictionary,
)
from .asr.diarize import assign_speakers_to_segments, diarization_stage, diarize_audio
from .asr.quality import ASRQualityError, analyze_segments_quality
from .asr.segmentation import pad_segment_boundaries
from .audio import normalize_audio, probe_duration_seconds
from .config import AppConfig, QWEN_ASR_4BIT_MODEL, QWEN_ASR_8BIT_MODEL
from .download.service import download_media as download_media_with_provider
from .download.urls import normalize_media_url
from .transient_jobs import (
    STEP_ORDER,
    TransientJobStore,
    append_error,
    append_warning,
    clear_failure,
    mark_step,
    set_artifact,
    set_failure,
)


_ASR_HEARTBEAT_INTERVAL_SEC = 30.0
_PARALLEL_ASR_BACKENDS = {"dashscope", "qwen_api", "qwen3_api", "cloud_api"}
_ASR_LANGUAGE_BY_SOURCE_CODE = {
    "de": "German",
    "en": "English",
    "es": "Spanish",
    "fr": "French",
    "ja": "Japanese",
    "ko": "Korean",
    "yue": "Cantonese",
    "zh": "Chinese",
}
TRANSIENT_RECOVERY_SECONDS = 7 * 24 * 60 * 60


class NoSpeechDetectedError(RuntimeError):
    pass


def _allows_parallel_asr_backend(name: str | None) -> bool:
    return str(name or "").strip().lower().replace("-", "_") in _PARALLEL_ASR_BACKENDS


def _effective_asr_language(configured: str, source_metadata: Any) -> str:
    language = str(configured or "auto").strip() or "auto"
    if language.lower() != "auto" or not isinstance(source_metadata, dict):
        return language
    source_code = str(source_metadata.get("language") or "").strip().lower()
    return _ASR_LANGUAGE_BY_SOURCE_CODE.get(source_code.split("-", 1)[0], language)


def _quality_summary(events: list[dict[str, Any]]) -> dict[str, Any]:
    failure_count = sum(1 for event in events if event.get("ok") is False)
    warning_count = sum(len(event.get("warnings", [])) for event in events)
    return {
        "ok": failure_count == 0,
        "event_count": len(events),
        "failure_count": failure_count,
        "warning_count": warning_count,
    }


def _chunk_summary(plan: Any) -> dict[str, Any]:
    manifest = plan.manifest if isinstance(getattr(plan, "manifest", None), dict) else {}
    summary = {
        "mode": plan.mode,
        "chunk_count": len(plan.chunks),
        "duration_sec": manifest.get("duration_sec"),
        "split_mode": manifest.get("split_mode"),
    }
    if manifest.get("fallback_reason"):
        summary["fallback_reason"] = manifest["fallback_reason"]
    return summary


def _offset_word_records(
    detail: Any,
    *,
    offset_sec: float,
    chunk_index: int,
) -> list[dict[str, Any]]:
    if not isinstance(detail, dict):
        return []
    records: list[dict[str, Any]] = []
    for raw in detail.get("words") or []:
        if not isinstance(raw, dict):
            continue
        try:
            start = round(max(0.0, float(raw["start"]) + offset_sec), 3)
            end = round(max(0.0, float(raw["end"]) + offset_sec), 3)
        except (KeyError, TypeError, ValueError):
            continue
        if end < start:
            end = start
        word = {key: value for key, value in raw.items() if key not in {"start", "end"}}
        word["start"] = start
        word["end"] = end
        word["chunk_index"] = chunk_index
        records.append(word)
    return records


def _dedupe_word_records(words: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, float, float]] = set()
    out: list[dict[str, Any]] = []
    for word in words:
        try:
            start = round(float(word["start"]), 2)
            end = round(float(word["end"]), 2)
        except (KeyError, TypeError, ValueError):
            continue
        key = (str(word.get("word") or word.get("text") or ""), start, end)
        if key in seen:
            continue
        seen.add(key)
        out.append(word)
    return out


def _compact_word_record(word: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in ("word", "text", "start", "end", "score", "confidence", "unit", "source"):
        if key in word:
            out[key] = word[key]
    return out


def _words_by_segment(
    segments: list[Segment],
    words: list[dict[str, Any]],
) -> dict[int, list[dict[str, Any]]]:
    mapping: dict[int, list[dict[str, Any]]] = {idx: [] for idx in range(len(segments))}
    for word in words:
        try:
            start = float(word["start"])
            end = float(word["end"])
        except (KeyError, TypeError, ValueError):
            continue
        midpoint = (start + end) / 2.0
        for idx, seg in enumerate(segments):
            if float(seg.start) - 0.05 <= midpoint <= float(seg.end) + 0.05:
                mapping[idx].append(_compact_word_record(word))
                break
    return mapping


class Pipeline:
    def __init__(
        self,
        base_dir: Path,
        config: AppConfig,
        event_callback: Callable[[str], None] | None = None,
    ) -> None:
        self.base_dir = base_dir
        self.config = config
        self.event_callback = event_callback

        workspace = Path(config.workspace_dir)
        if not workspace.is_absolute():
            workspace = base_dir / workspace

        self.store = TransientJobStore(workspace.resolve())

    def _emit(self, message: str) -> None:
        if self.event_callback is not None:
            self.event_callback(message)

    @staticmethod
    def _sanitize_job_title_for_dir(title: str) -> str:
        text = re.sub(r'[\\/:*?"<>|\x00-\x1F]+', "-", str(title or ""))
        text = " ".join(text.split()).strip(" .")
        return text or "untitled"

    def _resolve_job_sequence(self, current_job_id: str) -> int:
        try:
            job = self.store.load(current_job_id)
            sequence = int(job.get("sequence") or 0)
            if sequence > 0:
                return sequence
        except Exception:
            pass
        return 1

    def _rename_job_dir_by_title(self, job: dict[str, Any]) -> Path:
        current_dir = self.store.job_dir(job)
        title = str(job.get("source_title") or "").strip()
        if not title:
            return current_dir

        try:
            sequence = int(job.get("sequence") or 0)
        except (TypeError, ValueError):
            sequence = 0
        if sequence <= 0:
            sequence = self._resolve_job_sequence(str(job.get("job_id", "")))
        base_name = f"{sequence:03d}-{self._sanitize_job_title_for_dir(title)}"
        new_name = base_name
        suffix = 2
        while True:
            target = self.store.workspace_dir / new_name
            if not target.exists() or target.resolve() == current_dir.resolve():
                break
            new_name = f"{base_name}-{suffix}"
            suffix += 1

        try:
            renamed = self.store.rename_job_dir(job, new_name)
            self._emit(f"[job] dir={renamed}")
            return renamed
        except Exception:
            return current_dir

    def run(
        self,
        url: str,
        asr_override: str | None = None,
        *,
        retain_transient: bool = False,
        force_new: bool = False,
        strategy_override: str | None = None,
    ) -> dict[str, Any]:
        backend = (asr_override or self.config.asr.backend).strip().lower()
        source_key, source_kind = self.source_identity(url)
        run_signature = self.run_signature(backend)
        reusable = None
        if not force_new:
            reusable = self.store.find_reusable(
                source_key=source_key,
                run_signature=run_signature,
            )
        if reusable is not None:
            self._emit(
                f"[reuse] job_id={reusable['job_id']} status={reusable.get('status')}"
            )
            return reusable
        job = self.store.create(
            url=url,
            asr_backend=backend,
            source_key=source_key,
            run_signature=run_signature,
            source_kind=source_kind,
        )
        if strategy_override:
            job["settings"]["asr_strategy"] = strategy_override
        self._emit(f"[start] job_id={job['job_id']} backend={backend}")
        self._emit(f"[start] job_dir={self.store.job_dir(job)}")
        self._execute(job, retain_transient=retain_transient)
        return self.store.load(job["job_id"])

    def run_signature(self, backend: str | None = None) -> str:
        payload = {
            "asr_backend": str(backend or self.config.asr.backend).strip().lower(),
            "mlx_audio": asdict(self.config.asr.mlx_audio),
            "strategy": asdict(self.config.asr.strategy),
            "quality": asdict(self.config.asr.quality),
            "dictionary": normalize_dictionary(self.config.dictionary.terms),
            "diarization": asdict(self.config.diarization),
            "segmentation": asdict(self.config.segmentation),
            "download": {
                "provider": self.config.download.provider,
                "format": self.config.download.providers.ytdlp.format,
            },
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def source_identity(self, url: str) -> tuple[str, str]:
        normalized = normalize_media_url(url)
        parsed = urlparse(normalized)
        if parsed.scheme == "file":
            path = Path(unquote(parsed.path)).expanduser().resolve()
            stat = path.stat()
            return (
                f"local:{path}:{stat.st_size}:{stat.st_mtime_ns}",
                "local_file",
            )
        return f"url:{_source_url_key(normalized)}", "url"

    def resume(
        self,
        job_id: str,
        asr_override: str | None = None,
        *,
        retain_transient: bool = False,
        strategy_override: str | None = None,
    ) -> dict[str, Any]:
        job = self.store.load(job_id)
        if asr_override:
            job["settings"]["asr_backend"] = asr_override.strip().lower()
        if strategy_override:
            job["settings"]["asr_strategy"] = strategy_override
        self.store.save(job)
        self._emit(f"[resume] job_id={job['job_id']}")
        self._execute(job, retain_transient=retain_transient)
        return self.store.load(job_id)

    def _execute(
        self,
        job: dict[str, Any],
        *,
        retain_transient: bool = False,
    ) -> None:
        for step in STEP_ORDER:
            if job["steps"].get(step) == "completed":
                continue

            try:
                clear_failure(job)
                mark_step(job, step, "running")
                job["status"] = "running"
                self.store.save(job)
                self._emit(f"[step] {step}: running")
                handler = getattr(self, f"_step_{step}")
                if step == "transcribe":
                    handler(job, retain_transient=retain_transient)
                else:
                    handler(job)
                mark_step(job, step, "completed")
                self.store.save(job)
                self._emit(f"[step] {step}: completed")
            except Exception as exc:
                mark_step(job, step, "failed")
                job["status"] = "failed"
                append_error(job, step, str(exc))
                set_failure(job, step, str(exc))
                self.store.save(job)
                self._emit(f"[step] {step}: failed -> {exc}")
                raise

        job["current_step"] = None
        job["status"] = "completed"
        self.store.save(job)
        self._emit(f"[done] job_id={job['job_id']} status=completed")

    def _step_download(self, job: dict[str, Any]) -> None:
        job_dir = self.store.job_dir(job)
        normalized = normalize_media_url(job["url"])
        job["effective_url"] = normalized
        if not job.get("source_key") or not job.get("source_kind"):
            source_key, source_kind = self.source_identity(normalized)
            job["source_key"] = source_key
            job["source_kind"] = source_kind
        if not job.get("run_signature"):
            backend_name = job.get("settings", {}).get("asr_backend", self.config.asr.backend)
            job["run_signature"] = self.run_signature(str(backend_name))
        if normalized != job["url"]:
            self._emit(f"[input] normalized_url={normalized}")
        download_result = download_media_with_provider(normalized, job_dir, config=self.config)
        source_file = download_result.source_file
        job["effective_url"] = download_result.effective_url
        if download_result.title:
            job["source_title"] = download_result.title
        if not job.get("source_title"):
            job["source_title"] = source_file.stem
        job["download_provider"] = download_result.provider_name
        if download_result.metadata:
            job["source_metadata"] = download_result.metadata
            duration = download_result.metadata.get("duration")
            if (
                isinstance(duration, (int, float))
                and not isinstance(duration, bool)
                and duration > 0
            ):
                job["duration_sec"] = float(duration)
            warnings = download_result.metadata.get("warnings")
            if isinstance(warnings, list):
                for warning in warnings:
                    append_warning(job, "download", str(warning))
        job_dir = self._rename_job_dir_by_title(job)
        source_file = job_dir / source_file.name
        set_artifact(job, "source_media", source_file, job_dir)
        if source_file.exists():
            job["source_hash"] = _sha256_file(source_file)
        self._emit(f"[artifact] source_media={source_file}")

    def _step_normalize_audio(self, job: dict[str, Any]) -> None:
        job_dir = self.store.job_dir(job)
        source_file = self._require_artifact(job, "source_media")
        output = job_dir / "asr_input_16k_mono.wav"
        if source_file.resolve() == output.resolve():
            output = job_dir / "asr_input_16k_mono.normalized.wav"
        normalize_audio(source_file, output)
        set_artifact(job, "normalized_audio", output, job_dir)
        self._emit(f"[artifact] normalized_audio={output}")

        if not job.get("duration_sec"):
            duration = probe_duration_seconds(source_file) or probe_duration_seconds(output)
            if duration is not None:
                job["duration_sec"] = duration

    def _step_transcribe(
        self,
        job: dict[str, Any],
        *,
        retain_transient: bool = False,
    ) -> None:
        job_dir = self.store.job_dir(job)
        audio_file = self._normalized_audio_for_transcribe(job)

        backend_name = job.get("settings", {}).get("asr_backend", self.config.asr.backend)
        strategy = replace(
            self.config.asr.strategy,
            mode=job.get("settings", {}).get(
                "asr_strategy",
                self.config.asr.strategy.mode,
            ),
        )
        dictionary_terms = normalize_dictionary(self.config.dictionary.terms)
        model_name = str(getattr(self.config.asr.mlx_audio, "model", "") or "")
        active_model_name = model_name
        language = _effective_asr_language(
            str(getattr(self.config.asr.mlx_audio, "language", "") or "auto"),
            job.get("source_metadata"),
        )
        audio_duration = job.get("duration_sec") or probe_duration_seconds(audio_file)
        if audio_duration and not job.get("duration_sec"):
            job["duration_sec"] = audio_duration
        self._emit(
            f"[transcribe] backend={backend_name} audio={audio_file.name} "
            "This step may take a while for long audio or first-time model download."
        )
        started = time.monotonic()
        stop_event = threading.Event()
        status_lock = threading.Lock()

        def model_mode_label(model: str) -> str:
            lowered = model.lower()
            if "bf16" in lowered:
                return "BF16"
            if "8bit" in lowered or "8-bit" in lowered:
                return "8-bit"
            if "4bit" in lowered or "4-bit" in lowered:
                return "4-bit"
            if "q4_k" in lowered:
                return "Q4_K_M + BF16 aligner"
            return model or str(backend_name)

        def update_asr_status(**values: Any) -> None:
            with status_lock:
                elapsed = max(0.0, time.monotonic() - started)
                duration_value = float(job.get("duration_sec") or audio_duration or 0.0)
                status = job.setdefault("asr_status", {})
                status.update(
                    {
                        "backend": str(backend_name),
                        "model": active_model_name,
                        "model_mode": model_mode_label(active_model_name),
                        "forced_aligner": self.config.asr.mlx_audio.forced_aligner,
                        "language": language,
                        "audio_duration_sec": duration_value or None,
                        "elapsed_sec": round(elapsed, 3),
                    }
                )
                if duration_value > 0:
                    status["rtf"] = round(elapsed / duration_value, 3)
                status.update(values)
                self.store.save(job)

        def set_transcribe_artifact(key: str, path: Path) -> None:
            with status_lock:
                set_artifact(job, key, path, job_dir)

        update_asr_status(
            phase="starting",
            chunk_count=0,
            current_chunk_index=0,
            segments_count=0,
        )

        def hf_incomplete_hint() -> str | None:
            if "qwen" not in backend_name:
                return None
            hub = Path.home() / ".cache" / "huggingface" / "hub"
            if not hub.exists():
                return None
            incomplete = list(hub.rglob("*.incomplete"))
            if not incomplete:
                return None
            total = 0
            largest = 0
            for path in incomplete:
                try:
                    size = path.stat().st_size
                except OSError:
                    continue
                total += size
                if size > largest:
                    largest = size
            if total <= 0:
                return None
            total_gb = total / (1024**3)
            largest_mb = largest / (1024**2)
            return (
                f"hf_download_incomplete={len(incomplete)} "
                f"total={total_gb:.2f}GB largest={largest_mb:.0f}MB"
            )

        def heartbeat() -> None:
            while not stop_event.wait(_ASR_HEARTBEAT_INTERVAL_SEC):
                elapsed = int(time.monotonic() - started)
                msg = f"[transcribe] still running elapsed={elapsed}s"
                hint = hf_incomplete_hint()
                if hint:
                    msg += f" {hint}"
                self._emit(msg)
                update_asr_status(last_heartbeat_at=datetime.now(UTC).isoformat())

        hb = threading.Thread(target=heartbeat, daemon=True)
        hb.start()
        quality_events: list[dict[str, Any]] = []
        chunk_fallbacks: list[dict[str, Any]] = []

        def build_worker_backend(
            label: str = "",
            *,
            model: str | None = None,
        ) -> Any:
            asr_cfg = replace(
                self.config.asr,
                mlx_audio=replace(self.config.asr.mlx_audio, language=language),
            )
            if model is not None:
                asr_cfg = replace(
                    asr_cfg,
                    mlx_audio=replace(asr_cfg.mlx_audio, model=model),
                )
            worker_backend = build_backend(asr_cfg, backend_override=backend_name)
            hotwords = dictionary_hotwords(dictionary_terms)
            if hotwords and hasattr(worker_backend, "set_hotwords"):
                worker_backend.set_hotwords(hotwords)
            if hasattr(worker_backend, "set_progress_callback"):
                prefix = f"{label} " if label else ""
                worker_backend.set_progress_callback(
                    lambda msg, prefix=prefix: self._emit(f"[transcribe] {prefix}{msg}")
                )
            return worker_backend

        def chunk_quality_records(chunk: Any, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
            records: list[dict[str, Any]] = []
            for event in events:
                chunk_info = {
                    "index": chunk.index,
                    "start": chunk.start,
                    "end": chunk.end,
                    "path": chunk.path.name,
                }
                records.append(
                    {
                        "chunk": chunk_info,
                        **event,
                    }
                )
            return records

        def write_quality_report() -> None:
            if not self.config.asr.quality.save_debug_artifacts:
                return
            report_path = job_dir / "asr_quality_report.json"
            payload = {
                "enabled": self.config.asr.quality.enabled,
                "strict": self.config.asr.quality.strict,
                "failure_count": sum(1 for event in quality_events if not event.get("ok", True)),
                "warning_count": sum(len(event.get("warnings", [])) for event in quality_events),
                "chunk_fallbacks": chunk_fallbacks,
                "events": quality_events,
            }
            report_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            set_transcribe_artifact("asr_quality_report", report_path)

        try:
            plan = build_chunk_plan(
                audio_file,
                job_dir,
                strategy,
            )
            manifest_path = job_dir / "asr_chunks.json"
            write_chunk_manifest(plan, manifest_path)
            set_transcribe_artifact("asr_chunks", manifest_path)
            self._emit(
                f"[transcribe] strategy={plan.mode} chunks={len(plan.chunks)} "
                f"max={strategy.max_chunk_sec}s"
            )
            update_asr_status(
                phase="transcribing",
                chunk_strategy=plan.mode,
                chunk_count=len(plan.chunks),
                current_chunk_index=0,
                chunk_summary=_chunk_summary(plan),
            )
            if plan.mode == "silero_vad" and not plan.chunks:
                raise NoSpeechDetectedError("Silero VAD detected no speech")

            def record_chunk_fallback(record: dict[str, Any]) -> None:
                with status_lock:
                    chunk_fallbacks.append(record)
                    plan.manifest["chunk_fallbacks"] = chunk_fallbacks
                    write_chunk_manifest(plan, manifest_path)

            def copy_wav_window(source: Path, target: Path, start: float, end: float) -> None:
                target.parent.mkdir(parents=True, exist_ok=True)
                with wave.open(str(source), "rb") as src:
                    params = src.getparams()
                    rate = src.getframerate()
                    first_frame = max(0, int(start * rate))
                    last_frame = min(src.getnframes(), int(end * rate))
                    src.setpos(first_frame)
                    raw = src.readframes(max(0, last_frame - first_frame))
                with wave.open(str(target), "wb") as out:
                    out.setparams(params)
                    out.writeframes(raw)

            def absolute_segments(
                segments_to_offset: list[Segment],
                *,
                start: float,
                end: float,
            ) -> list[Segment]:
                if (
                    len(segments_to_offset) == 1
                    and segments_to_offset[0].start == 0
                    and segments_to_offset[0].end == 0
                ):
                    return [Segment(start=start, end=end, text=segments_to_offset[0].text)]
                return offset_segments(segments_to_offset, start)

            def retry_quality_chunk(
                chunk: Any,
                worker_backend: Any,
                original_events: list[dict[str, Any]],
                original_error: ASRQualityError,
            ) -> dict[str, Any] | None:
                retry_dir = job_dir / "asr_audio_chunks" / "fallback"
                record: dict[str, Any] = {
                    "chunk_index": chunk.index,
                    "reason": f"{original_error.stage}:" + ",".join(
                        issue.code for issue in original_error.result.issues
                    ),
                    "original": {
                        "start": chunk.start,
                        "end": chunk.end,
                        "path": chunk.path.name,
                    },
                    "original_events": original_events,
                    "attempts": [],
                }
                attempt_number = 0

                def split_window(
                    source_path: Path,
                    start: float,
                    end: float,
                    depth: int,
                ) -> tuple[list[Segment], list[dict[str, Any]], list[dict[str, Any]]] | None:
                    nonlocal attempt_number
                    duration = end - start
                    if depth > 2 or duration <= 0:
                        return None
                    relative_windows = silero_boundaries(
                        source_path,
                        strategy=strategy,
                        max_chunk_sec=duration / 2.0,
                    )
                    if len(relative_windows) < 2:
                        midpoint = start + (duration / 2.0)
                        windows = [(start, midpoint), (midpoint, end)]
                        cut_reason = "fixed_midpoint"
                    else:
                        windows = [
                            (start + relative_start, start + relative_end)
                            for relative_start, relative_end in relative_windows
                        ]
                        cut_reason = "silero_vad"
                    attempt_number += 1
                    current_attempt = attempt_number
                    attempt_record: dict[str, Any] = {
                        "strategy": "recursive_split",
                        "depth": depth,
                        "cut_reason": cut_reason,
                        "windows": [],
                        "status": "ok",
                    }
                    record["attempts"].append(attempt_record)
                    local_segments: list[Segment] = []
                    local_words: list[dict[str, Any]] = []
                    local_events: list[dict[str, Any]] = []
                    for part_index, (part_start, part_end) in enumerate(windows, start=1):
                        path = retry_dir / (
                            f"chunk_{chunk.index:03d}_retry_{depth}_{current_attempt}_{part_index}.wav"
                        )
                        copy_wav_window(audio_file, path, part_start, part_end)
                        retry_chunk = SimpleNamespace(
                            index=chunk.index,
                            start=round(part_start, 3),
                            end=round(part_end, 3),
                            path=path,
                        )
                        attempt_record["windows"].append(
                            {
                                "start": retry_chunk.start,
                                "end": retry_chunk.end,
                                "path": path.name,
                            }
                        )
                        try:
                            segments_part = worker_backend.transcribe(path)
                        except ASRQualityError as exc:
                            attempt_record.setdefault("quality_failures", []).extend(
                                chunk_quality_records(
                                    retry_chunk,
                                    list(getattr(worker_backend, "last_quality_events", []) or []),
                                )
                            )
                            nested = split_window(path, part_start, part_end, depth + 1)
                            if nested is None:
                                attempt_record["status"] = "failed"
                                attempt_record["error"] = str(exc)
                                return None
                            nested_segments, nested_words, nested_events = nested
                            local_segments.extend(nested_segments)
                            local_words.extend(nested_words)
                            local_events.extend(nested_events)
                            continue
                        except BaseException as exc:  # noqa: BLE001
                            attempt_record["status"] = "failed"
                            attempt_record["error"] = str(exc)
                            return None
                        if not segments_part:
                            attempt_record["windows"][-1]["status"] = "empty"
                            continue
                        local_events.extend(
                            chunk_quality_records(
                                retry_chunk,
                                list(getattr(worker_backend, "last_quality_events", []) or []),
                            )
                        )
                        local_words.extend(
                            _offset_word_records(
                                getattr(worker_backend, "last_alignment_detail", {}),
                                offset_sec=float(part_start),
                                chunk_index=int(chunk.index),
                            )
                        )
                        local_segments.extend(
                            absolute_segments(
                                segments_part,
                                start=float(part_start),
                                end=float(part_end),
                            )
                        )
                    attempt_record["segments_count"] = len(local_segments)
                    return local_segments, local_words, local_events

                recovered = split_window(
                    chunk.path,
                    float(chunk.start),
                    float(chunk.end),
                    1,
                )
                if recovered is not None:
                    local_segments, local_words, local_events = recovered
                    record["selected"] = "recursive_split"
                    record_chunk_fallback(record)
                    self._emit(
                        f"[transcribe] chunk={chunk.index} fallback=recursive_split "
                        f"segments={len(local_segments)}"
                    )
                    return {
                        "segments": local_segments,
                        "words": local_words,
                        "quality_events": local_events,
                        "fallback": record,
                    }
                record["selected"] = None
                record_chunk_fallback(record)
                return None

            def process_chunk(chunk: Any, worker_backend: Any) -> dict[str, Any]:
                chunk_started = time.monotonic()
                self._emit(
                    f"[transcribe] chunk={chunk.index}/{len(plan.chunks)} "
                    f"start={chunk.start:.3f}s end={chunk.end:.3f}s file={chunk.path.name}"
                )
                local_quality_events: list[dict[str, Any]] = []
                fallback_segments: list[Segment] | None = None
                fallback_words: list[dict[str, Any]] = []
                try:
                    chunk_segments = worker_backend.transcribe(chunk.path)
                except BaseException as exc:  # noqa: BLE001
                    original_events = chunk_quality_records(
                        chunk,
                        list(getattr(worker_backend, "last_quality_events", []) or []),
                    )
                    if isinstance(exc, ASRQualityError):
                        fallback = retry_quality_chunk(chunk, worker_backend, original_events, exc)
                        if fallback is not None:
                            local_quality_events.extend(list(fallback.get("quality_events") or []))
                            fallback_segments = list(fallback.get("segments") or [])
                            fallback_words = list(fallback.get("words") or [])
                            chunk_segments = fallback_segments
                        else:
                            local_quality_events.extend(original_events)
                            return {
                                "chunk": chunk,
                                "error": exc,
                                "quality_events": local_quality_events,
                                "elapsed_sec": round(max(0.0, time.monotonic() - chunk_started), 3),
                                "segments_count": 0,
                            }
                    else:
                        local_quality_events.extend(original_events)
                        return {
                            "chunk": chunk,
                            "error": exc,
                            "quality_events": local_quality_events,
                            "elapsed_sec": round(max(0.0, time.monotonic() - chunk_started), 3),
                            "segments_count": 0,
                        }
                else:
                    local_quality_events.extend(
                        chunk_quality_records(
                            chunk,
                            list(getattr(worker_backend, "last_quality_events", []) or []),
                        )
                    )

                if fallback_segments is None:
                    local_words = _offset_word_records(
                        getattr(worker_backend, "last_alignment_detail", {}),
                        offset_sec=float(chunk.start),
                        chunk_index=int(chunk.index),
                    )
                    chunk_duration = max(0.0, float(chunk.end) - float(chunk.start))
                else:
                    local_words = fallback_words
                    chunk_duration = max(0.0, float(chunk.end) - float(chunk.start))

                def assess_pipeline_segments(segments_to_check: list[Segment]) -> Any:
                    quality_segments = segments_to_check
                    if segments_to_check and all(
                        seg.end <= seg.start for seg in segments_to_check
                    ):
                        if len(segments_to_check) == 1:
                            quality_segments = [
                                Segment(
                                    start=0.0,
                                    end=chunk_duration,
                                    text=segments_to_check[0].text,
                                )
                            ]
                        else:
                            quality_segments = prepare_subtitle_segments(
                                segments_to_check,
                                duration_sec=chunk_duration,
                            )
                    return analyze_segments_quality(
                        quality_segments,
                        self.config.asr.quality,
                        stage="pipeline_segments",
                        duration_sec=chunk_duration,
                    )

                quality_result = assess_pipeline_segments(chunk_segments)
                quality_event = {
                    "chunk": {
                        "index": chunk.index,
                        "start": chunk.start,
                        "end": chunk.end,
                        "path": chunk.path.name,
                    },
                    **quality_result.to_dict(),
                }
                if not chunk_segments:
                    quality_event["warnings"] = [
                        *quality_event.get("warnings", []),
                        {
                            "code": "empty_asr_chunk",
                            "message": (
                                "ASR returned no text for this chunk; the chunk was skipped"
                            ),
                        },
                    ]
                    self._emit(
                        f"[transcribe] chunk={chunk.index} empty result; skipped"
                    )
                local_quality_events.append(quality_event)
                if (
                    self.config.asr.quality.enabled
                    and self.config.asr.quality.strict
                    and not quality_result.ok
                ):
                    return {
                        "chunk": chunk,
                        "error": ASRQualityError(
                            "pipeline_segments",
                            quality_result,
                            chunk_index=chunk.index,
                        ),
                        "quality_events": local_quality_events,
                        "elapsed_sec": round(max(0.0, time.monotonic() - chunk_started), 3),
                        "segments_count": len(chunk_segments),
                    }

                if fallback_segments is not None:
                    local_segments = fallback_segments
                elif (
                    len(chunk_segments) == 1
                    and chunk_segments[0].start == 0
                    and chunk_segments[0].end == 0
                ):
                    local_segments = [
                        Segment(
                            start=chunk.start,
                            end=chunk.end,
                            text=chunk_segments[0].text,
                        )
                    ]
                else:
                    local_segments = offset_segments(chunk_segments, chunk.start)
                return {
                    "chunk": chunk,
                    "error": None,
                    "segments": local_segments,
                    "words": local_words,
                    "quality_events": local_quality_events,
                    "elapsed_sec": round(max(0.0, time.monotonic() - chunk_started), 3),
                    "segments_count": len(chunk_segments),
                }

            def apply_chunk_result(result: dict[str, Any]) -> None:
                quality_events.extend(list(result.get("quality_events") or []))
                chunk = result["chunk"]
                error = result.get("error")
                if error is not None:
                    write_quality_report()
                    raise error
                all_segments.extend(list(result.get("segments") or []))
                word_records.extend(list(result.get("words") or []))
                chunk_records.append(
                    {
                        "index": chunk.index,
                        "start": chunk.start,
                        "end": chunk.end,
                        "elapsed_sec": result.get("elapsed_sec", 0.0),
                        "segments_count": result.get("segments_count", 0),
                    }
                )
                update_asr_status(
                    phase="transcribing",
                    current_chunk_index=chunk.index,
                    segments_count=len(all_segments),
                    completed_chunks=chunk_records,
                    last_chunk_elapsed_sec=result.get("elapsed_sec", 0.0),
                )

            all_segments: list[Segment] = []
            word_records: list[dict[str, Any]] = []
            chunk_records: list[dict[str, Any]] = []
            requested_workers = int(getattr(strategy, "parallel_chunks", 1) or 1)
            if not _allows_parallel_asr_backend(backend_name):
                requested_workers = 1
            worker_count = max(1, min(requested_workers, len(plan.chunks), 8))
            update_asr_status(parallel_chunks=worker_count)
            if worker_count <= 1:
                backend = build_worker_backend()
                precision_fallback = (
                    QWEN_ASR_8BIT_MODEL
                    if str(backend_name).strip().lower().replace("-", "_")
                    == "mlx_audio"
                    and model_name == QWEN_ASR_4BIT_MODEL
                    else None
                )
                for chunk in plan.chunks:
                    update_asr_status(
                        phase="transcribing",
                        current_chunk_index=chunk.index,
                        current_chunk_start_sec=chunk.start,
                        current_chunk_end_sec=chunk.end,
                    )
                    result = process_chunk(chunk, backend)
                    if (
                        precision_fallback is not None
                        and isinstance(result.get("error"), ASRQualityError)
                    ):
                        previous_model = active_model_name
                        active_model_name = precision_fallback
                        precision_fallback = None
                        backend = build_worker_backend(
                            "fallback=8bit",
                            model=active_model_name,
                        )
                        record_chunk_fallback(
                            {
                                "chunk_index": chunk.index,
                                "reason": str(result["error"]),
                                "selected": "precision_upgrade",
                                "from_model": previous_model,
                                "to_model": active_model_name,
                            }
                        )
                        self._emit(
                            f"[transcribe] chunk={chunk.index} "
                            f"fallback=precision_upgrade model={active_model_name}"
                        )
                        update_asr_status(
                            model=active_model_name,
                            model_mode=model_mode_label(active_model_name),
                        )
                        result = process_chunk(chunk, backend)
                    apply_chunk_result(result)
            else:
                worker_local = threading.local()

                def run_parallel_chunk(chunk: Any) -> dict[str, Any]:
                    backend = getattr(worker_local, "backend", None)
                    if backend is None:
                        backend = build_worker_backend(f"worker={threading.get_ident()}")
                        worker_local.backend = backend
                    return process_chunk(chunk, backend)

                completed_results: list[dict[str, Any]] = []
                with ThreadPoolExecutor(max_workers=worker_count) as executor:
                    futures = [executor.submit(run_parallel_chunk, chunk) for chunk in plan.chunks]
                    for future in as_completed(futures):
                        result = future.result()
                        completed_results.append(result)
                        chunk = result["chunk"]
                        update_asr_status(
                            phase="transcribing",
                            current_chunk_index=chunk.index,
                            current_chunk_start_sec=chunk.start,
                            current_chunk_end_sec=chunk.end,
                            completed_chunk_count=len(completed_results),
                        )
                for result in sorted(completed_results, key=lambda item: item["chunk"].index):
                    apply_chunk_result(result)
            segments = merge_overlapping_segments(all_segments)
            word_records = _dedupe_word_records(word_records)
            segments = apply_dictionary_to_segments(segments, dictionary_terms)
            word_records = apply_dictionary_to_words(word_records, dictionary_terms)
            write_quality_report()
        finally:
            stop_event.set()
            hb.join()

        transcript_path = job_dir / "transcript.txt"
        srt_path = job_dir / "subtitles.srt"
        timed_segments_path = job_dir / "timed_segments.json"
        transcript_md_path = job_dir / "transcript.md"
        semantic_segments_path = job_dir / "semantic_segments.json"
        words_path = job_dir / "words.json"
        verbose_transcript_path = job_dir / "verbose_transcript.json"

        duration = job.get("duration_sec") or probe_duration_seconds(audio_file)
        subtitle_segments = prepare_subtitle_segments(
            segments,
            duration_sec=float(duration) if duration else None,
        )
        diarization = diarize_audio(audio_file, self.config.diarization)
        subtitle_segments = assign_speakers_to_segments(subtitle_segments, diarization.turns)
        seg_cfg = self.config.segmentation
        canonical_segments = build_configured_segments(
            subtitle_segments,
            enabled=seg_cfg.enabled,
            length_limits_enabled=seg_cfg.length_limits_enabled,
            min_chars=seg_cfg.min_chars,
            max_chars=seg_cfg.max_chars,
            padding_enabled=False,
            duration_sec=float(duration) if duration else None,
        )
        canonical_segments = assign_speakers_to_segments(canonical_segments, diarization.turns)
        semantic_segments = (
            pad_segment_boundaries(
                canonical_segments,
                pad_start_sec=seg_cfg.pad_start_sec,
                pad_end_sec=seg_cfg.pad_end_sec,
                duration_sec=float(duration) if duration else None,
            )
            if seg_cfg.padding_enabled
            else canonical_segments
        )
        semantic_segments = assign_speakers_to_segments(semantic_segments, diarization.turns)
        words_by_canonical_segment = _words_by_segment(canonical_segments, word_records)
        quality = _quality_summary(quality_events)
        align_status = {
            "enabled": bool(self.config.asr.mlx_audio.forced_aligner),
            "forced_aligner": self.config.asr.mlx_audio.forced_aligner,
            "words_count": len(word_records),
            "status": "words_present" if word_records else "no_words_from_backend",
        }
        pipeline_stages = [
            {"stage": "decode", "output": "pcm16le_16000_mono"},
            {"stage": "vad", **_chunk_summary(plan)},
            {"stage": "asr", "backend": str(backend_name), "model": model_name},
            {
                "stage": "align",
                **align_status,
            },
            diarization_stage(diarization, self.config.diarization.enabled),
            {
                "stage": "textseg",
                "enabled": bool(seg_cfg.enabled),
                "length_limits_enabled": bool(seg_cfg.length_limits_enabled),
                "min_chars": int(seg_cfg.min_chars),
                "max_chars": int(seg_cfg.max_chars),
                "padding_enabled": bool(seg_cfg.padding_enabled),
                "pad_start_sec": float(seg_cfg.pad_start_sec),
                "pad_end_sec": float(seg_cfg.pad_end_sec),
                "semantic_segment_count": len(semantic_segments),
            },
        ]
        self._emit(f"[transcribe] done segments={len(canonical_segments)}")
        update_asr_status(
            phase="completed",
            current_chunk_index=job.get("asr_status", {}).get("chunk_count", 0),
            segments_count=len(canonical_segments),
            semantic_segments_count=len(semantic_segments),
            words_count=len(word_records),
            alignment=align_status,
            quality=quality,
        )

        write_transcript(canonical_segments, transcript_path)
        write_srt(canonical_segments, srt_path)
        write_timed_segments(canonical_segments, timed_segments_path)
        write_semantic_segments(semantic_segments, semantic_segments_path)
        if word_records:
            write_words(word_records, words_path)
        source_meta_raw = job.get("source_metadata")
        source_meta = source_meta_raw if isinstance(source_meta_raw, dict) else {}
        write_transcript_markdown(
            canonical_segments,
            transcript_md_path,
            title=str(job.get("source_title") or job.get("job_id") or "Untitled"),
            source_url=str(job.get("effective_url") or job.get("url") or ""),
            author=str(source_meta.get("author") or source_meta.get("uploader") or "无作者"),
        )
        write_verbose_transcript(
            out_path=verbose_transcript_path,
            duration=float(duration) if duration else None,
            language=language,
            text="\n".join(seg.text for seg in canonical_segments),
            segments=canonical_segments,
            words_by_segment=words_by_canonical_segment,
            pipeline=pipeline_stages,
            quality=quality,
        )

        set_transcribe_artifact("transcript", transcript_path)
        set_transcribe_artifact("srt", srt_path)
        set_transcribe_artifact("timed_segments", timed_segments_path)
        set_transcribe_artifact("transcript_md", transcript_md_path)
        set_transcribe_artifact("semantic_segments", semantic_segments_path)
        set_transcribe_artifact("verbose_transcript", verbose_transcript_path)
        if word_records:
            set_transcribe_artifact("words", words_path)
        if not retain_transient:
            self._cleanup_transient_audio(job, job_dir)
        self._emit(f"[artifact] transcript={transcript_path}")
        self._emit(f"[artifact] srt={srt_path}")
        self._emit(f"[artifact] timed_segments={timed_segments_path}")
        self._emit(f"[artifact] transcript_md={transcript_md_path}")
        self._emit(f"[artifact] semantic_segments={semantic_segments_path}")
        self._emit(f"[artifact] verbose_transcript={verbose_transcript_path}")
        if word_records:
            self._emit(f"[artifact] words={words_path}")

        if not job.get("duration_sec") and canonical_segments:
            with status_lock:
                job["duration_sec"] = round(float(canonical_segments[-1].end), 3)
        with status_lock:
            self.store.save(job)

    def _require_artifact(self, job: dict[str, Any], key: str) -> Path:
        path = self.store.artifact_path(job, key)
        if not path or not path.exists():
            raise FileNotFoundError(f"required artifact missing: {key}")
        return path

    def _normalized_audio_for_transcribe(self, job: dict[str, Any]) -> Path:
        path = self.store.artifact_path(job, "normalized_audio")
        if path and path.exists():
            return path
        if path:
            append_warning(
                job,
                "normalize_audio",
                f"normalized_audio missing; rebuilding from source_media: {path.name}",
            )
        self._step_normalize_audio(job)
        self.store.save(job)
        return self._require_artifact(job, "normalized_audio")

    def _cleanup_transient_audio(self, job: dict[str, Any], job_dir: Path) -> None:
        source_media = self.store.artifact_path(job, "source_media")
        source = source_media.resolve() if source_media and source_media.exists() else None
        for path in (
            job_dir / "asr_input_16k_mono.wav",
            job_dir / "asr_input_16k_mono.normalized.wav",
        ):
            try:
                if path.exists() and (source is None or path.resolve() != source):
                    path.unlink()
            except OSError as exc:
                append_warning(job, "transcribe", f"could not remove {path.name}: {exc}")
        chunks_dir = job_dir / "asr_audio_chunks"
        if chunks_dir.exists():
            try:
                shutil.rmtree(chunks_dir)
            except OSError as exc:
                append_warning(job, "transcribe", f"could not remove asr_audio_chunks: {exc}")
        source_media = self.store.artifact_path(job, "source_media")
        if str(job.get("source_kind") or "") == "url" and source_media and source_media.exists():
            try:
                source_media.unlink()
                job.get("artifacts", {}).pop("source_media", None)
            except OSError as exc:
                append_warning(job, "transcribe", f"could not remove source_media: {exc}")

    def cleanup_transient(self, job_id: str) -> None:
        self.store.delete(job_id)

    def cleanup_expired_transients(self, *, now: datetime | None = None) -> list[str]:
        current = now or datetime.now(UTC)
        cleaned: list[str] = []
        deadline = current.timestamp() - TRANSIENT_RECOVERY_SECONDS
        indexed_directories = {
            self.store.job_dir(job): str(job["job_id"])
            for job in self.store.list()
        }
        for directory in self.store.workspace_dir.iterdir():
            if not directory.is_dir():
                continue
            try:
                expired = directory.stat().st_mtime <= deadline
            except OSError:
                continue
            if expired:
                job_id = indexed_directories.get(directory)
                if job_id is None:
                    shutil.rmtree(directory, ignore_errors=True)
                else:
                    self.store.delete(job_id)
                cleaned.append(directory.name)
        return cleaned

def _sha256_file(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _source_url_key(url: str) -> str:
    parsed = urlparse(str(url or "").strip())
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key not in {"t", "start", "time_continue"}
    ]
    return urlunparse(parsed._replace(query=urlencode(query), fragment=""))
